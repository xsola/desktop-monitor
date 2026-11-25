import asyncio
import logging
import os
import time
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect

from desktop_monitor.server.llm import (
    SUMMARY,
    TRIAGE,
    VISION,
    ModelFailure,
    Summary,
    Triage,
    Visual,
)
from desktop_monitor.server.report import build_report, render

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Policy:
    batch_count: int = 16
    batch_chars: int = 6000
    max_wait: float = 30
    min_interval: float = 30
    segment_ms: int = 300_000
    reconnect_seconds: float = 20
    evidence_timeout: float = 5
    segment_images: int = 8

    @classmethod
    def from_env(cls):
        policy = cls(
            batch_count=int(os.getenv("MONITOR_BATCH_COUNT", "16")),
            batch_chars=int(os.getenv("MONITOR_BATCH_CHARS", "6000")),
            max_wait=float(os.getenv("MONITOR_BATCH_WAIT_SECONDS", "30")),
            min_interval=float(os.getenv("MONITOR_MIN_INTERVAL_SECONDS", "30")),
            segment_ms=int(os.getenv("MONITOR_SEGMENT_SECONDS", "300")) * 1000,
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
        except ModelFailure:
            return {**result, "state": "failed", "summary": "该批活动尚未完成模型分析。"}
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
                except ModelFailure:
                    result["visual"].append({**detail, "verdict": "unavailable"})
                else:
                    result["visual"].append({**detail, **answer.model_dump()})
        return result

    async def summarize(self, session, batches, ids, *, final=False):
        compact = [
            {
                "summary": b.get("summary", b.get("overview", "")),
                "findings": b["findings"],
                "visual": b.get("visual", [])[-8:],
                "activity_ids": b.get("activity_ids", [])[-64:],
            }
            for b in batches[-24:]
        ]
        flags = []
        seen = set()
        for batch in batches:
            for finding in batch["findings"]:
                key = (finding["text"], tuple(finding["activity_ids"]), finding["risk"])
                if key not in seen and set(finding["activity_ids"]) <= ids:
                    seen.add(key)
                    flags.append(finding)
        partial = any(
            batch.get("state") == "failed"
            or batch.get("partial")
            or any(v["verdict"] == "unavailable" for v in batch.get("visual", []))
            for batch in batches
        )
        try:
            result = await self.model.ask(
                session,
                Summary,
                SUMMARY,
                {
                    "results": compact,
                    "coverage_incomplete": partial,
                },
                final=final,
            )
        except ModelFailure:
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
                    if set(f.activity_ids) <= ids
                    and (f.text, tuple(f.activity_ids), f.risk) not in seen
                ),
            ],
            "partial": partial,
        }

    async def segment(self, session, live, previous, cutoff, batches):
        rows = [r for r in self.storage.activities(session, previous) if r.row <= cutoff]
        activities = [r.activity for r in rows]
        ids = {a.activity_id for a in activities}
        relevant = [b for index, b in batches if previous < index <= cutoff]
        summary = await self.summarize(session, relevant, ids)
        flagged = {i for finding in summary["findings"] for i in finding["activity_ids"]}
        reviewed = {
            v["evidence_id"]
            for batch in relevant
            for v in batch["visual"]
            if v["verdict"] != "unavailable"
        }
        refs = [ref for a in activities for ref in a.evidence]
        ranked = sorted(
            ((a, ref) for a in activities for ref in a.evidence),
            key=lambda pair: (
                pair[1].evidence_id not in reviewed,
                pair[0].activity_id not in flagged,
                not pair[0].urgent,
                pair[1].phase != "after",
            ),
        )
        chosen = list(dict.fromkeys(ref.evidence_id for _, ref in ranked))[
            : self.policy.segment_images
        ]
        attachments = {}
        self.storage.result(
            "segments",
            session,
            cutoff,
            {
                **summary,
                "activity_ids": [a.activity_id for a in activities],
                "attachments": attachments,
                "selected": chosen,
                "resolved": False,
            },
        )
        await self.materialize(
            session,
            live,
            cutoff,
            {
                **summary,
                "activity_ids": [a.activity_id for a in activities],
                "selected": chosen,
                "attachments": attachments,
            },
            [ref.evidence_id for ref in refs],
        )

    async def materialize(self, session, live, cutoff, segment, released):
        chosen = segment["selected"]
        images = await asyncio.gather(*(self.evidence(session, live, item) for item in chosen))
        attachments = {
            item: True for item, raw in zip(chosen, images, strict=True) if raw is not None
        }
        self.storage.update_segment(
            session,
            cutoff,
            {
                **segment,
                "attachments": attachments,
                "resolved": True,
                "missing_evidence": len(chosen) - len(attachments),
            },
        )
        if released:
            for index in range(0, len(released), 128):
                await self.send(
                    live, {"type": "evidence.release", "ids": released[index : index + 128]}
                )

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
                if not segment["resolved"]:
                    await self.materialize(session, live, index, segment, [])
            segment_cutoff = segments[-1][0] if segments else 0
            pending = self.storage.activities(session, cutoff, 64)
            if pending:
                items = [row.activity for row in pending]
                age = time.time() - pending[0].received_at
                chars = sum(len(a.model_dump_json()) for a in items)
                boundary = next(
                    (
                        i
                        for i, a in enumerate(items[1:], 1)
                        if a.app != items[0].app or a.kind == "window_change"
                    ),
                    None,
                )
                if boundary is not None:
                    items, pending = items[:boundary], pending[:boundary]
                    ready = True
                else:
                    ready = (
                        len(items) >= policy.batch_count
                        or chars >= policy.batch_chars
                        or age >= policy.max_wait
                    )
                urgent = any(a.urgent for a in items)
                passive = all(a.kind == "idle" and not a.evidence for a in items)
                now = time.monotonic()
                if (
                    finishing
                    or urgent
                    or passive
                    or (ready and now - last_start >= policy.min_interval)
                ):
                    if not passive:
                        last_start = now
                    memory = [item["summary"] for _, item in batches[-8:]]
                    batch = await self.analyze(session, live, items, memory)
                    end = pending[-1].row
                    self.storage.result("batches", session, end, batch)
                    before = self.storage.activities(session, segment_cutoff, 1)
                    if (
                        before
                        and items[-1].end_ms - before[0].activity.start_ms >= policy.segment_ms
                    ):
                        await self.segment(
                            session, live, segment_cutoff, end, [*batches, (end, batch)]
                        )
                    continue
            if finishing and not pending:
                if cutoff > segment_cutoff:
                    await self.segment(session, live, segment_cutoff, cutoff, batches)
                finalized = [item for _, item in self.storage.segments(session)]
                activities = [r.activity for r in self.storage.activities(session)]
                narrative = (
                    await self.summarize(
                        session, finalized, {a.activity_id for a in activities}, final=True
                    )
                    if finalized
                    else {
                        "overview": "本次会话没有可汇总活动。",
                        "risk": "uncertain",
                        "findings": [],
                        "partial": False,
                    }
                )
                report = build_report(
                    session,
                    record,
                    activities,
                    [b for _, b in batches],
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
