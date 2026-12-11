"""
Request models for POST /api/v2/recordings/events.

Deliberately NOT shaped like a LiveKit egress webhook -- this is the clean,
self-describing contract record-service posts. Field names match
record-service's HttpEventReporter._to_payload() exactly
(record-service/src/record_service/infra/reporting/http_event_reporter.py).
"""


from typing import Annotated, Literal

from pydantic import BaseModel, Field


class QualityAnnotationModel(BaseModel):  # type: ignore[explicit-any]
    start_offset_ms: int
    end_offset_ms: int | None = None
    reason: str


class RecordingEventRequest(BaseModel):  # type: ignore[explicit-any]
    """Posted by record-service. event: "recording.started" | "recording.completed" | "recording.failed"."""

    event: Literal[
        "recording.started",
        "recording.completed",
        "recording.failed"
    ]
    recording_id: str          # room_id:track_id -- used as tracks.id (PLAN.md D10 defers the PK rename)
    room_id: str                # normally orchestrator's own stable room UUID, captured by the agent at
                                 # registration and threaded through record-service unchanged (PLAN.md D27,
                                 # supersedes D18) -- see RecordingEventService._resolve_room_ref_id for the
                                 # degrade path (falls back to Mezon-SFU room-name resolve) if it isn't a UUID
    track_id: str
    participant_identity: str
    source: str
    sample_rate: int
    channels: int
    bucket: str
    object_key: str
    status: str
    started_at: float
    ended_at: float | None = None
    duration_seconds: float | None = None
    raw_bytes_received: int = 0
    dropped_frame_count: int = 0
    quality_annotations: list[QualityAnnotationModel] = []


class RoomAudioMixEventRequest(BaseModel):  # type: ignore[explicit-any]
    """Worker-reported room mix status; the repository sets updated_at."""

    event: Literal["room_audio_mix.updated"]
    room_id: str
    job_id: str                 # RoomAudioMixTask.task_id -- events for any other job are ignored
    status: Literal["processing", "completed", "partial", "failed"]
    filename: str | None = None
    start_ns: str | None = None
    duration_sec: float | None = None
    unreadable_tracks: list[str] | None = None  # with "failed": tracks the worker could not download/read
    skipped_tracks: list[str] | None = None     # with "partial" after a skip_unreadable retry: tracks left out


RecordingEventPayload = Annotated[
    RecordingEventRequest
    | RoomAudioMixEventRequest,
    Field(discriminator="event"),
]


class RecordingEventResponse(BaseModel):  # type: ignore[explicit-any]
    received: bool
    action: str | None = None
    error: str | None = None
