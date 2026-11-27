import asyncio
from io import BytesIO
from pathlib import Path

from PIL import Image

from desktop_monitor.client.preprocess import EvidenceCache
from desktop_monitor.config import load_evidence_image_config


def make_png(size):
    with Image.new("RGB", size, color=(33, 67, 109)) as image:
        buffer = BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()


def test_default_profile_keeps_900p_and_jpeg_quality_85():
    project = Path(__file__).resolve().parents[1]
    config = load_evidence_image_config(project / "config.toml", required=True)
    encoded = EvidenceCache(config)._encode(make_png((3840, 2160)))
    reference = BytesIO()
    with Image.new("RGB", (1600, 900), color=(33, 67, 109)) as image:
        image.save(reference, "JPEG", quality=85, optimize=True)
    with Image.open(BytesIO(encoded)) as result, Image.open(reference) as expected:
        assert result.size == (1600, 900)
        assert result.quantization == expected.quantization


def test_profile_can_change_dimensions_and_byte_cap(tmp_path):
    config_path = tmp_path / "capture.toml"
    config_path.write_text(
        "[evidence_image]\nmax_width = 1000\nmax_height = 750\njpeg_quality = 92\nmax_kib = 1\n",
        encoding="utf-8",
    )
    config = load_evidence_image_config(config_path, required=True)
    cache = EvidenceCache(config)
    assert cache._encode(make_png((1920, 1200))) is None
    encoded = cache._encode(make_png((96, 64)))
    with Image.open(BytesIO(encoded)) as image:
        assert image.size == (96, 64)
    assert config.jpeg_quality == 92


def test_evidence_spools_one_file_per_digest_and_cleans_after_session():
    async def exercise():
        raw = make_png((96, 64))
        async with EvidenceCache() as cache:
            first = cache.put(({"frame_id": "f1", "ended_ms": 110}, raw), "before", 100)
            second = cache.put(({"frame_id": "f2", "ended_ms": 120}, raw), "before", 100)
            folder = Path(cache.directory.name)
            images = list(folder.glob("*.jpg"))
            assert len(images) == 1
            assert first.evidence_id != second.evidence_id
            cache.release([first.evidence_id])
            assert cache.get(second.evidence_id) == images[0].read_bytes()
        assert not folder.exists()

    asyncio.run(exercise())
