from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Id = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
ShortText = Annotated[str, StringConstraints(max_length=200)]
MAX_PACKET_ACTIVITIES = 64


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Evidence(WireModel):
    evidence_id: Id
    phase: Literal["before", "after", "representative"]
    captured_ms: int = Field(ge=0)


class Activity(WireModel):
    activity_id: Id
    kind: Literal["click", "scroll", "shortcut", "text_input", "window_change", "idle", "drag"]
    app: ShortText
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    source_step_range: list[int] = Field(min_length=2, max_length=2)
    count: int = Field(ge=1)
    detail: ShortText = ""
    context: ShortText | None = None
    urgent: bool = False
    evidence: list[Evidence] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def validate_ranges(self):
        if (
            self.end_ms < self.start_ms
            or not 0 < self.source_step_range[0] <= self.source_step_range[1]
        ):
            raise ValueError("Invalid activity range.")
        for item in self.evidence:
            if item.phase == "before" and item.captured_ms >= self.start_ms:
                raise ValueError("A before image must precede the activity.")
            if item.phase == "after" and item.captured_ms <= self.end_ms:
                raise ValueError("An after image must follow the activity.")
        return self


class Start(WireModel):
    version: Literal[1]
    type: Literal["capture.start"]
    capture_id: Id


class RecordingClock(WireModel):
    recorded_at_ms: int = Field(ge=0, le=253402128000000)
    utc_offset_minutes: int = Field(ge=-14 * 60, le=14 * 60)


class Digest(WireModel):
    type: Literal["activity.digest"]
    seq: int = Field(ge=1)
    activities: list[Activity] = Field(min_length=1, max_length=MAX_PACKET_ACTIVITIES)
    clock: RecordingClock | None = None


class Finished(WireModel):
    type: Literal["capture.finished"]
    last_seq: int = Field(ge=0)
    dropped: int = Field(ge=0, default=0)


class Unavailable(WireModel):
    type: Literal["evidence.unavailable"]
    evidence_id: Id
