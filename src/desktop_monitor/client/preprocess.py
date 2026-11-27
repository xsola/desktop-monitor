import hashlib
import io
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from PIL import Image

from desktop_monitor.config import EvidenceImageConfig
from desktop_monitor.protocol import Activity, Evidence


@dataclass(frozen=True)
class Input:
    tick: int
    kind: str
    detail: str = ""
    target: int | None = None
    point: tuple[int, int] | None = None
    count: int = 1
    window: int | None = None
    app: str = ""
    context: str | None = None


class EvidenceCache:
    def __init__(self, image_config: EvidenceImageConfig | None = None):
        self.image_config = image_config or EvidenceImageConfig()
        self.directory: TemporaryDirectory | None = None
        self.blobs: dict[str, tuple[int, int]] = {}
        self.refs: dict[str, str] = {}
        self.frames: OrderedDict[str, str] = OrderedDict()
        self.size = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        if self.directory:
            self.directory.cleanup()
            self.directory = None
        self.blobs.clear()
        self.refs.clear()
        self.frames.clear()
        self.size = 0

    def get(self, item):
        digest = self.refs.get(item)
        if digest and self.directory:
            try:
                return (Path(self.directory.name) / (digest + ".jpg")).read_bytes()
            except OSError:
                return None
        return None

    def release(self, ids):
        for item in ids:
            digest = self.refs.pop(item, None)
            if not digest:
                continue
            size, count = self.blobs[digest]
            if count == 1:
                (Path(self.directory.name) / (digest + ".jpg")).unlink(missing_ok=True)
                self.size -= size
                del self.blobs[digest]
            else:
                self.blobs[digest] = (size, count - 1)

    def put(self, frame, phase, start_tick):
        if not frame:
            return None
        header, raw = frame
        if header["ended_ms"] < start_tick:
            return None
        digest = self.frames.get(header["frame_id"])
        if digest not in self.blobs:
            encoded = self._encode(raw)
            if encoded is None:
                return None
            digest = hashlib.sha256(encoded).hexdigest()
        item = uuid4().hex
        previous = self.blobs.get(digest)
        if previous is None:
            if self.size + len(encoded) > self.image_config.cache_max_mib * 1024**2:
                return None
            try:
                if self.directory is None:
                    self.directory = TemporaryDirectory(prefix="desktop-monitor-evidence-")
                file = Path(self.directory.name) / (digest + ".jpg")
                try:
                    file.write_bytes(encoded)
                except OSError:
                    file.unlink(missing_ok=True)
                    raise
            except OSError:
                return None
            self.blobs[digest] = (len(encoded), 1)
            self.size += len(encoded)
        else:
            self.blobs[digest] = (previous[0], previous[1] + 1)
        self.refs[item] = digest
        self.frames[header["frame_id"]] = digest
        if len(self.frames) > 256:
            self.frames.popitem(last=False)
        return Evidence(evidence_id=item, phase=phase, captured_ms=header["ended_ms"] - start_tick)

    def _encode(self, raw):
        config = self.image_config
        encoded = io.BytesIO()
        with Image.open(io.BytesIO(raw)) as image:
            image.thumbnail((config.max_width, config.max_height), Image.Resampling.LANCZOS)
            with image.convert("RGB") as rgb:
                rgb.save(encoded, "JPEG", quality=config.jpeg_quality, optimize=True)
        return encoded.getvalue() if encoded.tell() <= config.max_bytes else None


class Preprocess:
    def __init__(self, app, start, capture, cache):
        self.app = app[:200]
        self.context = None
        self.start = start
        self.capture = capture
        self.cache = cache
        self.number = 0
        self.current = None
        self.target = None
        self.click = None
        self.click_start = None
        self.click_image = None
        self.recent_images = deque()

    def image_allowed(self, tick, priority=False):
        while self.recent_images and tick - self.recent_images[0] >= 1000:
            self.recent_images.popleft()
        if not priority and len(self.recent_images) >= 4:
            return False
        self.recent_images.append(tick)
        return True

    def can_merge(self, kind, detail, target, tick):
        if not self.current or self.current.kind != kind or self.current.detail != detail:
            return False
        gap = tick - self.start - self.current.end_ms
        if kind == "text_input":
            return 0 <= gap <= 1000
        if kind == "scroll":
            return target is not None and target == self.target and 0 <= gap <= 1000
        return kind == "click" and target is not None and target == self.target and 0 <= gap <= 500

    async def flush(self, cutoff=None):
        current, self.current = self.current, None
        if not current:
            return []
        end = self.start + current.end_ms
        key_evidence = current.kind == "shortcut" and current.detail == "Ctrl+S"
        need_after = (
            current.kind == "drag"
            or current.urgent
            or key_evidence
            or (current.kind == "click" and current.count > 1)
        )
        if need_after and self.image_allowed(end, current.urgent):
            raw = await self.capture.frame("after", end, cutoff)
            ref = self.cache.put(raw, "after", self.start)
            if ref:
                current.evidence.append(ref)
        return [current]

    async def feed(self, raw):
        if raw.tick < self.start:
            return []
        if raw.kind == "down":
            if self.click_image:
                self.cache.release([self.click_image.evidence_id])
                self.click_image = None
            output = []
            if not self.can_merge("click", raw.detail, raw.target, raw.tick):
                # Query the next action's before image before closing the previous action.
                if self.image_allowed(raw.tick):
                    image = await self.capture.frame("before", raw.tick)
                    self.click_image = self.cache.put(image, "before", self.start)
                output = await self.flush(raw.tick)
            self.click = raw
            return output
        if raw.kind == "up":
            down, self.click = self.click, None
            ref, self.click_image = self.click_image, None
            if down is None or down.detail != raw.detail:
                if ref:
                    self.cache.release([ref.evidence_id])
                return []
            moved = (
                down.point
                and raw.point
                and max(abs(a - b) for a, b in zip(down.point, raw.point, strict=True)) >= 6
            )
            return await self.add(
                "drag" if moved else "click", down.detail, down.target, down.tick, raw.tick, ref=ref
            )
        return await self.add(raw.kind, raw.detail, raw.target, raw.tick, raw.tick, count=raw.count)

    async def add(self, kind, detail, target, begin, end, *, ref=None, count=1):
        self.number += 1
        if self.can_merge(kind, detail, target, begin):
            self.current.end_ms = max(self.current.end_ms, end - self.start)
            self.current.count += count
            self.current.source_step_range[1] = self.number
            if ref:
                self.cache.release([ref.evidence_id])
            return []
        output = await self.flush(begin)
        self.target = target
        if kind == "shortcut" and detail == "Ctrl+S" and self.image_allowed(begin, True):
            image = await self.capture.frame("before", begin)
            ref = self.cache.put(image, "before", self.start)
        self.current = Activity(
            activity_id=f"a{self.number}",
            kind=kind,
            app=self.app,
            context=self.context,
            detail=detail[:200],
            start_ms=begin - self.start,
            end_ms=end - self.start,
            count=count,
            source_step_range=[self.number, self.number],
            evidence=[ref] if ref else [],
        )
        return output

    def boundary(self):
        self.click = None
        if self.click_image:
            self.cache.release([self.click_image.evidence_id])
            self.click_image = None
