"""
Room Audio Mix Task Model for Producer

Task model for enqueueing "mix every playable track of a room into one
full-room audio file" jobs to Redis Stream `room_audio_mix:stream`, consumed
by audio-processing-service.

The track list is decided entirely here, by orchestrator: it is exactly the
set of tracks that have a playable Ogg file (see
utils/playable_audio.playable_derivative -- the same rule get_audio_info uses
to list single-participant audio), so the full-room file always equals the
sum of the single files a client can see. The worker never drops a track on
its own.
"""

import json
from dataclasses import dataclass, field
from typing import TypedDict

from orchestrator_service.models.stream_base import BaseProducerTask


class RoomAudioMixTrackInput(TypedDict):
    track_id: str
    bucket: str       # bucket of the track's playable Ogg file
    object_key: str   # playable Ogg/Opus object key (see utils/playable_audio)
    offset_ns: int    # track start - room timeline origin (start_ns), >= 0


@dataclass
class RoomAudioMixTask(BaseProducerTask):
    """
    Task for full-room audio mix jobs sent to Redis Stream.

    task_id (from BaseProducerTask) doubles as the job id: it is stored in
    rooms.full_audio_info.job_id when the job is created, and every
    room_audio_mix.updated event must carry it back -- events for any other
    job id are ignored.
    """

    room_id: str = ""        # rooms.id (UUID)
    start_ns: str = ""       # room timeline origin, epoch nanoseconds
    tracks: list[RoomAudioMixTrackInput] = field(default_factory=list)
    total_tracks: int = 0    # every track of the room, mixed or not -- for completed vs partial
    # Set only by the manual retry API (RoomAudioMixService.retry): on its last
    # attempt the worker mixes the readable tracks and reports the rest as
    # skipped_tracks instead of failing the whole room.
    skip_unreadable: bool = False

    def to_dict(self) -> dict[str, str]:
        """Convert to dict for Redis XADD. All values are strings as required by Redis."""
        data = super().to_dict()
        data.update({
            "room_id": self.room_id,
            "start_ns": self.start_ns,
            "tracks": json.dumps(self.tracks),
            "total_tracks": str(self.total_tracks),
            "skip_unreadable": "1" if self.skip_unreadable else "0",
        })
        return data
