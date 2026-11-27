from collections.abc import Iterable

PHASE = {"before": "操作前", "after": "操作后", "representative": "区间代表"}
REPEATED_KEYS = {"Backspace", "Left", "Right", "Up", "Down"}
CLICK_GAP_MS = 10_000


def line(value: str, limit: int = 160) -> str:
    return " ".join(value.split())[:limit]


def action_text(activity) -> str:
    match activity.kind:
        case "click" | "drag":
            button = {"left": "左键", "right": "右键"}.get(activity.detail, "")
            return button + ("点击" if activity.kind == "click" else "拖动")
        case "scroll":
            return line(activity.detail, 40) or "滚动"
        case "shortcut":
            return "按 " + line(activity.detail, 32)
        case "text_input":
            return "输入文字"
        case "idle":
            return "未观察到有效输入"
        case _:
            return "切换窗口"


def triage_input(items, memory, available: set[str] | None):
    """Project source activities into numbered runs and keep IDs local to the server."""
    runs = []
    for activity in items:
        previous = runs[-1][-1] if runs else None
        ordinary_click = activity.kind == "click" and activity.detail == "left"
        if (
            previous
            and (
                activity.kind in {"scroll", "click", "text_input"}
                or (activity.kind == "shortcut" and activity.detail in REPEATED_KEYS)
            )
            and not activity.urgent
            and not previous.urgent
            and (activity.app, activity.context, activity.kind, activity.detail)
            == (previous.app, previous.context, previous.kind, previous.detail)
            and 0
            <= activity.start_ms - previous.end_ms
            <= (CLICK_GAP_MS if ordinary_click else 5000)
        ):
            runs[-1].append(activity)
        else:
            runs.append([activity])

    rows, images = {}, {}
    parts = []
    if memory:
        parts = ["前情"] + [line(text) for text in memory[-5:] if text] + [""]
    context = None
    for run in runs:
        first = run[0]
        next_context = first.app, first.context
        if context != next_context:
            context = next_context
            label = " · ".join(line(value, 96) for value in context if value)
            parts.append(f"[{label}]")
        if first.kind == "window_change" and not first.urgent and not first.evidence:
            continue
        number = str(len(rows) + 1)
        rows[number] = [item.activity_id for item in run]
        count = sum(item.count for item in run)
        description = action_text(first)
        duration = max(item.end_ms for item in run) - first.start_ms
        if count > 1:
            description += f" ×{count}"
        if duration >= 10000 or first.kind == "idle":
            description += f"，约 {max(1, round(duration / 1000))} 秒"
        if first.urgent:
            description += "（需优先核查）"
        refs = [
            (item, ref)
            for item in run
            for ref in item.evidence
            if available is None or ref.evidence_id in available
        ]
        if len(run) > 1 and refs:
            before = next((pair for pair in refs if pair[1].phase == "before"), refs[0])
            after = next((pair for pair in reversed(refs) if pair[1].phase == "after"), None)
            ordinary_click = first.kind == "click" and first.detail == "left"
            refs = [before] + ([after] if not ordinary_click and after and after != before else [])
        for item, ref in refs:
            alias = f"e{len(images) + 1}"
            images[alias] = (item, ref)
            phase = PHASE[ref.phase]
            if len(run) > 1 and ref.phase != "representative":
                phase = f"区间代表，某次操作{phase[-1]}"
            description += f"。图 {alias}（{phase}）"
        parts.append(f"{number}. {description}。")
    if not rows:
        parts.append("仅记录窗口上下文变化。")
    return "\n".join(parts), rows, images


def visual_input(activity, ref, question):
    context = " · ".join(line(value, 96) for value in (activity.app, activity.context) if value)
    return f"场景  {context}\n画面  {action_text(activity)}（{PHASE[ref.phase]}）\n问题  {line(question, 240)}"


def finding_lines(findings) -> Iterable[str]:
    for key, item in findings.items():
        yield f"{key} [{item['risk']}] {line(item['text'], 200)}"
