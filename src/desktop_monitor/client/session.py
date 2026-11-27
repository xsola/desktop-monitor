import asyncio
import io
import sys
import time
from datetime import datetime

from PIL import Image

from desktop_monitor.applications import application_identity
from desktop_monitor.client.mcp_capture import MCP, CaptureError
from desktop_monitor.client.preprocess import EvidenceCache, Preprocess
from desktop_monitor.client.transport import Transport
from desktop_monitor.protocol import MAX_PACKET_ACTIVITIES, Activity, RecordingClock

PACKET_INTERVAL_MS = 15_000


def recording_clock():
    stamp = time.time_ns() // 1_000_000
    offset = datetime.fromtimestamp(stamp / 1000).astimezone().utcoffset()
    return RecordingClock(
        recorded_at_ms=stamp, utc_offset_minutes=int(offset.total_seconds() // 60)
    )


class PacketBuffer:
    def __init__(self, transport, ticks):
        self.items = []
        self.transport = transport
        self.ticks = ticks
        self.pending_since = None

    def append(self, items):
        for item in items:
            if not self.items:
                self.pending_since = self.ticks()
            self.items.append(item)
            if (
                len(self.items) >= MAX_PACKET_ACTIVITIES
                or item.urgent
                or item.kind == "idle"
                or (item.kind == "shortcut" and item.detail == "Ctrl+S")
            ):
                self.flush()

    def due(self, now, action_start):
        starts = [tick for tick in (self.pending_since, action_start) if tick is not None]
        return bool(starts) and now - min(starts) >= PACKET_INTERVAL_MS

    def flush(self):
        self.transport.enqueue(self.items)
        self.items.clear()
        self.pending_since = None


async def demo(server, *, image_config=None):
    cache = EvidenceCache(image_config)
    png = io.BytesIO()
    with Image.new("RGB", (96, 64), "#223b5e") as image:
        image.save(png, "PNG")
    async with cache, Transport.open(server, cache) as transport:
        transport.clock = recording_clock()
        ref = cache.put(({"frame_id": "demo", "ended_ms": 950}, png.getvalue()), "after", 0)
        transport.enqueue(
            [
                Activity(
                    activity_id="a1",
                    kind="scroll",
                    app="Demo Editor",
                    start_ms=100,
                    end_ms=500,
                    source_step_range=[1, 9],
                    count=9,
                    detail="向下滚动",
                    evidence=[ref] if ref else [],
                ),
                Activity(
                    activity_id="a10",
                    kind="shortcut",
                    app="Demo Editor",
                    start_ms=1200,
                    end_ms=1210,
                    source_step_range=[10, 10],
                    count=1,
                    detail="Ctrl+S",
                ),
            ]
        )
        await transport.finish()
        return transport.session


async def record(
    server, window, title, duration, executable, fps, *, mcp_script=None, image_config=None
):
    if sys.platform != "win32":
        raise RuntimeError("Desktop recording requires Windows.")
    from desktop_monitor.client.event_source import EventSource, physical_coordinates, scope, ticks

    physical_coordinates()
    cache = EvidenceCache(image_config)
    async with cache, Transport.open(server, cache) as transport:
        async with MCP.connect(
            executable,
            mcp_script,
            full_display=window is None,
            capture_size=(cache.image_config.max_width, cache.image_config.max_height),
        ) as capture:
            start = ticks()
            transport.clock = recording_clock()
            initial_app, initial_context = application_identity(title)
            processor = Preprocess(initial_app, start, capture, cache)
            packets = PacketBuffer(transport, ticks)
            last_input = start
            idle_since = None
            next_idle = start + 60_000
            deadline = None if duration is None else start + duration * 1000
            bounds = None
            retry_at = 0
            active_window = None

            async def boundary(now, detail, app=None, context=None):
                nonlocal idle_since
                if idle_since is not None and now > idle_since:
                    packets.append(await processor.add("idle", "", None, idle_since, now))
                    idle_since = None
                processor.boundary()
                packets.append(await processor.flush(now))
                packets.flush()
                if app:
                    processor.app = app[:200]
                    processor.context = context
                packets.append(await processor.add("window_change", detail, None, now, now))
                packets.append(await processor.flush(now))

            async with EventSource(window, asyncio.get_running_loop()) as events:
                try:
                    while (deadline is None or ticks() < deadline) and not (
                        transport.overflow or transport.ready.is_set()
                    ):
                        now = ticks()
                        current = scope(window)
                        if current != bounds:
                            await capture.stop()
                            if bounds is not None:
                                await boundary(
                                    now,
                                    "主屏布局变化"
                                    if window is None
                                    else "离开目标窗口或窗口边界变化",
                                )
                            if current is not None:
                                await boundary(
                                    now,
                                    "开始观察主屏" if window is None else "进入目标窗口",
                                    initial_app,
                                    initial_context,
                                )
                            active_window = None
                            bounds = current
                            last_input, next_idle = now, now + 60_000
                            while not events.queue.empty():
                                events.queue.get_nowait()
                        if bounds and not capture.capture_id and now >= retry_at:
                            try:
                                await capture.start(window, bounds, fps)
                            except CaptureError:
                                retry_at = ticks() + 1000
                        try:
                            raw = await asyncio.wait_for(events.queue.get(), timeout=0.10)
                        except TimeoutError:
                            raw = None
                        if raw and bounds and raw.tick >= start:
                            if raw.window is not None and (
                                raw.window != active_window
                                or raw.app != processor.app
                                or raw.context != processor.context
                            ):
                                await boundary(raw.tick, "切换操作上下文", raw.app, raw.context)
                                active_window = raw.window
                            if idle_since is not None and raw.tick > idle_since:
                                packets.append(
                                    await processor.add("idle", "", None, idle_since, raw.tick)
                                )
                                idle_since = None
                            last_input = max(last_input, raw.tick)
                            next_idle = last_input + 60_000
                            packets.append(await processor.feed(raw))
                        now = ticks()
                        if bounds and now >= next_idle:
                            packets.append(
                                await processor.add("idle", "", None, idle_since or last_input, now)
                            )
                            idle_since = now
                            next_idle = now + 60_000
                            packets.append(await processor.flush())
                            packets.flush()
                        if processor.current and events.queue.empty():
                            item = processor.current
                            gap = 500 if item.kind == "click" else 1000
                            if processor.click is None and now - start - item.end_ms >= gap:
                                packets.append(await processor.flush())
                        action_start = (
                            start + processor.current.start_ms if processor.current else None
                        )
                        if packets.due(now, action_start):
                            if processor.click is None:
                                packets.append(await processor.flush())
                            packets.flush()
                except (KeyboardInterrupt, asyncio.CancelledError) as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        # Clear the handled stop request before the MCP task group exits.
                        asyncio.current_task().uncancel()
                    print("Recording stopped. Finalizing the report…", file=sys.stderr, flush=True)
                now = ticks()
                if idle_since is not None and now > idle_since:
                    packets.append(await processor.add("idle", "", None, idle_since, now))
                packets.append(await processor.flush())
                packets.flush()
                processor.boundary()
                dropped = events.dropped + events.queue.qsize()
        await transport.finish(dropped)
        return transport.session
