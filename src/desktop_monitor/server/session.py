import asyncio
import logging
import os
import time
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect

from desktop_monitor.server.llm import (
    EDIT_REPORT,
    SUMMARY,
    TRIAGE,
    VISION,
    ModelFailure,
    ReportEdit,
    Summary,
    Triage,
    Visual,
)
from desktop_monitor.server.report import build_report, render, report_groups

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Policy:
    batch_count: int = 8
    batch_chars: int = 6000
    max_wait: float = 120
    min_interval: float = 60
    segment_ms: int = 600_000
    reconnect_seconds: float = 20
    evidence_timeout: float = 5
    segment_images: int = 8

    @classmethod
    def from_env(cls):
        policy = cls(
            batch_count=int(os.getenv("MONITOR_BATCH_COUNT", "8")),
            batch_chars=int(os.getenv("MONITOR_BATCH_CHARS", "6000")),
            max_wait=float(os.getenv("MONITOR_BATCH_WAIT_SECONDS", "120")),
            min_interval=float(os.getenv("MONITOR_MIN_INTERVAL_SECONDS", "60")),
            segment_ms=int(os.getenv("MONITOR_SEGMENT_SECONDS", "600")) * 1000,
        )
        if not (
            1 <= policy.batch_count <= 64
            and policy.batch_chars > 0
            and 0 < policy.max_wait <= 600
            and 0 <= policy.min_interval <= 600
            and policy.segment_ms > 0
        ):
            raise ValueError("Invalid Monitor scheduling configuration.")
        return policy


@dataclass
class Live:
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    socket: WebSocket | None = None
    detached_at: float = field(default_factory=time.monotonic)
    task: asyncio.Task | None = None
    awaiting_evidence: dict[str, asyncio.Future] = field(default_factory=dict)


