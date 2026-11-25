import argparse
import asyncio
import io
import ipaddress
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from desktop_monitor.config import load_evidence_image_config


def choose_window(visible: dict[int, str], handle: int | None):
    if handle is None:
        return None, "主屏"
    if handle not in visible:
        raise ValueError("--window must be the handle of a visible window on the primary display.")
    return handle, visible[handle]


def main(*, project_root: Path | None = None):
    parser = argparse.ArgumentParser(prog="desktop-monitor")
    parser.add_argument("--config", type=Path, help="Path to the Monitor TOML configuration.")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Run the WebSocket and HTTP server.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--data", type=Path, default=Path("data"))
    serve.add_argument("--demo", action="store_true", help="Use a deterministic offline model.")
    sub.add_parser("windows", help="List visible, titled windows on the primary display.")
    for name in ("demo", "record"):
        command = sub.add_parser(name)
        command.add_argument("--server", default="http://127.0.0.1:8765")
        command.add_argument("--output", type=Path, default=Path("outputs/report.md"))
        if name == "record":
            command.add_argument(
                "--window",
                type=lambda value: int(value, 0),
                help="Limit recording to this window handle. The default records the primary display.",
            )
            command.add_argument(
                "--duration",
                type=int,
                metavar="SECONDS",
                help="Stop after this many seconds. By default, record until Ctrl+C.",
            )
            command.add_argument(
                "--fps",
                type=int,
                choices=range(1, 16),
                help="Override the Desktop MCP target FPS for this session.",
            )
            command.add_argument("--mcp-python", default=sys.executable)
            command.add_argument(
                "--mcp-script", type=Path, help="Override automatic Desktop MCP discovery."
            )
    args = parser.parse_args()
    load_dotenv((project_root or Path.cwd()) / ".env")
    if project_root is None:
        source_root = Path(__file__).resolve().parents[2]
        if (source_root / "run_monitor.py").is_file():
            project_root = source_root
    if args.command != "windows":
        try:
            config_path = args.config or ((project_root or Path.cwd()) / "config.toml")
            image_config = load_evidence_image_config(config_path, required=args.config is not None)
        except (OSError, ValueError) as exc:
            parser.error(f"{config_path}: {exc}")

    if args.command == "serve":
        import uvicorn

        from desktop_monitor.server.api import create_app

        is_local = args.host == "localhost" or (
            args.host in {"127.0.0.1", "::1"} and ipaddress.ip_address(args.host).is_loopback
        )
        if not is_local and not os.getenv("MONITOR_TOKEN"):
            parser.error("MONITOR_TOKEN is required when listening beyond localhost.")
        if not args.demo and not os.getenv("DEEPSEEK_API_KEY"):
            parser.error("Set DEEPSEEK_API_KEY or pass --demo.")
        uvicorn.run(
            create_app(args.data, demo=args.demo, image_config=image_config),
            host=args.host,
            port=args.port,
            ws_max_size=262144,
        )
        return

    from desktop_monitor.client.session import demo, record
    from desktop_monitor.client.transport import export_report

    if args.command in {"windows", "record"}:
        if sys.platform != "win32":
            parser.error("Windows is required for local desktop collection.")
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(errors="backslashreplace")
    if args.command == "windows":
        from desktop_monitor.client.event_source import windows

        for handle, title in windows():
            print(f"{handle}\t{title}")
        return
    if args.output.suffix.lower() != ".md":
        parser.error("--output must be a Markdown (.md) path.")
    if args.command == "demo":
        session = asyncio.run(demo(args.server, image_config=image_config))
    else:
        from desktop_monitor.client.event_source import windows
        from desktop_monitor.client.mcp_capture import CaptureError, resolve_mcp_script

        if args.duration is not None and args.duration <= 0:
            parser.error("--duration must be positive.")
        try:
            script = resolve_mcp_script(project_root, args.mcp_python, args.mcp_script)
            window, title = choose_window(
                dict(windows()) if args.window is not None else {}, args.window
            )
        except (ValueError, CaptureError) as exc:
            parser.error(str(exc))
        except KeyboardInterrupt:
            parser.exit(130, "\nRecording cancelled.\n")
        target = "the primary display" if window is None else "the selected foreground window"
        duration_message = "until Ctrl+C" if args.duration is None else f"for {args.duration}s"
        print(f"Recording {target} {duration_message}.", file=sys.stderr, flush=True)
        session = asyncio.run(
            record(
                args.server,
                window,
                title,
                args.duration,
                args.mcp_python,
                args.fps,
                mcp_script=script,
                image_config=image_config,
            )
        )
    asyncio.run(export_report(args.server, session, args.output))
    print(f"{args.output} ({session})")
    print(f"{args.server.rstrip('/')}/sessions/{session}/report.md")


if __name__ == "__main__":
    main()
