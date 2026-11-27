import asyncio
import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
import uvicorn
from fastapi.testclient import TestClient

from desktop_monitor.applications import application_identity
from desktop_monitor.client.preprocess import EvidenceCache, Input, Preprocess
from desktop_monitor.client.session import PacketBuffer, demo
from desktop_monitor.client.transport import export_report
from desktop_monitor.protocol import Activity, Digest, Evidence, RecordingClock
from desktop_monitor.server.api import create_app
from desktop_monitor.server.llm import ReportEdit, ReportEntry
from desktop_monitor.server.prompt_text import triage_input
from desktop_monitor.server.report import build_report, render, report_groups
from desktop_monitor.server.session import Live, Policy, Sessions
from desktop_monitor.server.storage import Storage


def test_demo_over_real_websocket_and_http(tmp_path):
    app = create_app(tmp_path / "store", demo=True)
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 8
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        base = f"http://127.0.0.1:{port}"
        session = asyncio.run(asyncio.wait_for(demo(base), timeout=12))
        markdown = tmp_path / "output" / "report.md"
        asyncio.run(export_report(base, session, markdown))
        report = json.loads(markdown.with_suffix(".json").read_text(encoding="utf-8"))
        assert not report["partial"]
        assert [a["count"] for a in report["timeline"]] == [9, 1]
        assert report["timeline"][0]["attachments"]
        assert len(report["entries"]) == 1
        assert '<img src="report.evidence/' in markdown.read_text(encoding="utf-8")
        assert "report.evidence/" in markdown.read_text(encoding="utf-8")
        assert len(list((markdown.parent / "report.evidence").glob("*.jpg"))) == 1
    finally:
        server.should_exit = True
        thread.join(8)
        listener.close()


@pytest.mark.parametrize("vision_enabled", [True, False])
def test_reconnect_ack_and_only_visual_analysis_requests_evidence(
    tmp_path, monkeypatch, vision_enabled
):
    monkeypatch.setenv("MONITOR_VISION_ENABLED", str(vision_enabled).lower())
    app = create_app(tmp_path, demo=True, policy=Policy(evidence_timeout=0.5))
    start = {"type": "capture.start", "version": 1, "capture_id": "test"}
    packet = {
        "type": "activity.digest",
        "seq": 1,
        "activities": [
            {
                "activity_id": "a1",
                "kind": "click",
                "app": "Demo",
                "start_ms": 10,
                "end_ms": 20,
                "source_step_range": [1, 1],
                "count": 1,
                "evidence": [{"evidence_id": "e1", "phase": "before", "captured_ms": 1}],
            }
        ],
    }
    with TestClient(app) as client:
        with client.websocket_connect("/ws/monitor") as wire:
            wire.send_json(start)
            session = wire.receive_json()["session_id"]
            wire.send_json(packet)
            assert wire.receive_json()["seq"] == 1
        with client.websocket_connect("/ws/monitor") as wire:
            wire.send_json(start)
            assert wire.receive_json()["seq"] == 1
            wire.send_json(packet)
            assert wire.receive_json()["seq"] == 1
            wire.send_json({"type": "capture.finished", "last_seq": 1})
            requests = []
            for _ in range(6):
                message = wire.receive_json()
                if message["type"] == "evidence.request":
                    requests.append(message["evidence_id"])
                    wire.send_json({"type": "evidence.unavailable", "evidence_id": "e1"})
                if message["type"] == "report.ready":
                    break
            assert message["type"] == "report.ready"
            assert requests == (["e1"] if vision_enabled else [])
        report = client.get(f"/sessions/{session}/report").json()
        assert report["partial"] is vision_enabled
        assert len(report["timeline"]) == 1
        assert report["timeline"][0]["attachments"] == []


def test_dense_clicks_request_at_most_two_frames_and_keep_counts():
    class Capture:
        def __init__(self):
            self.requests = []

        async def frame(self, phase, tick, cutoff=None):
            self.requests.append(phase)
            return None

    async def run():
        capture = Capture()
        processor = Preprocess("Demo", 0, capture, EvidenceCache())
        activities = []
        for number in range(30):
            tick = 100 + number * 60
            activities += await processor.feed(Input(tick, "down", "left", 42, (50, 50)))
            activities += await processor.feed(Input(tick + 15, "up", "left", 42, (50, 50)))
        activities += await processor.flush()
        assert [item.count for item in activities] == [30]
        assert activities[0].source_step_range == [1, 30]
        assert capture.requests == ["before", "after"]

    asyncio.run(run())


def test_packet_buffer_sends_at_15_seconds_or_64_activities():
    now = 0
    sent = []

    class Transport:
        def enqueue(self, items):
            if items:
                sent.append(Digest(type="activity.digest", seq=1, activities=list(items)))

    buffer = PacketBuffer(Transport(), lambda: now)
    activity = Activity(
        activity_id="a1",
        kind="click",
        app="Demo",
        start_ms=0,
        end_ms=1,
        source_step_range=[1, 1],
        count=1,
    )
    buffer.append([activity] * 63)
    assert not sent and not buffer.due(14_999, None)
    assert buffer.due(15_000, None)
    buffer.append([activity])
    assert len(sent[0].activities) == 64
    assert not buffer.due(15_000, None)


def test_triage_keeps_exact_sources_outside_the_text():
    rows = [
        Activity(
            activity_id=f"raw-{i}",
            kind="scroll",
            app="Chrome",
            context="Video",
            start_ms=i * 1000,
            end_ms=i * 1000,
            source_step_range=[i, i],
            count=2,
            detail="down",
            evidence=[
                Evidence(evidence_id=f"saved-{i}", phase="before", captured_ms=i * 1000 - 50)
            ],
        )
        for i in range(1, 4)
    ]
    text, mapping, evidence = triage_input(rows, [], {"saved-2", "saved-3"})
    assert mapping == {"1": ["raw-1", "raw-2", "raw-3"]}
    assert evidence["e1"][1].evidence_id == "saved-2"
    assert "[Chrome · Video]" in text and "×6" in text and "区间代表" in text
    assert all(key not in text for key in ("raw-", "saved-", "source_step_range", "1950"))


