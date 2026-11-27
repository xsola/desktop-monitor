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
from desktop_monitor.server.prompt_text import (
    PHASE,
    finding_lines,
    line,
    triage_input,
    visual_input,
)
from desktop_monitor.server.report import build_report, can_merge_rows, render, report_groups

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
        result = {
            "activity_ids": [a.activity_id for a in items],
            "findings": [],
            "visual": [],
            "summary": "",
            "state": "analyzed",
            "apps": list(
                dict.fromkeys(a.app for a in items if a.kind not in {"idle", "window_change"})
            ),
        }
        if all(a.kind == "idle" and not a.evidence for a in items):
            return {**result, "state": "passive", "summary": "期间未观察到有效输入。"}
        available = None if live.socket is not None else self.storage.evidence_ids(session)
        text, rows, refs = triage_input(
            items, memory, available if self.model.vision_enabled else set()
        )
        payload = {"activities": [{"activity_id": key} for key in rows], "evidence": refs}
        try:
            triage = await self.model.ask(session, Triage, TRIAGE, payload, user_text=text)
        except ModelFailure as exc:
            LOG.warning("Monitor triage failed session=%s: %s", session, exc)
            return {**result, "state": "failed", "failure": str(exc)}
        result["summary"] = triage.summary
        for finding in triage.findings:
            if not all(key in rows for key in finding.activity_ids):
                continue
            ids = list(dict.fromkeys(item for key in finding.activity_ids for item in rows[key]))
            result["findings"].append(
                {
                    **finding.model_dump(),
                    "activity_ids": ids if len(ids) <= 16 else ids[:8] + ids[-8:],
                }
            )
        if self.model.vision_enabled:
            for request in {item.evidence_id: item for item in triage.evidence_requests}.values():
                if request.evidence_id in refs:
                    activity, ref = refs[request.evidence_id]
                    result["visual"].append(
                        await self.review(session, live, activity, ref, request.question)
                    )
        return result

    async def review(self, session, live, activity, ref, question, *, final=False):
        raw = await self.evidence(session, live, ref.evidence_id)
        detail = {"evidence_id": ref.evidence_id, "activity_id": activity.activity_id}
        if raw is not None:
            try:
                answer = await self.model.ask(
                    session,
                    Visual,
                    VISION,
                    {},
                    user_text=visual_input(activity, ref, question),
                    image=raw,
                    final=final,
                )
            except ModelFailure as exc:
                LOG.warning("Monitor visual review failed session=%s: %s", session, exc)
            else:
                result = {**detail, **answer.model_dump()}
                if answer.context_matches is False:
                    result["verdict"] = "inconclusive"
                return result
        return {**detail, "verdict": "unavailable"}

    async def summarize(self, session, batches):
        confirmed = [b for b in batches if b["state"] == "analyzed"]
        ids = {item for b in confirmed for item in b["activity_ids"]}
        compact = []
        previous_apps = []
        for batch in batches:
            apps = batch.get("apps", [])
            if batch["state"] != "analyzed":
                previous_apps = []
                continue
            observations = [
                line(v["observation"], 120)
                for v in batch["visual"]
                if v["verdict"] != "unavailable"
                and v.get("context_matches") is not False
                and v.get("observation")
            ]
            important = bool(
                observations
                or any(
                    finding["risk"] in {"low", "medium", "high"} for finding in batch["findings"]
                )
            )
            summary = line(batch["summary"], 260)
            if (
                apps
                and apps == previous_apps
                and not important
                and not compact[-1][1]
                and len(compact[-1][0]) + len(summary) <= 399
            ):
                text = compact[-1][0]
                if summary not in text:
                    compact[-1] = (line(f"{text} {summary}", 400), False)
            else:
                if observations:
                    summary += " 画面复核：" + "；".join(observations[:2])
                compact.append((summary, important))
            previous_apps = apps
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
        selected = list(range(len(compact)))
        if len(selected) > 12:
            important = [i for i, (_, flag) in enumerate(compact) if flag][:12]
            normal = [i for i in selected if not compact[i][1]]
            remaining = min(12 - len(important), len(normal))
            sampled = [
                normal[round(i * (len(normal) - 1) / max(1, remaining - 1))]
                for i in range(remaining)
            ]
            selected = sorted(important + sampled)
        findings = {f"r{i}": finding for i, finding in enumerate(flags[:24], 1)}
        parts = [f"b{i}. {compact[key][0]}" for i, key in enumerate(selected, 1)]
        if len(selected) < len(compact):
            parts.append("以上包含常规活动的代表性批次结论。")
        if partial:
            parts.append("本段有未确认内容，仅概括列出的已确认活动。")
        if findings:
            parts.extend(["候选风险", *finding_lines(findings)])
        try:
            result = await self.model.ask(session, Summary, SUMMARY, {}, user_text="\n".join(parts))
        except ModelFailure as exc:
            LOG.warning("Monitor segment summary failed session=%s: %s", session, exc)
            return {
                "overview": "；".join(compact[i][0] for i in selected)[-1000:]
                or "当前会话没有可汇总活动。",
                "risk": "uncertain",
                "findings": flags,
                "partial": True,
            }
        return {
            "overview": result.overview,
            "risk": result.risk,
            "findings": [
                findings[key] for key in dict.fromkeys(result.finding_ids) if key in findings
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
        mismatched = {
            v["evidence_id"]
            for b in relevant
            for v in b["visual"]
            if v.get("context_matches") is False
        }
        available = self.storage.evidence_ids(session) - mismatched
        confirmed = {
            item for b in relevant if b["state"] == "analyzed" for item in b["activity_ids"]
        }
        ranked = sorted(
            (
                (a, ref)
                for a in activities
                if a.activity_id in confirmed
                for ref in a.evidence
                if ref.evidence_id not in mismatched
                and (ref.evidence_id in reviewed or ref.evidence_id in available)
            ),
            key=lambda pair: (
                pair[1].evidence_id not in available,
                reviewed.get(pair[1].evidence_id)
                not in {"confirmed", "contradicted", "inconclusive"},
                pair[0].activity_id not in flagged,
                not pair[0].urgent,
                pair[1].phase != "after",
            ),
        )
        chosen = list(dict.fromkeys(ref.evidence_id for _, ref in ranked))[
            : self.policy.segment_images
        ]
        attachments = dict.fromkeys((item for item in chosen if item in available), True)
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
        available = self.storage.evidence_ids(session)
        return {item: True for item in ids if item in available}

    async def edit_report(self, session, live, activities, batches, segments):
        mismatched = {
            v["evidence_id"]
            for b in batches
            for v in b["visual"]
            if v.get("context_matches") is False
        }
        available = self.storage.evidence_ids(session) - mismatched
        reviewed = {
            v["evidence_id"] for b in batches for v in b["visual"] if v["verdict"] != "unavailable"
        }
        groups = report_groups(activities, batches, available, reviewed)
        candidates = {}
        for segment in segments:
            for finding in segment["findings"]:
                if finding["risk"] in {"low", "medium", "high"}:
                    candidates.setdefault((finding["risk"], finding["text"]), finding)
        ordered = sorted(
            candidates.values(),
            key=lambda item: {"low": 1, "medium": 2, "high": 3}[item["risk"]],
            reverse=True,
        )
        findings = {f"f{i}": finding for i, finding in enumerate(ordered[:24], 1)}
        narrative = {
            "overview": "",
            "risk": "normal",
            "findings": [],
            "groups": groups,
            "reader_findings": [item for item in ordered if item["risk"] in {"high", "medium"}],
        }
        if not groups:
            return narrative
        selected = (
            list(range(len(groups)))
            if len(groups) <= 16
            else [round(i * (len(groups) - 1) / 15) for i in range(16)]
        )
        by_id = {str(index + 1): groups[index] for index in selected}
        boundaries = {
            (str(first + 1), str(second + 1))
            for first, second in zip(selected, selected[1:])
            if second == first + 1 and can_merge_rows(groups[first], groups[second])
        }
        can_request = self.model.vision_enabled and live.socket is not None
        aliases = {}
        parts = ["分段概述"]
        parts.extend(line(s["overview"], 260) for s in segments[-12:] if s["overview"])
        parts.extend(["", "候选活动"])
        for row, group in by_id.items():
            details = [line(text, 90) for text in group["contexts"][:2]]
            if group["actions"]:
                details.append("、".join(group["actions"][:4]))
            else:
                details.append("、".join(group["activities"]))
            if group["summaries"]:
                details.append(line(group["summaries"][0], 125))
            if can_request:
                for ref in group["candidates"]:
                    if ref["evidence_id"] in mismatched:
                        continue
                    alias = f"e{len(aliases) + 1}"
                    aliases[alias] = (row, ref["evidence_id"])
                    details.append(f"图 {alias}（{PHASE[ref['phase']]}）")
            parts.append(f"{row}. {group['application']} | " + " | ".join(details))
        parts.append("可合并边界 " + ("、".join(f"{a}+{b}" for a, b in sorted(boundaries)) or "无"))
        if findings:
            parts.extend(["", "候选风险", *finding_lines(findings)])
        try:
            edit = await self.model.ask(
                session,
                ReportEdit,
                EDIT_REPORT,
                {"groups": [{"id": key} for key in by_id]},
                user_text="\n".join(parts),
                final=True,
            )
        except ModelFailure as exc:
            LOG.warning("Monitor final report editor failed session=%s: %s", session, exc)
            return {**narrative, "partial": True}
        owners = {ref.evidence_id: (a, ref) for a in activities for ref in a.evidence}
        visual = []
        valid = (
            [row for item in edit.entries for row in item.rows] == list(by_id)
            and all(
                (left, right) in boundaries
                for item in edit.entries
                for left, right in zip(item.rows, item.rows[1:])
            )
            and all(
                sum(bool(by_id[row]["attachment"]) for row in item.rows) <= 1
                for item in edit.entries
            )
        )
        removed = set()
        if valid:
            for item in edit.entries:
                group = by_id[item.rows[0]]
                sources = [by_id[row] for row in item.rows]
                group.update(
                    title=item.title,
                    description=item.description,
                    end_ms=max(source["end_ms"] for source in sources),
                    attachment=next(
                        (source["attachment"] for source in sources if source["attachment"]), None
                    ),
                )
                removed.update(by_id[row]["id"] for row in item.rows[1:])
                request = item.evidence_request
                candidate = aliases.get(request.evidence_id) if request else None
                if (
                    not group["attachment"]
                    and candidate
                    and candidate[0] in item.rows
                    and len(visual) < 2
                ):
                    activity, ref = owners[candidate[1]]
                    result = await self.review(
                        session, live, activity, ref, request.question, final=True
                    )
                    visual.append(result)
                    if (
                        result["verdict"] != "unavailable"
                        and result.get("context_matches") is not False
                    ):
                        group["attachment"] = ref.model_dump()
        else:
            LOG.warning("Monitor report editor returned an invalid row plan session=%s", session)
        return {
            **narrative,
            "groups": [group for group in groups if group["id"] not in removed],
            "overview": "\n".join(edit.overview),
            "recommendation": edit.recommendation,
            "reader_findings": [
                findings[key] for key in dict.fromkeys(edit.finding_ids) if key in findings
            ],
            "visual": visual,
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
                contexts = {(a.app, a.context) for a in items if a.kind != "idle"}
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
                narrative = await self.edit_report(session, live, activities, results, finalized)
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
