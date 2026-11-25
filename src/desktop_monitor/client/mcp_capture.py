import base64
import importlib.util
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent

from desktop_monitor.client.display import contains_window


class CaptureError(Exception):
    pass


def resolve_mcp_script(project_root: Path | None, executable: str, explicit: Path | None):
    if explicit is not None:
        if not explicit.is_file():
            raise CaptureError("--mcp-script must point to an existing Python script.")
        return explicit.resolve()
    if project_root is not None:
        for script in (
            project_root / "vendor" / "desktop-mcp" / "run_mcp.py",
            project_root.parent / "desktop-mcp" / "run_mcp.py",
        ):
            if script.is_file():
                return script.resolve()

    if executable == sys.executable:
        installed = importlib.util.find_spec("desktop_mcp") is not None
    else:
        try:
            probe = subprocess.run(
                [
                    executable,
                    "-c",
                    "from importlib.util import find_spec; "
                    'raise SystemExit(0 if find_spec("desktop_mcp") else 1)',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CaptureError("--mcp-python could not start a Python interpreter.") from exc
        installed = probe.returncode == 0
    if installed:
        return None
    raise CaptureError(
        "Desktop MCP was not found. Initialize vendor/desktop-mcp with "
        "'git submodule update --init --recursive', use a sibling desktop-mcp checkout, "
        "or specify --mcp-script."
    )


class MCP:
    def __init__(self, session):
        self.session = session
        self.capture_id = None
        self.capture_size: tuple[int, int] | None = None

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        executable: str,
        script: Path | None = None,
        *,
        full_display=False,
        capture_size: tuple[int, int] | None = None,
    ):
        args = ["-m", "desktop_mcp"] if script is None else [str(script.resolve())]
        params = StdioServerParameters(command=executable, args=args)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            required = {
                "list_displays",
                "capture_start",
                "capture_get_before",
                "capture_get_after",
                "capture_stop",
            }
            if missing := required - tools.keys():
                raise CaptureError(
                    f"Desktop MCP is missing capture tools: {', '.join(sorted(missing))}"
                )
            capture_schema = tools["capture_start"].inputSchema
            if full_display and "window_id" in capture_schema.get("required", []):
                raise CaptureError("Update Desktop MCP to 0.3.0 or newer for full-display capture.")
            client = cls(session)
            if {"max_width", "max_height"} <= capture_schema.get("properties", {}).keys():
                client.capture_size = capture_size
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
        display = next((d for d in displays if d["is_primary"]), None)
        if display is None or not contains_window(
            (
                display["left"],
                display["top"],
                display["left"] + display["width"],
                display["top"] + display["height"],
            ),
            bounds,
        ):
            raise CaptureError("The capture bounds must fit fully within the primary display.")
        args = {
            "display_id": display["display_id"],
            "region": {
                "x": left - display["left"],
                "y": top - display["top"],
                "width": right - left,
                "height": bottom - top,
            },
        }
        if window is not None:
            args["window_id"] = window
        if fps is not None:
            args["fps"] = fps
        if self.capture_size is not None:
            args["max_width"], args["max_height"] = self.capture_size
        result = await self.call("capture_start", args)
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
