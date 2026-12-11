"""
Summary DM Task Service.

Publishes completed room summary DM tasks to a dedicated Redis Stream so
agents-bot can consume them without an SSE connection or extra HTTP reads.
"""

import json
import os
from datetime import UTC, datetime
from typing import Any

from orchestrator_service.models.dm_summary_task import DMSummaryTask
from orchestrator_service.services.postgresql.pg_summary_repository import (
    PgSummaryRepository,
    get_pg_summary_repository,
)
from orchestrator_service.services.redis.redis_producer_service import (
    RedisProducerService,
    create_producer_service,
)
from orchestrator_service.utils.logger import get_logger
from orchestrator_service.utils.participant_identity import is_egress_identity
from orchestrator_service.utils.time_convert import convert_to_iso_8601

logger = get_logger(__name__)

DEFAULT_SUMMARY_DM_STREAM_KEY = "summary_dm:stream"


class SummaryDMTaskService:
    """Publishes post-meeting summary DM tasks to Redis Stream."""

    def __init__(
        self,
        pg_summary_repo: PgSummaryRepository | None = None,
        stream_key: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.pg_summary_repo = pg_summary_repo or get_pg_summary_repository()
        self.stream_key: str = stream_key or os.getenv("SUMMARY_DM_STREAM_KEY") or DEFAULT_SUMMARY_DM_STREAM_KEY
        self.enabled: bool = (
            enabled
            if enabled is not None
            else os.getenv("SUMMARY_DM_ENQUEUE_ENABLED", "false") == "true"
        )
        self._redis_producer: RedisProducerService[DMSummaryTask] | None = None

    async def _get_producer(self) -> RedisProducerService[DMSummaryTask]:
        """Get or create Redis producer (lazy initialization)."""
        if not self._redis_producer:
            self._redis_producer = create_producer_service(
                task_class=DMSummaryTask,
                stream_key=self.stream_key,
            )
        return self._redis_producer

    async def enqueue_room_summary_dm(self, room_id: str) -> bool:
        """
        Build a DMSummaryTask from the persisted room summary + participants
        and enqueue it to Redis Stream.

        If Redis is unavailable, log the error and return False (same pattern
        as TranscriptionService.handle_recording_completed).
        """
        if not self.enabled:
            return False
        try:
            summary, room = await self.pg_summary_repo.get_summary_by_room_id(room_id)
            if not summary or not room:
                logger.warning(f"Cannot enqueue summary DM task: summary or room not found for room_id={room_id}")
                return False

            room_id_str = str(room.id)
            room_name = summary.room_name or room.room_name or "Unknown"

            room_participants_raw = room.participants
            room_participants: list[dict[str, Any]] = (  # type: ignore[explicit-any]
                room_participants_raw if isinstance(room_participants_raw, list) else []
            )

            speech_durations: list[dict[str, Any]] = []  # type: ignore[explicit-any]
            participants_payload: list[dict[str, Any]] = []  # type: ignore[explicit-any]
            for participant in room_participants:
                identity = participant.get("participant_identity")
                if not identity:
                    continue

                if not is_egress_identity(identity):
                    speech_durations.append(
                        {
                            "participant_identity": identity,
                            "duration": participant.get("duration", 0.0),
                        }
                    )

                joined_at = 0
                raw_timestamp = participant.get("timestamp")
                if raw_timestamp:
                    try:
                        joined_dt = datetime.fromisoformat(str(raw_timestamp))
                        if joined_dt.tzinfo is None:
                            joined_dt = joined_dt.replace(tzinfo=UTC)
                        joined_at = int(joined_dt.timestamp())
                    except (ValueError, OverflowError, OSError):
                        joined_at = 0

                participants_payload.append(
                    {
                        "identity": identity,
                        "name": participant.get("username") or identity,
                        "state": "ACTIVE",
                        "joined_at": joined_at,
                    }
                )

            summary_payload: dict[str, Any] = {  # type: ignore[explicit-any]
                "room_id": room_id_str,
                "room_name": room_name,
                "summary_data": summary.summary_data if isinstance(summary.summary_data, dict) else {},
                "created_at": convert_to_iso_8601(room.created_at) if room.created_at is not None else "",
                "finalized_at": convert_to_iso_8601(room.finalized_at) if room.finalized_at is not None else "",
                "speech_durations": speech_durations,
            }

            task = DMSummaryTask(
                room_id=room_id_str,
                room_name=room_name,
                summary_json=json.dumps(summary_payload, ensure_ascii=False),
                participants_json=json.dumps(participants_payload, ensure_ascii=False),
            )

            producer = await self._get_producer()
            task_id = await producer.enqueue(task)
            logger.info(f"✓ Queued summary DM task to Redis ({self.stream_key}): room_id={room_id_str} -> {task_id}")
            return True
        except Exception as e:
            logger.error(f"✗ Redis enqueue failed for summary DM room_id={room_id}: {e}")
            return False


_summary_dm_task_service: SummaryDMTaskService | None = None


def get_summary_dm_task_service() -> SummaryDMTaskService:
    """Get or create singleton SummaryDMTaskService."""
    global _summary_dm_task_service
    if _summary_dm_task_service is None:
        _summary_dm_task_service = SummaryDMTaskService()
    return _summary_dm_task_service
