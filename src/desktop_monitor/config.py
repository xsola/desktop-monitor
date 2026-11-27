import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class EvidenceImageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    max_width: int = Field(default=1600, ge=1, le=8192)
    max_height: int = Field(default=900, ge=1, le=8192)
    jpeg_quality: int = Field(default=85, ge=1, le=100)
    max_kib: int = Field(default=1024, ge=1, le=64 * 1024)
    cache_max_mib: int = Field(default=512, ge=1)

    @property
    def max_bytes(self) -> int:
        return self.max_kib * 1024


def load_evidence_image_config(path: Path, *, required: bool = False) -> EvidenceImageConfig:
    try:
        with path.open("rb") as file:
            config = tomllib.load(file)
    except FileNotFoundError:
        if required:
            raise
        return EvidenceImageConfig()
    return EvidenceImageConfig.model_validate(config.get("evidence_image", {}))
