import html
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone

from desktop_monitor.applications import SYSTEM_SURFACES

ACTIVITY_LABELS = {
    "click": "点击",
    "scroll": "滚动",
    "shortcut": "使用快捷键",
    "text_input": "输入或编辑文字",
    "drag": "拖动",
}
RISK_LABELS = {
    "normal": "正常",
    "low": "关注",
    "medium": "警告",
    "high": "高危",
    "uncertain": "待确认",
}
BROWSERS = {"Chrome", "Edge", "Firefox", "Brave", "Opera", "Vivaldi"}


def report_groups(activities, batches, available, reviewed):
    confirmed = {
        item for batch in batches if batch["state"] == "analyzed" for item in batch["activity_ids"]
    }
    flagged = {
        ref
        for batch in batches
        for finding in batch["findings"]
        if finding["risk"] in {"low", "medium", "high"}
        for ref in finding["activity_ids"]
    }
    protected_ids = {
        ref
        for batch in batches
        for finding in batch["findings"]
        if finding["risk"] in {"medium", "high"}
        for ref in finding["activity_ids"]
    }
    source_groups = []
    last_app = None
    continuity = 0
    for activity in activities:
        if (
            activity.app in SYSTEM_SURFACES
            and not activity.urgent
            and activity.activity_id not in protected_ids
        ):
            continue
        if activity.kind == "idle":
            last_app = None
            continuity += 1
            continue
        if activity.app != last_app:
            continuity += 1
            last_app = activity.app
        if activity.activity_id not in confirmed or activity.kind not in ACTIVITY_LABELS:
            continue
        previous = source_groups[-1][1][-1] if source_groups else None
        if previous and activity.start_ms - previous.end_ms >= 120_000:
            continuity += 1
        if (
            previous is None
            or continuity != source_groups[-1][0]
            or (activity.context and previous.context and activity.context != previous.context)
        ):
            source_groups.append((continuity, []))
        source_groups[-1][1].append(activity)

    groups = []
    for interval, items in source_groups:
        application = items[0].app
        kinds = Counter()
        for item in items:
            kinds[ACTIVITY_LABELS[item.kind]] += item.count
        ids = {item.activity_id for item in items}
        summaries = [
            batch["summary"]
            for batch in batches
            if batch["state"] == "analyzed"
            and (source_ids := [item for item in batch["activity_ids"] if item in confirmed])
            and len(ids.intersection(source_ids)) > len(source_ids) / 2
        ]
        start, end = min(item.start_ms for item in items), max(item.end_ms for item in items)
        refs = sorted(
            ((item, ref) for item in items for ref in item.evidence),
            key=lambda pair: (
                pair[1].evidence_id not in reviewed,
                pair[0].activity_id not in flagged,
                pair[1].phase != "after",
                abs(2 * pair[1].captured_ms - start - end),
            ),
        )
        evidence = next((ref for _, ref in refs if ref.evidence_id in available), None)
        contexts = list(dict.fromkeys(item.context for item in items if item.context))
        actions = list(
            dict.fromkeys(
                f"{ACTIVITY_LABELS[item.kind]} {item.detail}"
                for item in items
                if item.detail and item.kind in {"shortcut", "scroll"}
            )
        )
        groups.append(
            {
                "id": f"g{len(groups) + 1}",
                "application": application,
                "start_ms": start,
                "end_ms": end,
                "continuity": interval,
                "activities": dict(kinds),
                "summaries": summaries[:3],
                "contexts": contexts[:4],
                "protected": any(
                    item.urgent or item.activity_id in protected_ids for item in items
                ),
                "actions": actions[:8],
                "title": f"{application} 中的活动",
                "description": "观察到" + "、".join(kinds) + "。",
                "attachment": evidence.model_dump() if evidence else None,
                "candidates": [ref.model_dump() for _, ref in refs[:2]] if not evidence else [],
            }
        )
    return groups


def can_merge_rows(left, right):
    return bool(
        left["application"] == right["application"]
        and left["continuity"] == right["continuity"]
        and not (left["protected"] or right["protected"])
        and 0 <= right["start_ms"] - left["end_ms"] <= 120_000
        and (
            set(left["contexts"]).intersection(right["contexts"])
            or not (left["contexts"] or right["contexts"])
            or left["application"] not in BROWSERS
        )
        and not (left["attachment"] and right["attachment"])
    )


def _cell(value) -> str:
    text = html.escape(str(value), quote=False).replace("\\", "\\\\")
    for mark in ("|", "[", "]", "`", "*", "_", "!", "~"):
        text = text.replace(mark, "\\" + mark)
    return " ".join(text.split())


