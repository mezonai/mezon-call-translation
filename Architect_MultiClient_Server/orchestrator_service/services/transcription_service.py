from datetime import datetime
from typing import Any

from orchestrator_service.api.sse_metadata_api import metadata_channel
from orchestrator_service.config.application_config import get_config
from orchestrator_service.models.transcription_task import TranscriptionTask
from orchestrator_service.services.postgresql.pg_track_repository import PgTrackRepository
from orchestrator_service.services.postgresql.pg_transcript_repository import PgTranscriptRepository
from orchestrator_service.services.redis.redis_producer_service import (
    RedisProducerService,
    create_producer_service,
)
from orchestrator_service.services.room_audio_mix_service import get_room_audio_mix_service
from orchestrator_service.services.summary_service import get_summary_service
from orchestrator_service.utils.logger import get_logger
from orchestrator_service.utils.playable_audio import playable_from_audio_info

logger = get_logger(__name__)


class TranscriptionService:
    """Service sent audio to transcription queue via Redis Stream"""

    def __init__(self):
        self.redis_config = get_config().redis
        self.pg_repo = PgTranscriptRepository()
        self.track_repo = PgTrackRepository()
        self._redis_producer: RedisProducerService[TranscriptionTask] | None = None
        self.stream_key = "transcription:stream"

    async def _get_producer(self) -> RedisProducerService[TranscriptionTask]:
        """Get or create Redis producer (lazy initialization)."""
        if not self._redis_producer:
            self._redis_producer = create_producer_service(
                task_class=TranscriptionTask,
                stream_key=self.stream_key,
            )
        return self._redis_producer

    async def handle_recording_completed(
        self,
        *,
        recording_id: str,
        track_id: str,
        room_ref_id: str,
        participant_identity: str,
        filename: str,
        location: str,
        duration: str,
        started_at: str,
        ended_at: str,
        source: str = "",
    ) -> bool:
        """
        Ogg capture done (record-service's recording.completed, audio-ingestion
        PLAN.md D18) -- save track metadata (upserts: the row normally
        already exists from `recording.started`, PLAN.md D26, but this must
        still work standalone in case that event never made it) and kick off
        Whisper STT via transcription:stream. RecordingEventService separately
        checks whether the room's original Ogg recordings are all ready.

        Replaces the old enqueue(egress_info: Dict) which took a
        Recording event payload dict (audio-ingestion PLAN.md D2: no
        egress-shaped contracts survive the migration).
        """
        try:
            try:
                track_result = await self.track_repo.save_track_metadata(
                    record_id=recording_id,
                    track_id=track_id,
                    room_ref_id=room_ref_id,
                    participant_identity=participant_identity,
                    audio_info={
                        "filename": filename,
                        "duration_sec": duration,
                        "started_at_ns": started_at,
                        "ended_at_ns": ended_at,
                        "location": location,
                        "source": source,
                    },
                    status="wait_process",
                )
                if not track_result:
                    logger.warning(
                        f"Failed to save track metadata for room_id={room_ref_id}, recording_id={recording_id}"
                    )

                logger.info(f"✅ Track metadata updated: recording_id={recording_id}")
            except Exception as e:
                logger.warning(f"Failed to update track metadata for room_id={room_ref_id}, recording_id={recording_id}: {e}")
                # Continue processing even if metadata update fails

            producer = await self._get_producer()

            task = TranscriptionTask(
                egress_id=recording_id,
                filename=filename,
                location=location,
                duration=duration,
                started_at=started_at,
                ended_at=ended_at,
                source=source,
            )

            task_id = await producer.enqueue(task)

            logger.info(f"✓ Queued to Redis: {recording_id} → {task_id}")
            return True

        except Exception as e:
            logger.error(f"✗ Redis enqueue failed: room_id={room_ref_id}, track={recording_id}: {e}")
            return False

    async def final_room(self, room_name: str, room_id: str) -> bool:
        """
        Mark room as finalized in transcription service

        Args:
            room_name: Name of the room
            room_id: Room ID

        Returns:
            True if successful
        """
        try:
            updated = await self.pg_repo.final_room_status(room_name=room_name, room_id=room_id)

            if not updated:
                return False

            # Recording completion and room finalization may arrive in either
            # order; the atomic guard makes this safe to call from both paths.
            if await self.pg_repo.check_and_notify_room_recordings_ready(room_id):
                await get_room_audio_mix_service().prepare_and_enqueue(room_id)
                await metadata_channel.push_room_record_done(
                    room_id=str(room_id), room_name=room_name
                )

            if await self.pg_repo.check_and_complete_room(room_id):
                service = get_summary_service()
                await service.generate_summary(room_id)

            return True
        except Exception as e:
            logger.exception("Failed to end room transcription for room %s: %s", room_id, e)
            return False

    async def start_room(self, room_id: str, room_name: str) -> bool:
        """Create the room row for an agent-supplied session id (audio-ingestion
        PLAN.md D27x). Idempotent (see create_room_session) -- a retried
        /register with the same room_id is a no-op, not an error."""
        try:
            return await self.pg_repo.create_room_session(room_id=room_id, room_name=room_name)
        except Exception as e:
            logger.exception(f"✗ Unexpected error starting room {room_id}: {e}")
            return False


    async def save_participant(
        self, room_id: str, participant_identity: str, timestamp: datetime | None = None, username: str | None = None
    ) -> bool:
        """
        Save participant info to PostgreSQL

        Args:
            participant_identity: Participant identity

        Returns:
            True if successful, False otherwise
        """
        try:
            result = await self.pg_repo.save_participant(
                room_id=room_id,
                participant_identity=participant_identity,
                timestamp=timestamp,
                username=username,
            )
            return result
        except Exception as e:
            logger.exception(f"Failed to save participant {participant_identity} for room {room_id}: {e}")
            return False

    async def save_participants_batch(  # type: ignore[explicit-any]
        self, room_id: str, participants: list[dict[str, Any]]
    ) -> bool:
        """
        Save batch of participants to PostgreSQL. Uses the race-safe
        save_batch_participants_atomic (audio-ingestion PLAN.md D27) --
        the older save_batch_participants has a TOCTOU race against
        concurrent save_participant() calls from the participant_joined
        webhook (see that method's docstring in pg_transcript_repository.py).
        """
        try:
            return await self.pg_repo.save_batch_participants_atomic(
                room_id=room_id, participants=participants
            )
        except Exception as e:
            logger.exception(f"Failed to save batch participants for room {room_id}: {e}")
            return False

    async def retry_room_transcription(self, room_id: str) -> dict[str, Any]:
        """
        Retry transcription for an entire room through Redis Stream (Real Production Flow).
        1. Find room & tracks in PostgreSQL.
        2. Clean previous transcript chunks & summaries to prevent duplicate data.
        3. Enqueue TranscriptionTask into Redis 'transcription:stream'.
        4. stt_service processes audio and streams batches back to Orchestrator.
        """
        # 1 & 2: Reset DB and get tracks
        reset_result = await self.pg_repo.reset_room_transcription(room_id)
        tracks_info = reset_result.get("tracks", [])
        room_name = reset_result.get("room_name")
        resolved_room_id = reset_result.get("room_id")

        valid_tracks = [t for t in tracks_info if t.get("filename")]
        if not valid_tracks:
            raise ValueError(f"Room '{room_id}' has no audio tracks with valid filenames to transcribe")

        # 3. Enqueue tasks into Redis Stream
        producer = await self._get_producer()
        enqueued_tracks = []
        for track in valid_tracks:
            audio_info = track.get("audio_info") or {}
            filename = track["filename"]
            location = audio_info.get("location", "")
            # A legacy .pcm capture has no header, and stt_service reads it as
            # 16 kHz. Some were captured at 24 kHz, which stretches every
            # timestamp by 1.5, so send the Ogg derivative when there is one.
            playable = playable_from_audio_info(audio_info)
            if playable:
                filename = playable.object_key
                if playable.bucket:
                    location = f"s3://{playable.bucket}/{playable.object_key}"
            elif filename.endswith(".pcm"):
                logger.warning(
                    f"Track {track['id']} has no Ogg derivative: transcribing the raw PCM as 16 kHz, "
                    "timestamps are wrong if it was captured at another rate"
                )
            task = TranscriptionTask(
                egress_id=track["id"],
                filename=filename,
                location=location,
                duration=str(audio_info.get("duration_sec", "")),
                started_at=str(audio_info.get("started_at_ns", "")),
                ended_at=str(audio_info.get("ended_at_ns", "")),
                source=audio_info.get("source", ""),
            )
            task_id = await producer.enqueue(task)
            enqueued_tracks.append({
                "track_id": track["id"],
                "filename": filename,
                "participant": track.get("participant_identity"),
                "task_id": task_id,
            })
            logger.info(f"📤 Enqueued track {track['id']} -> task_id={task_id}")

        return {
            "status": "queued",
            "message": f"Successfully queued {len(enqueued_tracks)} tracks for room {room_name}",
            "room_id": resolved_room_id,
            "room_name": room_name,
            "total_tracks": len(enqueued_tracks),
            "enqueued_tracks": enqueued_tracks,
        }


