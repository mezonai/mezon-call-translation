"""Consumer model for full-room audio mix jobs (room_audio_mix:stream).

Mirrors orchestrator_service/models/room_audio_mix_task.py (the producer).
"""

import json
from dataclasses import dataclass, field
from typing import Any

from audio_processing_service.models.stream_base import (
    BaseStreamTask,
    TaskPriority,
    parse_priority,
)


@dataclass
class RoomAudioMixStreamTask(BaseStreamTask):
    """Consumer payload for full-room audio mix jobs.

    task_id doubles as the job id reported back in every
    room_audio_mix.updated event. Each entry of `tracks` is
    {"track_id": str, "bucket": str, "object_key": str, "offset_ns": int}:
    a playable Ogg file chosen by orchestrator, never skipped here.
    """

    room_id: str = ""
    start_ns: str = ""
    tracks: list[dict[str, Any]] = field(default_factory=list)
    total_tracks: int = 0
    created_at: float = 0.0
    # Set only by orchestrator's manual retry API: on the last attempt, mix
    # the tracks that can be read and report the others as skipped_tracks.
    skip_unreadable: bool = False

    @classmethod
    def from_stream_message(cls, message_id: str, data: dict[bytes, bytes]) -> "RoomAudioMixStreamTask":
        """Decode a Redis message into a room audio mix task."""
        decoded = {k.decode():v.decode() for k,v in data.items()}

        return cls(
            task_id=decoded["task_id"],
            message_id=message_id,
            retry_count=int(decoded.get("retry_count", "0")),
            priority=parse_priority(decoded.get("priority", TaskPriority.NORMAL)),
            room_id=decoded["room_id"],
            start_ns=decoded["start_ns"],
            tracks=json.loads(decoded["tracks"]),
            total_tracks=int(decoded["total_tracks"]),
            created_at=float(decoded["created_at"]),
            skip_unreadable=decoded.get("skip_unreadable", "0") == "1",
        )

    def to_dict(self) -> dict[str, str]:
        """Convert to dict for Redis XADD. All values are strings as required by Redis."""
        data = super().to_dict()
        data.update({
            "room_id": self.room_id,
            "start_ns": self.start_ns,
            "tracks": json.dumps(self.tracks),
            "total_tracks": str(self.total_tracks),
            "created_at": str(self.created_at),
            "skip_unreadable": "1" if self.skip_unreadable else "0",
        })
        return data
