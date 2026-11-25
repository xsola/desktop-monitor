import asyncio
import hmac
import io
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from PIL import Image, UnidentifiedImageError
from pydantic import ValidationError

from desktop_monitor.config import EvidenceImageConfig
from desktop_monitor.protocol import (
    Digest,
    Finished,
    Start,
    Unavailable,
)
from desktop_monitor.server.llm import Model
from desktop_monitor.server.session import Sessions
from desktop_monitor.server.storage import Storage


def create_app(
    root: Path,
    *,
    demo: bool = False,
    policy=None,
    token: str | None = None,
    image_config: EvidenceImageConfig | None = None,
):
    image_config = image_config or EvidenceImageConfig()

    @asynccontextmanager
    async def lifespan(app):
        store = Storage(root)
        try:
            model = Model(store, demo=demo)
            app.state.sessions = Sessions(store, model, policy)
            for row in store.unfinished():
                app.state.sessions.activate(row["id"])
            try:
                yield
            finally:
                await app.state.sessions.close()
                await model.close()
        finally:
            store.db.close()

    app = FastAPI(title="Desktop Monitor", lifespan=lifespan)
    secret = token if token is not None else os.getenv("MONITOR_TOKEN", "")

    def authorized(header):
        return not secret or hmac.compare_digest(
            (header or "").encode(), f"Bearer {secret}".encode()
        )

    def check(request, session):
        if not authorized(request.headers.get("authorization")):
            raise HTTPException(401)
        manager = app.state.sessions
        if not manager.storage.session(session):
            raise HTTPException(404)
        return manager

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.websocket("/ws/monitor")
    async def wire(socket: WebSocket):
        if not authorized(socket.headers.get("authorization")):
            await socket.close(code=1008)
            return
        await socket.accept()
        manager = app.state.sessions
        session = None
        live = None
        try:
            first = await asyncio.wait_for(socket.receive_text(), 10)
            start = Start.model_validate_json(first)
            row = manager.storage.start(start.capture_id)
            session = row["id"]
            live = manager.activate(session)
            async with live.send_lock:
                previous = live.socket
                live.socket = socket
                if previous is not None:
                    await previous.close(code=1001)
                await socket.send_json(
                    {
                        "type": "capture.started",
                        "session_id": session,
                        "seq": row["seq"],
                        "state": row["state"],
                    }
                )
            if row["state"] == "ready":
                await manager.send(live, {"type": "report.ready", "session_id": session})
            else:
                for item in tuple(live.awaiting_evidence):
                    await manager.send(live, {"type": "evidence.request", "evidence_id": item})
            live.changed.set()
            while live.socket is socket:
                raw = await socket.receive_text()
                if live.socket is not socket:
                    break
                if len(raw) > 256 * 1024:
                    raise ValueError("Message too large.")
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("Invalid message.")
                match message.get("type"):
                    case "activity.digest":
                        sequence = manager.storage.ingest(session, Digest.model_validate(message))
                        await manager.send(live, {"type": "activity.ack", "seq": sequence})
                        live.changed.set()
                    case "capture.finished":
                        finished = Finished.model_validate(message)
                        latest = manager.storage.session(session)
                        if latest["seq"] != finished.last_seq:
                            raise ValueError("Unacknowledged activity sequence.")
                        manager.storage.finish(session, finished.dropped)
                        live.changed.set()
                        if latest["state"] == "ready":
                            await manager.send(
                                live, {"type": "report.ready", "session_id": session}
                            )
                    case "evidence.unavailable":
                        item = Unavailable.model_validate(message)
                        manager.resolve(session, item.evidence_id, None)
                    case _:
                        raise ValueError("Unknown message type.")
        except WebSocketDisconnect:
            pass
        except (ValueError, ValidationError, TimeoutError):
            await socket.close(code=1008)
        finally:
            if live and live.socket is socket:
                live.socket = None
                live.detached_at = time.monotonic()
                live.changed.set()
                if manager.storage.session(session)["state"] == "ready":
                    manager.live.pop(session, None)

    @app.put("/sessions/{session}/evidence/{evidence_id}")
    async def put_evidence(session: str, evidence_id: str, request: Request):
        manager = check(request, session)
        live = manager.live.get(session)
        existing = manager.storage.get_evidence(session, evidence_id)
        if not (existing is not None or (live and evidence_id in live.awaiting_evidence)):
            raise HTTPException(404)
        data = bytearray()
        async for chunk in request.stream():
            if len(chunk) + len(data) > image_config.max_bytes:
                raise HTTPException(413)
            data.extend(chunk)
        body = bytes(data)
        try:
            with Image.open(io.BytesIO(body)) as image:
                if (
                    image.format not in {"PNG", "JPEG"}
                    or image.width > image_config.max_width
                    or image.height > image_config.max_height
                ):
                    raise ValueError("Unsupported image.")
                image.verify()
        except (ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
            raise HTTPException(422, "Invalid evidence image.") from exc
        try:
            manager.storage.put_evidence(session, evidence_id, body)
        except ValueError as exc:
            raise HTTPException(409, "Evidence conflict.") from exc
        manager.resolve(session, evidence_id, body)
        return {"status": "stored"}

    @app.get("/sessions/{session}/evidence/{evidence_id}")
    async def read_evidence(session: str, evidence_id: str, request: Request):
        body = check(request, session).storage.get_evidence(session, evidence_id)
        if body is None:
            raise HTTPException(404)
        return Response(
            body, media_type="image/png" if body.startswith(b"\x89PNG") else "image/jpeg"
        )

    @app.get("/sessions/{session}/report")
    async def read_report(session: str, request: Request):
        row = check(request, session).storage.session(session)
        if not row["report"]:
            raise HTTPException(409, "Report is not ready.")
        return json.loads(row["report"])

    @app.get("/sessions/{session}/report.md")
    async def markdown(session: str, request: Request):
        row = check(request, session).storage.session(session)
        if not row["markdown"]:
            raise HTTPException(409, "Report is not ready.")
        return Response(row["markdown"], media_type="text/markdown")

    return app
