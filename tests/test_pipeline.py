import asyncio
import json
import socket
import threading
import time

import uvicorn
from fastapi.testclient import TestClient

from desktop_monitor.client.preprocess import EvidenceCache, Input, Preprocess
from desktop_monitor.client.session import demo
from desktop_monitor.client.transport import export_report
from desktop_monitor.server.api import create_app
from desktop_monitor.server.session import Policy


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
        assert "report.evidence/" in markdown.read_text(encoding="utf-8")
        assert len(list((markdown.parent / "report.evidence").glob("*.jpg"))) == 1
    finally:
        server.should_exit = True
        thread.join(8)
        listener.close()


def test_reconnect_ack_and_partial_report_without_requested_image(tmp_path):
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
            for _ in range(6):
                message = wire.receive_json()
                if message["type"] == "evidence.request":
                    wire.send_json({"type": "evidence.unavailable", "evidence_id": "e1"})
                if message["type"] == "report.ready":
                    break
            assert message["type"] == "report.ready"
        report = client.get(f"/sessions/{session}/report").json()
        assert report["partial"] and len(report["timeline"]) == 1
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
