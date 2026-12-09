"""Prepare a room's full-audio mix job and enqueue it on room_audio_mix:stream.

Called once per room, right after check_and_notify_room_recordings_ready()
fires (room finalized AND every track has its audio metadata or has failed).

Which tracks go into the mix is decided here and only here, using
playable_derivative -- the same rule get_audio_info uses to list the
single-participant files -- so the mixed file is always exactly the sum of
the single files a client can see:
  - selected = tracks with a playable Ogg file;
  - total    = every track of the room;
  - worker reports "completed" if selected == total, "partial" otherwise.
The worker never drops a track on its own: anything it fails to read is an
anomaly that fails/retries the whole job.
"""

from dataclasses import dataclass

from orchestrator_service.models.room_audio_mix_task import (
    RoomAudioMixTask,
    RoomAudioMixTrackInput,
)
from orchestrator_service.services.postgresql.models import Track
from orchestrator_service.services.postgresql.pg_transcript_repository import (
    PgTranscriptRepository,
)
from orchestrator_service.services.redis.redis_producer_service import (
    RedisProducerService,
    create_producer_service,
)
from orchestrator_service.utils.logger import get_logger
from orchestrator_service.utils.playable_audio import playable_derivative

logger = get_logger(__name__)

STREAM_KEY = "room_audio_mix:stream"


class MixInputError(Exception):
    """The room's tracks break an invariant the mix relies on -- nothing to retry."""


class MixRetryConflictError(Exception):
    """A manual retry is not allowed in the room's current state."""


@dataclass(frozen=True)
class MixInput:
    start_ns: str
    tracks: list[RoomAudioMixTrackInput]
    total_tracks: int


def _parse_started_at_ns(track: Track) -> int | None:
    """tracks.audio_info.started_at_ns (stored as a decimal string) as a positive int, else None."""
    raw = (track.audio_info or {}).get("started_at_ns")
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


