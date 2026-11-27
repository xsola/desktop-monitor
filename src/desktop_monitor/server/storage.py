import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from desktop_monitor.applications import application_identity
from desktop_monitor.protocol import Activity, Digest


@dataclass(frozen=True)
class Received:
    row: int
    received_at: float
    activity: Activity


class Storage:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / "monitor.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS sessions (
              id TEXT PRIMARY KEY, capture_id TEXT UNIQUE NOT NULL, created REAL NOT NULL,
              seen REAL NOT NULL, seq INTEGER NOT NULL DEFAULT 0,
              state TEXT NOT NULL DEFAULT 'recording', dropped INTEGER NOT NULL DEFAULT 0,
              interrupted INTEGER NOT NULL DEFAULT 0,
              report TEXT, markdown TEXT, recorded_at_ms INTEGER, utc_offset_minutes INTEGER
            );
            CREATE TABLE IF NOT EXISTS packets (
              session TEXT, seq INTEGER, digest TEXT, PRIMARY KEY(session, seq)
            );
            CREATE TABLE IF NOT EXISTS activities (
              session TEXT, id TEXT, received REAL, body TEXT, UNIQUE(session, id)
            );
            CREATE TABLE IF NOT EXISTS evidence (
              session TEXT, id TEXT, body BLOB, PRIMARY KEY(session, id)
            );
            CREATE TABLE IF NOT EXISTS batches (
              session TEXT, cutoff INTEGER, body TEXT, PRIMARY KEY(session, cutoff)
            );
            CREATE TABLE IF NOT EXISTS segments (
              session TEXT, cutoff INTEGER, body TEXT, PRIMARY KEY(session, cutoff)
            );
            CREATE TABLE IF NOT EXISTS usage (
              session TEXT PRIMARY KEY, attempts INTEGER, tokens INTEGER
            );
        """)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(sessions)")}
        with self.db:
            if "recorded_at_ms" not in columns:
                self.db.execute("ALTER TABLE sessions ADD COLUMN recorded_at_ms INTEGER")
            if "utc_offset_minutes" not in columns:
                self.db.execute("ALTER TABLE sessions ADD COLUMN utc_offset_minutes INTEGER")

    def start(self, capture_id: str) -> sqlite3.Row:
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO sessions(id,capture_id,created,seen) VALUES(?,?,?,?)",
                (uuid4().hex, capture_id, now, now),
            )
            found = self.db.execute(
                "SELECT * FROM sessions WHERE capture_id=?", (capture_id,)
            ).fetchone()
            self.touch(found["id"])
            return self.session(found["id"])

    def touch(self, session: str) -> None:
        self.db.execute("UPDATE sessions SET seen=? WHERE id=?", (time.time(), session))

    def session(self, session: str):
        return self.db.execute("SELECT * FROM sessions WHERE id=?", (session,)).fetchone()

    def unfinished(self):
        return self.db.execute("SELECT id FROM sessions WHERE state != 'ready'").fetchall()

    def ingest(self, session: str, packet: Digest) -> int:
        digest = hashlib.sha256(packet.model_dump_json(exclude_none=True).encode()).hexdigest()
        with self.db:
            row = self.session(session)
            if packet.seq <= row["seq"]:
                saved = self.db.execute(
                    "SELECT digest FROM packets WHERE session=? AND seq=?", (session, packet.seq)
                ).fetchone()
                if not saved or saved[0] != digest:
                    raise ValueError("Conflicting duplicate sequence.")
                return row["seq"]
            if row["state"] != "recording" or packet.seq != row["seq"] + 1:
                raise ValueError("Unexpected sequence or recording state.")
            if packet.clock:
                clock = packet.clock
                saved_clock = row["recorded_at_ms"], row["utc_offset_minutes"]
                if saved_clock == (None, None):
                    self.db.execute(
                        "UPDATE sessions SET recorded_at_ms=?,utc_offset_minutes=? WHERE id=?",
                        (clock.recorded_at_ms, clock.utc_offset_minutes, session),
                    )
                elif saved_clock != (clock.recorded_at_ms, clock.utc_offset_minutes):
                    raise ValueError("Conflicting recording clock.")
            try:
                self.db.executemany(
                    "INSERT INTO activities VALUES(?,?,?,?)",
                    [
                        (session, a.activity_id, time.time(), a.model_dump_json())
                        for a in packet.activities
                    ],
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("Duplicate activity ID.") from exc
            self.db.execute("INSERT INTO packets VALUES(?,?,?)", (session, packet.seq, digest))
            self.db.execute(
                "UPDATE sessions SET seq=?,seen=? WHERE id=?", (packet.seq, time.time(), session)
            )
        return packet.seq

    def finish(self, session: str, dropped: int, *, interrupted: bool = False) -> None:
        with self.db:
            self.db.execute(
                "UPDATE sessions SET state='finishing',dropped=?,interrupted=? "
                "WHERE id=? AND state='recording'",
                (dropped, interrupted, session),
            )

    def activities(self, session: str, after: int = 0, limit: int = -1) -> list[Received]:
        rows = self.db.execute(
            "SELECT rowid,received,body FROM activities WHERE session=? AND rowid>? ORDER BY rowid LIMIT ?",
            (session, after, limit),
        )
        result = []
        for row in rows:
            activity = Activity.model_validate_json(row[2])
            if activity.context is None:
                app, context = application_identity(activity.app)
                activity = activity.model_copy(update={"app": app, "context": context})
            result.append(Received(row[0], row[1], activity))
        return result

    def batches(self, session: str):
        return self._results("batches", session)

    def segments(self, session: str):
        return self._results("segments", session)

    def _results(self, table: str, session: str):
        return [
            (row[0], json.loads(row[1]))
            for row in self.db.execute(
                f"SELECT cutoff,body FROM {table} WHERE session=? ORDER BY cutoff", (session,)
            )
        ]

    def result(self, table: str, session: str, cutoff: int, body: dict) -> None:
        if table not in {"batches", "segments"}:
            raise ValueError("Unknown result type.")
        with self.db:
            self.db.execute(
                f"INSERT INTO {table} VALUES(?,?,?)", (session, cutoff, json.dumps(body))
            )

    def get_evidence(self, session: str, evidence_id: str) -> bytes | None:
        row = self.db.execute(
            "SELECT body FROM evidence WHERE session=? AND id=?", (session, evidence_id)
        ).fetchone()
        return bytes(row[0]) if row else None

    def evidence_ids(self, session: str) -> set[str]:
        return {
            row[0] for row in self.db.execute("SELECT id FROM evidence WHERE session=?", (session,))
        }

    def update_segment(self, session: str, cutoff: int, body: dict) -> None:
        with self.db:
            self.db.execute(
                "UPDATE segments SET body=? WHERE session=? AND cutoff=?",
                (json.dumps(body), session, cutoff),
            )

    def put_evidence(self, session: str, evidence_id: str, body: bytes) -> None:
        with self.db:
            existing = self.get_evidence(session, evidence_id)
            if existing is not None:
                if existing != body:
                    raise ValueError("Evidence ID already contains different data.")
                return
            self.db.execute("INSERT INTO evidence VALUES(?,?,?)", (session, evidence_id, body))

    def usage(self, session: str) -> tuple[int, int]:
        row = self.db.execute(
            "SELECT attempts,tokens FROM usage WHERE session=?", (session,)
        ).fetchone()
        return (row[0], row[1]) if row else (0, 0)

    def add_usage(self, session: str, attempts: int, tokens: int) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO usage VALUES(?,?,?) ON CONFLICT(session) DO UPDATE SET
                attempts=attempts+excluded.attempts,tokens=tokens+excluded.tokens""",
                (session, attempts, tokens),
            )

    def save_report(self, session: str, report: dict, markdown: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE sessions SET state='ready',report=?,markdown=? WHERE id=?",
                (json.dumps(report, ensure_ascii=False), markdown, session),
            )