def build_report(session, record, activities, batches, segments, narrative, usage):
    clock = record["recorded_at_ms"]
    if clock is None:
        recorded_at = datetime.fromtimestamp(record["created"], UTC).astimezone()
    else:
        offset = timezone(timedelta(minutes=record["utc_offset_minutes"]))
        recorded_at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=clock)
        recorded_at = recorded_at.astimezone(offset)
    processed = {}
    for batch in batches:
        processed.update(dict.fromkeys(batch["activity_ids"], batch["state"]))
    findings = []
    seen_findings = set()
    for item in [*segments, narrative]:
        for finding in item["findings"]:
            if finding["risk"] not in {"low", "medium", "high"}:
                continue
            key = (finding["text"], tuple(finding["activity_ids"]), finding["risk"])
            if key not in seen_findings:
                seen_findings.add(key)
                findings.append(finding)
    reader_findings = narrative.get("reader_findings", findings)
    risk_levels = {"normal": 0, "low": 1, "medium": 2, "high": 3}
    resolved_risk = max(
        [narrative["risk"], *(finding["risk"] for finding in reader_findings)],
        key=lambda risk: risk_levels.get(risk, -1),
    )
    counts = {
        state: list(processed.values()).count(state) for state in ("analyzed", "passive", "failed")
    }
    partial = bool(
        record["dropped"]
        or record["interrupted"]
        or counts["failed"]
        or len(activities) != len(processed)
        or narrative.get("partial")
        or any(s.get("partial") for s in segments)
    )
    risk = resolved_risk if resolved_risk != "normal" else ("uncertain" if partial else "normal")
    attachments = {}
    for segment in segments:
        attachments.update(segment["attachments"])
    entries = [
        (
            {
                key: group[key]
                for key in (
                    "id",
                    "application",
                    "start_ms",
                    "end_ms",
                    "title",
                    "description",
                    "attachment",
                )
            }
            | {"ranges": [[group["start_ms"], group["end_ms"]]]}
        )
        for group in narrative.get("groups", [])
    ]
    attachments.update(
        {entry["attachment"]["evidence_id"]: True for entry in entries if entry["attachment"]}
    )
    timeline = []
    for activity in activities:
        activity_risk = max(
            (f["risk"] for f in findings if activity.activity_id in f["activity_ids"]),
            default="normal",
            key=lambda label: risk_levels.get(label, -1),
        )
        timeline.append(
            {
                **activity.model_dump(),
                "risk": activity_risk,
                "analysis": processed.get(activity.activity_id, "failed"),
                "attachments": [
                    ref.evidence_id for ref in activity.evidence if ref.evidence_id in attachments
                ],
            }
        )
    return {
        "session_id": session,
        "recorded_at": recorded_at.isoformat(),
        "clock_source": "client" if clock is not None else "session_created",
        "duration_ms": max((a.end_ms for a in activities), default=0),
        "risk": risk,
        "overview": narrative["overview"],
        "entries": entries,
        "recommendation": narrative.get("recommendation", ""),
        "findings": findings,
        "reader_findings": reader_findings,
        "timeline": timeline,
        "segments": segments,
        "visual_reviews": [
            *(item for batch in batches for item in batch["visual"]),
            *narrative.get("visual", []),
        ],
        "partial": partial,
        "coverage": {
            **counts,
            "dropped": record["dropped"],
            "interrupted": bool(record["interrupted"]),
            "missing_report_evidence": sum(
                segment.get("missing_evidence", 0) for segment in segments
            ),
        },
        "model_usage": {"attempts": usage[0], "tokens": usage[1]},
    }


def render(report: dict) -> str:
    start = datetime.fromisoformat(report["recorded_at"])
    offset = start.strftime("%z")
    zone = f"UTC{offset[:3]}:{offset[3:]}" if offset else "当地时间"

    def time_at(ms):
        value = start + timedelta(milliseconds=ms)
        return value.strftime("%H:%M:%S" if value.date() == start.date() else "%Y-%m-%d %H:%M:%S")

    lines = [
        "# Desktop Monitor 审查报告",
        "",
        f"审查时段：{start:%Y-%m-%d %H:%M:%S} – {time_at(report['duration_ms'])}（{zone}）",
        f"整体风险等级：{RISK_LABELS[report['risk']]}",
        "",
        "## 会话信息",
        "",
        f"会话：`{report['session_id']}`",
        "",
    ]
    overview = report["overview"] or (
        "已确认的活动见下方时间线。" if report["entries"] else "本次会话没有可确认的操作。"
    )
    lines += [
        "## 总体摘要",
        "",
        *[f"- {_cell(point)}" for point in overview.splitlines()],
        "",
        "## 异常发现",
        "",
    ]
    if report["reader_findings"]:
        lines += [
            f"- **{RISK_LABELS[f['risk']]}** {_cell(f['text'])}" for f in report["reader_findings"]
        ]
    else:
        lines += ["已确认活动中未发现可确认的异常。"]
    lines += [
        "",
        "## 活动时间线",
        "",
        "| 时间 | 应用 | 活动 | 操作描述 | 审查附件 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for entry in report["entries"]:
        ref = entry["attachment"]
        interval = f"{time_at(entry['start_ms'])}–{time_at(entry['end_ms'])}"
        attachment = (
            f'<img src="evidence/{ref["evidence_id"]}" width="320" alt="活动截图">'
            f"<br>{time_at(ref['captured_ms'])}"
            if ref
            else ""
        )
        lines.append(
            f"| {interval} "
            f"| {_cell(entry['application'])} | {_cell(entry['title'])} "
            f"| {_cell(entry['description'])} | {attachment} |"
        )
    recommendation = report["recommendation"] or "如需核对细节，可查看相关活动和可用截图。"
    lines += ["", "## 处置建议", "", _cell(recommendation)]
    return "\n".join(lines) + "\n"
