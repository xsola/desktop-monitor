import html
from collections import Counter
from datetime import UTC, datetime
from math import ceil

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


def report_groups(activities, batches, segments):
    confirmed = {
        item for batch in batches if batch["state"] == "analyzed" for item in batch["activity_ids"]
    }
    source_groups = []
    for activity in activities:
        if activity.activity_id not in confirmed or activity.kind not in ACTIVITY_LABELS:
            continue
        if (
            not source_groups
            or activity.app != source_groups[-1][-1].app
            or activity.start_ms - source_groups[-1][0].start_ms >= 120_000
        ):
            source_groups.append([])
        source_groups[-1].append(activity)
    width = max(1, ceil(len(source_groups) / 16))
    groups = []
    attachments = {ref for segment in segments for ref in segment["attachments"]}
    for index in range(0, len(source_groups), width):
        items = [item for group in source_groups[index : index + width] for item in group]
        applications = list(dict.fromkeys(item.app for item in items if item.app))
        application = "、".join(app[:90] for app in applications[:3]) or "桌面"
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
        refs = [ref for item in items for ref in item.evidence if ref.evidence_id in attachments]
        evidence = next((ref for ref in refs if ref.phase == "after"), refs[0] if refs else None)
        groups.append(
            {
                "id": f"g{len(groups) + 1}",
                "application": application,
                "start_ms": min(item.start_ms for item in items),
                "end_ms": max(item.end_ms for item in items),
                "activities": dict(kinds),
                "summaries": summaries[:3],
                "title": "界面操作",
                "description": "观察到" + "、".join(kinds) + "。",
                "attachment": evidence.model_dump() if evidence else None,
            }
        )
    return groups


def _cell(value) -> str:
    text = html.escape(str(value), quote=False).replace("\\", "\\\\")
    for mark in ("|", "[", "]", "`", "*", "_", "!", "~"):
        text = text.replace(mark, "\\" + mark)
    return " ".join(text.split())


def build_report(session, record, activities, batches, segments, narrative, usage):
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
    risk_levels = {"normal": 0, "low": 1, "medium": 2, "high": 3}
    resolved_risk = max(
        [narrative["risk"], *(finding["risk"] for finding in findings)],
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
        "recorded_at": datetime.fromtimestamp(record["created"], UTC).isoformat(),
        "duration_ms": max((a.end_ms for a in activities), default=0),
        "risk": risk,
        "overview": narrative["overview"],
        "entries": [
            {key: value for key, value in group.items() if key not in {"summaries", "activities"}}
            for group in narrative.get("groups", [])
        ],
        "recommendation": narrative.get("recommendation", ""),
        "findings": findings,
        "timeline": timeline,
        "segments": segments,
        "visual_reviews": [item for batch in batches for item in batch["visual"]],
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
    lines = [
        "# Desktop Monitor 审查报告",
        "",
        f"审查时段：{report['recorded_at']}，记录跨度 {report['duration_ms'] / 1000:.1f} 秒",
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
    if report["findings"]:
        lines += [f"- **{RISK_LABELS[f['risk']]}** {_cell(f['text'])}" for f in report["findings"]]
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
        attachment = (
            f'<img src="evidence/{ref["evidence_id"]}" width="320" alt="活动截图">'
            f"<br>{ref['captured_ms'] / 1000:.2f}s"
            if ref
            else ""
        )
        lines.append(
            f"| {entry['start_ms'] / 1000:.2f}s–{entry['end_ms'] / 1000:.2f}s "
            f"| {_cell(entry['application'])} | {_cell(entry['title'])} "
            f"| {_cell(entry['description'])} | {attachment} |"
        )
    recommendation = report["recommendation"] or "如需核对细节，可查看相关活动和可用截图。"
    lines += ["", "## 处置建议", "", _cell(recommendation)]
    return "\n".join(lines) + "\n"