def test_triage_aggregates_ordinary_left_clicks_with_different_frames():
    items = [
        Activity(
            activity_id=f"a{i}",
            kind="click",
            app="VS Code",
            context="README",
            start_ms=tick,
            end_ms=tick + 50,
            source_step_range=[i, i],
            count=1,
            detail="left",
            urgent=i == 3,
            evidence=[Evidence(evidence_id=f"saved-{i}", phase="before", captured_ms=tick - 100)],
        )
        for i, tick in enumerate((1000, 8300, 9000), 1)
    ]
    text, rows, images = triage_input(items, [], None)
    assert rows == {"1": ["a1", "a2"], "2": ["a3"]}
    assert "左键点击 ×2。图 e1（区间代表，某次操作前）" in text
    assert [ref.evidence_id for _, ref in images.values()] == ["saved-1", "saved-3"]


@pytest.mark.parametrize("second_app", ["VS Code", "Chrome"])
def test_final_editor_can_merge_only_allowed_neighbors(tmp_path, second_app):
    class Model:
        vision_enabled = False

        async def ask(self, *args, user_text, **kwargs):
            assert ("可合并边界 1+2" in user_text) is (second_app == "VS Code")
            return ReportEdit(
                overview=["Checked project docs"],
                entries=[ReportEntry(rows=["1", "2"], title="Docs", description="Viewed docs")],
                recommendation="None",
            )

    activities = [
        Activity(
            activity_id=f"a{i}",
            kind="scroll",
            app=app,
            context=context,
            start_ms=i * 1000,
            end_ms=i * 1000,
            source_step_range=[i, i],
            count=1,
        )
        for i, (app, context) in enumerate([("VS Code", "README"), (second_app, "Guide")], 1)
    ]
    store = Storage(tmp_path)
    try:
        result = asyncio.run(
            Sessions(store, Model()).edit_report(
                "test",
                Live(),
                activities,
                [
                    {
                        "state": "analyzed",
                        "activity_ids": ["a1", "a2"],
                        "summary": "Looked at docs",
                        "visual": [],
                        "findings": [],
                    }
                ],
                [],
            )
        )
        groups = result["groups"]
        if second_app == "VS Code":
            assert len(groups) == 1
            assert (groups[0]["start_ms"], groups[0]["end_ms"]) == (1000, 2000)
        else:
            assert [group["application"] for group in groups] == ["VS Code", "Chrome"]
    finally:
        store.db.close()


def test_report_keeps_app_visits_separate_and_reuses_saved_evidence(tmp_path):
    assert application_identity("Long unrelated title", r"C:\Apps\chrome.exe") == (
        "Chrome",
        "Long unrelated title",
    )
    assert application_identity("Notes - Visual Studio Code") == ("VS Code", "Notes")
    activity = [
        Activity(
            activity_id=f"a{i}",
            kind="click",
            app=app,
            start_ms=tick,
            end_ms=tick + 500,
            source_step_range=[i, i],
            count=1,
            evidence=[Evidence(evidence_id="saved", phase="after", captured_ms=tick + 600)]
            if i == 4
            else [],
        )
        for i, (app, tick) in enumerate(
            [
                ("Long topic - Google Chrome", 500),
                ("Shell_TrayWnd", 1_100),
                ("Notes - Visual Studio Code", 2_000),
                ("Long topic - Google Chrome", 3_000),
            ],
            1,
        )
    ]
    store = Storage(tmp_path)
    try:
        session = store.start("replay")["id"]
        start = datetime(2026, 1, 1, 23, 59, 58, tzinfo=timezone(timedelta(hours=8)))
        packet = Digest(
            type="activity.digest",
            seq=1,
            activities=activity,
            clock=RecordingClock(
                recorded_at_ms=int(start.timestamp() * 1000), utc_offset_minutes=480
            ),
        )
        assert store.ingest(session, packet) == store.ingest(session, packet) == 1
        stored = [row.activity for row in store.activities(session)]
        store.put_evidence(session, "saved", b"sample")
        batches = [
            {
                "state": "analyzed",
                "activity_ids": [a.activity_id for a in stored],
                "summary": "Recorded activity",
                "findings": [],
                "visual": [],
            }
        ]
        groups = report_groups(stored, batches, store.evidence_ids(session), set())
        assert [group["application"] for group in groups] == ["Chrome", "VS Code", "Chrome"]
        assert groups[2]["attachment"]["evidence_id"] == "saved"
        report = build_report(
            session,
            store.session(session),
            stored,
            batches,
            [],
            {
                "groups": groups,
                "overview": "",
                "risk": "normal",
                "findings": [],
            },
            (0, 0),
        )
        assert report["recorded_at"] == "2026-01-01T23:59:58+08:00"
        assert report["clock_source"] == "client"
        assert [row["ranges"] for row in report["entries"]] == [
            [[500, 1000]],
            [[2000, 2500]],
            [[3000, 3500]],
        ]
        markdown = render(report)
        assert "| 23:59:58–23:59:59 | Chrome |" in markdown
        assert "| 2026-01-02 00:00:01–2026-01-02 00:00:01 | Chrome |" in markdown
        assert "UTC+08:00" in markdown
        assert '<img src="evidence/saved"' in markdown
    finally:
        store.db.close()