class RoomAudioMixService:
    def __init__(self, pg_repo: PgTranscriptRepository | None = None):
        self._redis_producer: RedisProducerService[RoomAudioMixTask] | None = None
        self._pg_repo = pg_repo or PgTranscriptRepository()

    async def _get_producer(self) -> RedisProducerService[RoomAudioMixTask]:
        if not self._redis_producer:
            self._redis_producer = create_producer_service(
                task_class=RoomAudioMixTask,
                stream_key=STREAM_KEY,
            )
        return self._redis_producer

    async def prepare_mix_input(self, room_id: str) -> MixInput | None:
        """Select the room's playable tracks and place them on one timeline.

        Returns None when the room has no playable track at all (nothing to
        mix). Raises MixInputError when a selected track lacks a valid
        started_at_ns: that value is always written at recording.completed,
        so its absence is a broken invariant -- the track is NOT silently
        dropped, since that would make the mix differ from get_audio_info.

        Timeline origin t0 = earliest start among the *selected* tracks, so
        the file doesn't open with the silence of a track that has no
        playable audio. start_ns is stored with the result so clients can
        still place single tracks / transcripts on the mixed file's timeline.
        """
        tracks = await self._pg_repo.get_tracks_by_room(room_id)
        if not tracks:
            logger.warning(f"[RoomAudioMix] Room {room_id} has no tracks in DB")
            return None

        selected: list[tuple[Track, str, str, int]] = []
        for track in tracks:
            playable = playable_derivative(track)
            if playable is None:
                logger.info(
                    f"[RoomAudioMix] Room {room_id}: track {track.id} has no playable audio "
                    f"(status={track.status!r}), not mixed"
                )
                continue
            if playable.bucket is None:
                raise MixInputError(
                    f"track {track.id} has playable audio {playable.object_key!r} but no resolvable bucket "
                    f"(audio_info.location={(track.audio_info or {}).get('location')!r})"
                )
            started_at_ns = _parse_started_at_ns(track)
            if started_at_ns is None:
                raise MixInputError(
                    f"track {track.id} has playable audio but no valid started_at_ns "
                    f"(audio_info.started_at_ns={(track.audio_info or {}).get('started_at_ns')!r})"
                )
            selected.append((track, playable.bucket, playable.object_key, started_at_ns))

        if not selected:
            logger.warning(f"[RoomAudioMix] Room {room_id} has no playable track among {len(tracks)}")
            return None

        t0 = min(started_at_ns for *_, started_at_ns in selected)
        mix_tracks: list[RoomAudioMixTrackInput] = [
            {
                "track_id": str(track.id),
                "bucket": bucket,
                "object_key": object_key,
                "offset_ns": started_at_ns - t0,
            }
            for track, bucket, object_key, started_at_ns in selected
        ]
        logger.info(
            f"[RoomAudioMix] Prepared input for room {room_id}: t0={t0}, "
            f"mixing {len(mix_tracks)}/{len(tracks)} tracks"
        )
        return MixInput(start_ns=str(t0), tracks=mix_tracks, total_tracks=len(tracks))

    async def retry(self, room_id: str, *, skip_unreadable: bool = False) -> str | None:
        """Manual re-run of a room's mix (internal retry API). Returns the new job_id.

        Raises LookupError if the room doesn't exist, MixRetryConflictError if
        its recordings aren't all done yet or a job is still pending/processing
        (that job will still run -- e.g. the worker was down). Returns None when
        no job could be created; the room's status is then "failed" (see logs).

        The new job_id replaces the old one, so any late event of the previous
        job is ignored by apply_room_audio_mix_event.
        """
        room = await self._pg_repo.get_room_by_id(room_id)
        if room is None:
            raise LookupError(f"Room {room_id} not found")
        if room.record_notified_at is None:
            raise MixRetryConflictError("Room recordings are not all done yet; the mix will start by itself")
        current_status = (room.full_audio_info or {}).get("status")
        if current_status in ("pending", "processing"):
            raise MixRetryConflictError(f"A mix job is still {current_status} for this room")

        logger.info(f"[RoomAudioMix] Manual retry for room {room_id} (skip_unreadable={skip_unreadable})")
        try:
            return await self._prepare_and_enqueue(room_id, skip_unreadable=skip_unreadable)
        except Exception as e:
            logger.error(f"[RoomAudioMix] Unexpected error retrying room {room_id}: {e}", exc_info=True)
            await self._mark_failed(room_id, start_ns=None)
            return None

    async def prepare_and_enqueue(self, room_id: str) -> bool:
        """Create the room's mix job and enqueue it. Never raises.

        Its call sites sit right before push_room_record_done, inside
        request handlers (including the agent's unregister_room, which has
        a 3s client timeout) -- a mix problem must never break or delay
        those, so every failure is logged and recorded as status "failed"
        instead of propagating.
        """
        try:
            return await self._prepare_and_enqueue(room_id) is not None
        except Exception as e:
            logger.error(f"[RoomAudioMix] Unexpected error for room {room_id}: {e}", exc_info=True)
            await self._mark_failed(room_id, start_ns=None)
            return False

    async def _prepare_and_enqueue(self, room_id: str, *, skip_unreadable: bool = False) -> str | None:
        """Returns the queued job_id, or None (status recorded as "failed" where possible)."""
        try:
            mix_input = await self.prepare_mix_input(room_id)
        except MixInputError as e:
            logger.error(f"[RoomAudioMix] Room {room_id}: cannot build mix input: {e}")
            await self._mark_failed(room_id, start_ns=None)
            return None

        if mix_input is None:
            await self._mark_failed(room_id, start_ns=None)
            return None

        task = RoomAudioMixTask(
            room_id=room_id,
            start_ns=mix_input.start_ns,
            tracks=mix_input.tracks,
            total_tracks=mix_input.total_tracks,
            skip_unreadable=skip_unreadable,
        )
        # Record the job (and its id) BEFORE enqueueing: once the task is on
        # the stream the worker may report back at any moment, and
        # apply_room_audio_mix_event only accepts events whose job_id is the
        # one stored here.
        if not await self._pg_repo.init_room_full_audio_info(
            room_id, job_id=task.task_id, status="pending", start_ns=mix_input.start_ns
        ):
            logger.error(f"[RoomAudioMix] Room {room_id}: failed to record pending job {task.task_id}, not enqueueing")
            return None

        try:
            producer = await self._get_producer()
            await producer.enqueue(task)
        except Exception as e:
            logger.error(f"[RoomAudioMix] Room {room_id}: {STREAM_KEY} enqueue failed: {e}")
            await self._mark_failed(room_id, start_ns=mix_input.start_ns)
            return None

        logger.info(
            f"[RoomAudioMix] Queued room {room_id}: job_id={task.task_id}, "
            f"tracks={len(mix_input.tracks)}/{mix_input.total_tracks}, skip_unreadable={skip_unreadable}"
        )
        return task.task_id

    async def _mark_failed(self, room_id: str, *, start_ns: str | None) -> None:
        if not await self._pg_repo.init_room_full_audio_info(
            room_id, job_id=None, status="failed", start_ns=start_ns
        ):
            logger.error(f"[RoomAudioMix] Room {room_id}: failed to record status 'failed'")


_room_audio_mix_service: RoomAudioMixService | None = None


def get_room_audio_mix_service() -> RoomAudioMixService:
    """Singleton getter for RoomAudioMixService."""
    global _room_audio_mix_service
    if _room_audio_mix_service is None:
        _room_audio_mix_service = RoomAudioMixService()
    return _room_audio_mix_service
