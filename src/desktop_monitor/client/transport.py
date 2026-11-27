import asyncio
import json
import os
from collections import deque
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


class Transport:
    def __init__(self, base, cache):
        self.base = base.rstrip("/")
        parsed = urlsplit(self.base)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.path
            or parsed.query
        ):
            raise ValueError("Use an HTTP(S) server origin.")
        self.url = urlunsplit(
            ("wss" if parsed.scheme == "https" else "ws", parsed.netloc, "/ws/monitor", "", "")
        )
        token = os.getenv("MONITOR_TOKEN")
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.cache = cache
        self.capture = uuid4().hex
        self.clock = None
        self.session = None
        self.outbox = deque()
        self.seq = 0
        self.ack = 0
        self.dropped = 0
        self.finished = False
        self.overflow = False
        self.ready = asyncio.Event()
        self.initialized = asyncio.Event()
        self.changed = asyncio.Event()
        self.error = None

    @classmethod
    @asynccontextmanager
    async def open(cls, base, cache):
        transport = cls(base, cache)
        async with httpx.AsyncClient(
            base_url=transport.base, headers=transport.headers, timeout=5, trust_env=False
        ) as client:
            transport.http = client
            task = asyncio.create_task(transport.run())
            try:
                await asyncio.wait_for(transport.initialized.wait(), 25)
                if transport.error:
                    raise transport.error
                yield transport
            finally:
                if not transport.ready.is_set() or transport.error:
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def enqueue(self, items):
        if not items:
            return
        if len(self.outbox) >= 128:
            self.dropped += len(items)
            self.overflow = True
            self.changed.set()
            return
        self.seq += 1
        self.outbox.append(
            {
                "type": "activity.digest",
                "seq": self.seq,
                "activities": [activity.model_dump(exclude_none=True) for activity in items],
                **({"clock": self.clock.model_dump()} if self.clock else {}),
            }
        )
        self.changed.set()

    def confirm(self, seq):
        if not self.ack <= seq <= self.seq:
            raise RuntimeError("The server returned an invalid sequence.")
        self.ack = seq
        while self.outbox and self.outbox[0]["seq"] <= seq:
            self.outbox.popleft()
        self.changed.set()

    async def finish(self, dropped=0):
        self.dropped += dropped
        self.finished = True
        self.changed.set()
        await asyncio.wait_for(self.ready.wait(), 240)
        if self.error:
            raise self.error

    async def run(self):
        deadline = None
        while not self.ready.is_set():
            try:
                async with connect(
                    self.url,
                    additional_headers=self.headers,
                    open_timeout=4,
                    proxy=None,
                    max_size=262144,
                ) as socket:
                    await socket.send(
                        json.dumps(
                            {"type": "capture.start", "version": 1, "capture_id": self.capture}
                        )
                    )
                    first = json.loads(await asyncio.wait_for(socket.recv(), 5))
                    if first.get("type") != "capture.started":
                        raise RuntimeError("The server rejected the recording handshake.")
                    self.session = first["session_id"]
                    self.confirm(first["seq"])
                    self.initialized.set()
                    deadline = None
                    if first["state"] == "ready":
                        self.ready.set()
                        return
                    await self.connected(socket)
            except (OSError, WebSocketException, TimeoutError):
                now = asyncio.get_running_loop().time()
                deadline = deadline or now + 18
                if now >= deadline:
                    self.fail("Monitor server disconnected and could not be reached.")
                    return
                await asyncio.sleep(0.5)
            except (RuntimeError, ValueError, KeyError) as exc:
                self.fail(str(exc))
                return

    def fail(self, message):
        self.error = RuntimeError(message)
        self.initialized.set()
        self.ready.set()

    async def connected(self, socket):
        received = asyncio.create_task(socket.recv())
        sent = self.ack
        finish_sent = False
        uploads = set()
        try:
            while not self.ready.is_set():
                if received.done():
                    event = json.loads(received.result())
                    received = asyncio.create_task(socket.recv())
                    match event.get("type"):
                        case "activity.ack":
                            self.confirm(event["seq"])
                        case "evidence.request":
                            uploads.add(
                                asyncio.create_task(self.upload(socket, event["evidence_id"]))
                            )
                        case "report.ready":
                            self.ready.set()
                            return
                completed = {task for task in uploads if task.done()}
                for task in completed:
                    task.result()
                uploads.difference_update(completed)
                self.changed.clear()
                for packet in tuple(self.outbox):
                    if packet["seq"] > sent:
                        await socket.send(json.dumps(packet, ensure_ascii=False))
                        sent = packet["seq"]
                if self.finished and self.ack == self.seq and not finish_sent:
                    await socket.send(
                        json.dumps(
                            {
                                "type": "capture.finished",
                                "last_seq": self.seq,
                                "dropped": self.dropped,
                            }
                        )
                    )
                    finish_sent = True
                update = asyncio.create_task(self.changed.wait())
                try:
                    await asyncio.wait(
                        {received, update, *uploads}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    update.cancel()
                    await asyncio.gather(update, return_exceptions=True)
        finally:
            received.cancel()
            for task in uploads:
                task.cancel()
            await asyncio.gather(received, *uploads, return_exceptions=True)

    async def upload(self, socket, item):
        data = self.cache.get(item)
        if data:
            try:
                response = await self.http.put(
                    f"/sessions/{self.session}/evidence/{item}", content=data
                )
                if response.is_success:
                    return
            except httpx.HTTPError:
                pass
        await socket.send(json.dumps({"type": "evidence.unavailable", "evidence_id": item}))


async def export_report(base, session, output):
    token = os.getenv("MONITOR_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    prefix = f"/sessions/{session}"
    async with httpx.AsyncClient(
        base_url=base, headers=headers, trust_env=False, timeout=10
    ) as http:
        report = (await http.get(prefix + "/report")).raise_for_status().json()
        markdown = (await http.get(prefix + "/report.md")).raise_for_status().text
        output.parent.mkdir(exist_ok=True, parents=True)
        evidence_dir = output.parent / f"{output.stem}.evidence"
        if "entries" in report:
            ids = dict.fromkeys(
                row["attachment"]["evidence_id"] for row in report["entries"] if row["attachment"]
            )
        else:
            ids = dict.fromkeys(item for row in report["timeline"] for item in row["attachments"])
        for item in ids:
            response = (await http.get(f"{prefix}/evidence/{item}")).raise_for_status()
            suffix = ".png" if response.headers["content-type"] == "image/png" else ".jpg"
            evidence_dir.mkdir(exist_ok=True)
            image = evidence_dir / (item + suffix)
            image.write_bytes(response.content)
            path = f"{quote(evidence_dir.name)}/{image.name}"
            markdown = markdown.replace(f"](evidence/{item})", f"]({path})").replace(
                f'src="evidence/{item}"', f'src="{path}"'
            )
        output.write_text(markdown, encoding="utf-8")
        output.with_suffix(".json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
