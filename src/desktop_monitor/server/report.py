import html
from datetime import UTC, datetime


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
        f"整体风险等级：{_cell(report['risk'])}",
        "",
        "## 会话信息",
        "",
        f"会话：`{report['session_id']}`",
        "",
    ]
    if report["partial"]:
        lines += ["部分记录尚未分析或无法确认。", ""]
    lines += ["## 总体摘要", "", _cell(report["overview"]), "", "## 异常发现", ""]
    if report["findings"]:
        lines += [f"- **{_cell(f['risk'])}** {_cell(f['text'])}" for f in report["findings"]]
    else:
        lines += ["已分析记录中未报告可确认的异常。"]
    lines += [
        "",
        "## 操作明细",
        "",
        "| 时间 | 类型 | 应用 | 风险 | 操作描述 | 审查附件 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for a in report["timeline"]:
        refs = "、".join(f"[{item}](evidence/{item})" for item in a["attachments"])
        description = _cell(a["detail"] or a["kind"])
        lines.append(
            f"| {a['start_ms'] / 1000:.2f}s–{a['end_ms'] / 1000:.2f}s | {_cell(a['kind'])} "
            f"| {_cell(a['app'])} | {_cell(a['risk'])} | {description} ×{a['count']} | {refs} |"
        )
    return "\n".join(lines) + "\n"
