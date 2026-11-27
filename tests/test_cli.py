import asyncio
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from desktop_monitor.__main__ import choose_window
from desktop_monitor.client import mcp_capture
from desktop_monitor.client import session as client_session


def test_mcp_discovery_prefers_source_checkouts_then_installed_package(tmp_path, monkeypatch):
    root = tmp_path / "desktop-monitor"
    vendor = root / "vendor" / "desktop-mcp" / "run_mcp.py"
    sibling = tmp_path / "desktop-mcp" / "run_mcp.py"
    override = tmp_path / "override.py"
    monkeypatch.setattr(mcp_capture.importlib.util, "find_spec", lambda name: object())
    for file in (vendor, sibling, override):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    resolve = mcp_capture.resolve_mcp_script
    assert resolve(root, sys.executable, override) == override
    assert resolve(root, sys.executable, None) == vendor
    vendor.unlink()
    assert resolve(root, sys.executable, None) == sibling
    sibling.unlink()
    assert resolve(root, sys.executable, None) is None
    monkeypatch.setattr(mcp_capture.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(mcp_capture.CaptureError, match="Install desktop-mcp"):
        resolve(root, sys.executable, None)
    with pytest.raises(mcp_capture.CaptureError, match="existing Python script"):
        resolve(root, sys.executable, vendor)


def test_record_targets_primary_display_without_an_explicit_window():
    windows = {123456: "First window", 987654: "Second window"}
    assert choose_window({}, None) == (None, "主屏")
    assert choose_window(windows, 123456) == (123456, "First window")
    with pytest.raises(ValueError, match="--window"):
        choose_window(windows, 42)


def test_capture_rejects_secondary_and_cross_display_windows():
    async def check():
        capture = mcp_capture.MCP(None)
        requests = []

        async def call(name, args=None):
            requests.append((name, args))
            if name == "list_displays":
                return SimpleNamespace(
                    structuredContent={
                        "displays": [
                            {
                                "display_id": "secondary",
                                "left": -800,
                                "top": 0,
                                "width": 800,
                                "height": 600,
                                "is_primary": False,
                            },
                            {
                                "display_id": "primary",
                                "left": 0,
                                "top": 0,
                                "width": 1000,
                                "height": 800,
                                "is_primary": True,
                            },
                        ]
                    }
                )
            return SimpleNamespace(
                structuredContent={"clock": "windows_tick_ms", "capture_id": "c1"}
            )

        capture.call = call
        for rectangle in [(-600, 20, -500, 100), (-10, 20, 80, 100)]:
            with pytest.raises(mcp_capture.CaptureError, match="primary display"):
                await capture.start(123, rectangle, 12)
        assert [name for name, _ in requests] == ["list_displays", "list_displays"]
        await capture.start(123, (50, 20, 120, 150), 8)
        assert requests[-1][1]["display_id"] == "primary"
        assert requests[-1][1]["fps"] == 8
        await capture.start(None, (0, 0, 1000, 800), None)
        assert requests[-1][1]["region"] == {"x": 0, "y": 0, "width": 1000, "height": 800}
        assert "window_id" not in requests[-1][1]
        assert "fps" not in requests[-1][1]

    asyncio.run(check())


@pytest.mark.parametrize("duration", [None, 3600])
def test_record_duration_is_optional_and_manual_stop_finalizes(monkeypatch, duration):
    async def check():
        now = 0
        capture_started = asyncio.Event()
        queued = []
        ready = asyncio.Event()
        finished = []

        class Events:
            def __init__(self, window, loop):
                self.queue = asyncio.Queue()
                self.dropped = 0

            async def __aenter__(self):
                nonlocal now
                now = 3_601_000
                return self

            async def __aexit__(self, *_):
                pass

        class Capture:
            capture_id = None

            async def start(self, *args):
                self.capture_id = "capture"
                capture_started.set()

            async def stop(self):
                self.capture_id = None

        async def finish(dropped):
            finished.append(dropped)

        @asynccontextmanager
        async def transport(*args):
            yield SimpleNamespace(
                ready=ready, overflow=False, enqueue=queued.extend, finish=finish, session="s1"
            )

        @asynccontextmanager
        async def mcp(*args, **kwargs):
            yield Capture()
            assert asyncio.current_task().cancelling() == 0

        monkeypatch.setattr(
            client_session, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr)
        )
        monkeypatch.setattr(client_session.Transport, "open", transport)
        monkeypatch.setattr(client_session.MCP, "connect", mcp)
        monkeypatch.setitem(
            sys.modules,
            "desktop_monitor.client.event_source",
            SimpleNamespace(
                EventSource=Events,
                physical_coordinates=lambda: None,
                ticks=lambda: now,
                scope=lambda handle: (0, 0, 100, 100),
            ),
        )
        task = asyncio.create_task(
            client_session.record("local", None, "Primary", duration, "python", 12)
        )
        if duration is None:
            await asyncio.wait_for(capture_started.wait(), timeout=2)
            assert not task.done()
            task.cancel()
        assert await asyncio.wait_for(task, timeout=2) == "s1"
        assert finished == [0]
        assert capture_started.is_set() == (duration is None)
        if duration is None:
            assert any(activity.kind == "window_change" for activity in queued)

    asyncio.run(check())
