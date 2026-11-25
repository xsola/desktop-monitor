import argparse
import asyncio
import ipaddress
import os
import sys
from pathlib import Path

from dotenv import load_dotenv


def main():
    parser = argparse.ArgumentParser(prog="desktop-monitor")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Run the WebSocket and HTTP server.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--data", type=Path, default=Path("data"))
    serve.add_argument("--demo", action="store_true", help="Use a deterministic offline model.")
    sub.add_parser("windows", help="List visible, titled windows.")
    for name in ("demo", "record"):
        command = sub.add_parser(name)
        command.add_argument("--server", default="http://127.0.0.1:8765")
        command.add_argument("--output", type=Path, default=Path("outputs/report.md"))
        if name == "record":
            command.add_argument("--window", type=lambda value: int(value, 0), required=True)
            command.add_argument("--duration", type=int, default=60)
            command.add_argument("--fps", type=int, choices=range(1, 16), default=12)
            command.add_argument("--mcp-python", default=sys.executable)
    args = parser.parse_args()
    load_dotenv(Path.cwd() / ".env")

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
            create_app(args.data, demo=args.demo),
            host=args.host,
            port=args.port,
            ws_max_size=262144,
        )
        return

    from desktop_monitor.client.session import demo, record
    from desktop_monitor.client.transport import export_report

    if args.command in {"windows", "record"} and sys.platform != "win32":
        parser.error("Windows is required for local desktop collection.")
    if args.command == "windows":
        from desktop_monitor.client.event_source import windows

        for handle, title in windows():
            print(f"{handle}\t{title}")
        return
    if args.output.suffix.lower() != ".md":
        parser.error("--output must be a Markdown (.md) path.")
    if args.command == "demo":
        session = asyncio.run(demo(args.server))
    else:
        from desktop_monitor.client.event_source import windows

        title = dict(windows()).get(args.window)
        if title is None or args.duration <= 0:
            parser.error("Select a visible window and a positive duration.")
        print(
            f"Recording for {args.duration}s. Bring the selected window to the foreground.",
            file=sys.stderr,
            flush=True,
        )
        session = asyncio.run(
            record(args.server, args.window, title, args.duration, args.mcp_python, args.fps)
        )
    asyncio.run(export_report(args.server, session, args.output))
    print(f"{args.output} ({session})")
    print(f"{args.server.rstrip('/')}/sessions/{session}/report.md")


if __name__ == "__main__":
    main()
