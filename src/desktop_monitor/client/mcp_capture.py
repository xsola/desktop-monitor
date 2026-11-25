import base64
from contextlib import asynccontextmanager

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent


class CaptureError(Exception):
    pass


class MCP:
    def __init__(self, session):
        self.session = session
        self.capture_id = None

    @classmethod
    @asynccontextmanager
    async def connect(cls, executable: str):
        params = StdioServerParameters(command=executable, args=["-m", "desktop_mcp"])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            required = {
                "list_displays",
                "capture_start",
                "capture_get_before",
                "capture_get_after",
                "capture_stop",
            }
            if missing := required - names:
                raise CaptureError(
                    f"Desktop MCP is missing capture tools: {', '.join(sorted(missing))}"
                )
            client = cls(session)
            try:
                yield client
            finally:
                await client.stop()

    async def call(self, name, args=None):
        result = await self.session.call_tool(name, args)
        if result.isError:
            data = result.structuredContent or {}
            raise CaptureError(data.get("message", f"{name} failed"))
        return result

    async def start(self, window, bounds, fps):
        left, top, right, bottom = bounds
        response = await self.call("list_displays")
        displays = response.structuredContent["displays"]
        display = next(
            (
                d
                for d in displays
                if d["left"] <= left < right <= d["left"] + d["width"]
                and d["top"] <= top < bottom <= d["top"] + d["height"]
            ),
            None,
        )
        if display is None:
            raise CaptureError("The selected window must fit within one display.")
        result = await self.call(
            "capture_start",
            {
                "display_id": display["display_id"],
                "window_id": window,
                "fps": fps,
                "region": {
                    "x": left - display["left"],
                    "y": top - display["top"],
                    "width": right - left,
                    "height": bottom - top,
                },
            },
        )
        if result.structuredContent["clock"] != "windows_tick_ms":
            raise CaptureError("Unexpected capture clock.")
        self.capture_id = result.structuredContent["capture_id"]

    async def stop(self):
        if self.capture_id:
            try:
                await self.call("capture_stop", {"capture_id": self.capture_id})
            finally:
                self.capture_id = None

    async def frame(self, phase, tick, cutoff=None):
        if not self.capture_id:
            return None
        args = {"capture_id": self.capture_id, "event_tick_ms": tick}
        if phase == "after":
            args["end_tick_ms"] = cutoff
        try:
            result = await self.call(f"capture_get_{phase}", args)
        except CaptureError:
            return None
        data = result.structuredContent
        if not data or data["status"] != "available":
            return None
        block = next((item for item in result.content if isinstance(item, ImageContent)), None)
        return (data, base64.b64decode(block.data, validate=True)) if block else None