class Sessions:
    def __init__(self, storage, model, policy=None):
        self.storage = storage
        self.model = model
        self.policy = policy or Policy.from_env()
        self.live: dict[str, Live] = {}

    def activate(self, session: str) -> Live:
        live = self.live.setdefault(session, Live())
        if live.task is None or live.task.done():
            live.task = asyncio.create_task(self.run(session, live))
            live.task.add_done_callback(self._finished)
        return live

    @staticmethod
    def _finished(task):
        if not task.cancelled() and task.exception():
            LOG.error("Session worker failed", exc_info=task.exception())

    async def close(self):
        tasks = [live.task for live in self.live.values() if live.task and not live.task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def send(live: Live, message: dict) -> bool:
        async with live.send_lock:
            if live.socket is None:
                return False
            try:
                await live.socket.send_json(message)
                return True
            except (RuntimeError, OSError, WebSocketDisconnect):
                return False

    def resolve(self, session: str, evidence_id: str, data: bytes | None) -> None:
        live = self.live.get(session)
        pending = live.awaiting_evidence.get(evidence_id) if live else None
        if pending is not None and not pending.done():
            pending.set_result(data)

    async def evidence(self, session: str, live: Live, evidence_id: str) -> bytes | None:
        cached = self.storage.get_evidence(session, evidence_id)
        if cached is not None:
            return cached
        existing = live.awaiting_evidence.get(evidence_id)
        if existing is not None:
            return await asyncio.shield(existing)
        pending = asyncio.get_running_loop().create_future()
        live.awaiting_evidence[evidence_id] = pending
        try:
            if await self.send(live, {"type": "evidence.request", "evidence_id": evidence_id}):
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(pending), self.policy.evidence_timeout
                    )
                except TimeoutError:
                    return None
            return None
        finally:
            if not pending.done():
                pending.set_result(None)
            live.awaiting_evidence.pop(evidence_id, None)

    async def analyze(self, session, live, items, memory) -> dict:
        ids = {a.activity_id for a in items}
        refs = {ref.evidence_id: (a, ref) for a in items for ref in a.evidence}
        result = {
            "activity_ids": [a.activity_id for a in items],
            "findings": [],
            "visual": [],
            "summary": "",
            "state": "analyzed",
        }
        if all(a.kind == "idle" and not a.evidence for a in items):
            return {**result, "state": "passive", "summary": "期间未观察到有效输入。"}
        payload = {"activities": [a.model_dump() for a in items], "working_memory": memory}
        try:
            triage = await self.model.ask(session, Triage, TRIAGE, payload)
        except ModelFailure as exc:
            LOG.warning("Monitor triage failed session=%s: %s", session, exc)
            return {**result, "state": "failed", "failure": str(exc)}
        result["summary"] = triage.summary
        result["findings"] = [
            finding.model_dump() for finding in triage.findings if set(finding.activity_ids) <= ids
        ]
        if self.model.vision_enabled:
            for request in {item.evidence_id: item for item in triage.evidence_requests}.values():
                if request.evidence_id not in refs:
                    continue
                activity, ref = refs[request.evidence_id]
                raw = await self.evidence(session, live, ref.evidence_id)
                detail = {"evidence_id": ref.evidence_id, "activity_id": activity.activity_id}
                if raw is None:
                    result["visual"].append({**detail, "verdict": "unavailable"})
                    continue
                try:
                    answer = await self.model.ask(
                        session,
                        Visual,
                        VISION,
                        {
                            "question": request.question,
                            "activity": activity.model_dump(),
                            "evidence": ref.model_dump(),
                        },
                        image=raw,
                    )
                except ModelFailure as exc:
                    LOG.warning("Monitor visual review failed session=%s: %s", session, exc)
                    result["visual"].append({**detail, "verdict": "unavailable"})
                else:
                    result["visual"].append({**detail, **answer.model_dump()})
        return result

    async def summarize(self, session, batches):
        confirmed = [b for b in batches if b["state"] == "analyzed"]
        ids = {item for b in confirmed for item in b["activity_ids"]}
        compact = [
            {
                "summary": b["summary"],
                "findings": [f for f in b["findings"] if f["risk"] in {"low", "medium", "high"}],
                "visual": [v for v in b["visual"] if v["verdict"] != "unavailable"],
                "activity_ids": b["activity_ids"],
            }
            for b in confirmed[-12:]
        ]
        flags = []
        seen = set()
        for batch in batches:
            for finding in batch["findings"]:
                key = (finding["text"], tuple(finding["activity_ids"]), finding["risk"])
                if (
                    finding["risk"] in {"low", "medium", "high"}
                    and key not in seen
                    and set(finding["activity_ids"]) <= ids
                ):
                    seen.add(key)
                    flags.append(finding)
        partial = any(
            batch.get("state") == "failed"
            or batch.get("partial")
            or any(v["verdict"] == "unavailable" for v in batch.get("visual", []))
            for batch in batches
        )
        if not compact:
            return {
                "overview": "",
                "risk": "uncertain" if partial else "normal",
                "findings": flags,
                "partial": partial,
            }
        try:
            result = await self.model.ask(session, Summary, SUMMARY, {"results": compact})
        except ModelFailure as exc:
            LOG.warning("Monitor segment summary failed session=%s: %s", session, exc)
            return {
                "overview": "；".join(b["summary"] for b in compact if b["summary"])[-1000:]
                or "当前会话没有可汇总活动。",
                "risk": "uncertain",
                "findings": flags,
                "partial": True,
            }
        return {
            **result.model_dump(),
            "findings": [
                *flags,
                *(
                    f.model_dump()
                    for f in result.findings
                    if f.risk in {"low", "medium", "high"}
                    and set(f.activity_ids) <= ids
                    and (f.text, tuple(f.activity_ids), f.risk) not in seen
                ),
            ],
            "partial": partial,
        }

    async def segment(self, session, previous, cutoff, batches):
        rows = [r for r in self.storage.activities(session, previous) if r.row <= cutoff]
        activities = [r.activity for r in rows]
        relevant = [b for index, b in batches if previous < index <= cutoff]
        summary = await self.summarize(session, relevant)
        flagged = {i for finding in summary["findings"] for i in finding["activity_ids"]}
        reviewed = {v["evidence_id"]: v["verdict"] for b in relevant for v in b["visual"]}
        ranked = sorted(
            ((a, ref) for a in activities for ref in a.evidence if ref.evidence_id in reviewed),
            key=lambda pair: (
                reviewed[pair[1].evidence_id] == "unavailable",
                pair[0].activity_id not in flagged,
                not pair[0].urgent,
                pair[1].phase != "after",
            ),
        )
        chosen = list(dict.fromkeys(ref.evidence_id for _, ref in ranked))[
            : self.policy.segment_images
        ]
        attachments = self.available_attachments(session, chosen)
        self.storage.result(
            "segments",
            session,
            cutoff,
            {
                **summary,
                "activity_ids": [a.activity_id for a in activities],
                "attachments": attachments,
                "selected": chosen,
                "resolved": True,
                "missing_evidence": len(chosen) - len(attachments),
            },
        )

    def available_attachments(self, session, ids):
        return {item: True for item in ids if self.storage.get_evidence(session, item) is not None}

    async def edit_report(self, session, activities, batches, segments):
        groups = report_groups(activities, batches, segments)
        narrative = {"overview": "", "risk": "normal", "findings": [], "groups": groups}
        if not groups:
            return narrative
        by_id = {group["id"]: group for group in groups}
        try:
            edit = await self.model.ask(
                session,
                ReportEdit,
                EDIT_REPORT,
                {
                    "groups": [
                        {
                            key: group[key]
                            for key in ("id", "application", "activities", "summaries")
                        }
                        for group in groups
                    ],
                    "segment_summaries": [s["overview"] for s in segments[-12:] if s["overview"]],
                },
                final=True,
            )
        except ModelFailure as exc:
            LOG.warning("Monitor final report editor failed session=%s: %s", session, exc)
            return {**narrative, "partial": True}
        for item in edit.entries:
            group = by_id.pop(item.group_id, None)
            if group is not None:
                group.update(title=item.title, description=item.description)
        return {
            **narrative,
            "overview": "\n".join(edit.overview),
            "recommendation": edit.recommendation,
        }

    async def run(self, session, live):
        last_start = float("-inf")
        policy = self.policy
        while True:
            live.changed.clear()
            record = self.storage.session(session)
            if record["state"] == "ready":
                return
            if record["state"] == "recording" and live.socket is None:
                if time.monotonic() - live.detached_at >= policy.reconnect_seconds:
                    self.storage.finish(session, 0, interrupted=True)
                    record = self.storage.session(session)
            finishing = record["state"] == "finishing"
            batches = self.storage.batches(session)
            cutoff = batches[-1][0] if batches else 0
            segments = self.storage.segments(session)
            for index, segment in segments:
                if not segment.get("resolved"):
                    attachments = self.available_attachments(session, segment["selected"])
                    self.storage.update_segment(
                        session,
                        index,
                        {
                            **segment,
                            "attachments": attachments,
                            "resolved": True,
                            "missing_evidence": len(segment["selected"]) - len(attachments),
                        },
                    )
            segment_cutoff = segments[-1][0] if segments else 0
            pending = self.storage.activities(session, cutoff, 64)
            if pending:
                items = [row.activity for row in pending]
                age = time.time() - pending[0].received_at
                chars = sum(len(a.model_dump_json()) for a in items)
                contexts = {a.app for a in items if a.kind != "idle"}
                ready = (
                    sum(a.kind not in {"idle", "window_change"} for a in items)
                    >= policy.batch_count
                    or chars >= policy.batch_chars
                    or len(contexts) > 1
                    or age >= policy.max_wait
                )
                before = self.storage.activities(session, segment_cutoff, 1)
                if before:
                    deadline = before[0].activity.start_ms + policy.segment_ms
                    boundary = next((i for i, a in enumerate(items, 1) if a.end_ms >= deadline), 0)
                    if boundary:
                        items, pending = items[:boundary], pending[:boundary]
                else:
                    boundary = 0
                urgent = any(a.urgent for a in items)
                passive = all(a.kind == "idle" and not a.evidence for a in items)
                now = time.monotonic()
                if (
                    finishing
                    or boundary
                    or urgent
                    or passive
                    or (ready and now - last_start >= policy.min_interval)
                ):
                    if not passive:
                        last_start = now
                    memory = [
                        item["summary"] for _, item in batches if item["state"] == "analyzed"
                    ][-8:]
                    batch = await self.analyze(session, live, items, memory)
                    end = pending[-1].row
                    self.storage.result("batches", session, end, batch)
                    if boundary:
                        await self.segment(session, segment_cutoff, end, [*batches, (end, batch)])
                    continue
            if finishing and not pending:
                if cutoff > segment_cutoff:
                    await self.segment(session, segment_cutoff, cutoff, batches)
                finalized = [item for _, item in self.storage.segments(session)]
                activities = [r.activity for r in self.storage.activities(session)]
                results = [b for _, b in batches]
                narrative = await self.edit_report(session, activities, results, finalized)
                report = build_report(
                    session,
                    record,
                    activities,
                    results,
                    finalized,
                    narrative,
                    self.storage.usage(session),
                )
                self.storage.save_report(session, report, render(report))
                await self.send(live, {"type": "report.ready", "session_id": session})
                return
            try:
                await asyncio.wait_for(live.changed.wait(), timeout=0.5)
            except TimeoutError:
                pass
