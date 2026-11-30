"""Consume room audio mix jobs from room_audio_mix:stream, one at a time.

Failure handling: NonRetriableMixError (malformed task) goes straight to the
dead-letter stream; any other failure is retried up to REDIS_MAX_RETRIES.
Orphaned jobs (a worker died mid-job) are re-claimed only after
ROOM_MIX_CLAIM_MIN_IDLE_TIME_MS, see RoomMixConfig.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from audio_processing_service.models.room_audio_mix_task import RoomAudioMixStreamTask
from audio_processing_service.services.room_audio_mix_processor import NonRetriableMixError

if TYPE_CHECKING:
    from audio_processing_service.infra.redis.redis_stream_service import RedisStreamService

logger = logging.getLogger(__name__)

STREAM_KEY = "room_audio_mix:stream"
GROUP_NAME = "room-audio-mix-workers"
CONSUMER_TASK_NAME = "redis-room-audio-mix-consumer"
ORPHAN_RECOVERY_TASK_NAME = "redis-room-audio-mix-orphan-recovery"

MixProcessor = Callable[[RoomAudioMixStreamTask], Awaitable[None]]


def get_redis_stream_service() -> RedisStreamService[RoomAudioMixStreamTask]:
    """Reuse the stream adapter with the room mix model, stream, and group."""
    from audio_processing_service.infra.redis.redis_stream_service import create_stream_service

    return create_stream_service(
        task_class=RoomAudioMixStreamTask,
        stream_key=STREAM_KEY,
        group_name=GROUP_NAME,
    )


class RedisRoomAudioMixQueueService:
    """Process one mix job at a time; the processor must raise on failure."""

    def __init__(
        self,
        *,
        claim_min_idle_time_ms: int,
        redis_service: RedisStreamService[RoomAudioMixStreamTask] | None = None,
    ) -> None:
        """claim_min_idle_time_ms: see RoomMixConfig -- must exceed the
        longest a job can run, or another instance re-claims a running job."""
        self._claim_min_idle_time_ms = claim_min_idle_time_ms
        self._redis_service = redis_service
        self._connected = False
        self._running = False
        self._processor: MixProcessor | None = None
        self._consumer_task: asyncio.Task[None] | None = None
        self._orphan_recovery_task: asyncio.Task[None] | None = None
        self._current_task: RoomAudioMixStreamTask | None = None
        self._processing_lock = asyncio.Lock()

    def set_processor(self, processor: MixProcessor) -> None:
        """Register the async processor before starting the consumer."""
        self._processor = processor

    def _require_redis_service(self) -> RedisStreamService[RoomAudioMixStreamTask]:
        if self._redis_service is None:
            raise RuntimeError("Room audio mix queue is not connected")
        return self._redis_service

    async def connect(self) -> None:
        if self._connected:
            return
        service = self._redis_service or get_redis_stream_service()
        await service.connect()
        self._redis_service = service
        self._connected = True

    async def start(self) -> None:
        if self._running:
            return
        if self._processor is None:
            raise RuntimeError("No room audio mix processor configured")

        await self.connect()
        service = self._require_redis_service()
        await service.start_background_tasks()
        self._running = True
        self._consumer_task = asyncio.create_task(self._consumer_loop(), name=CONSUMER_TASK_NAME)
        self._orphan_recovery_task = asyncio.create_task(
            self._orphan_recovery_loop(), name=ORPHAN_RECOVERY_TASK_NAME
        )
        logger.info("Room audio mix consumer started: stream=%s group=%s", STREAM_KEY, GROUP_NAME)

    async def stop(self) -> None:
        self._running = False
        tasks = [task for task in (self._consumer_task, self._orphan_recovery_task) if task is not None]
        for task in tasks:
            task.cancel()
        try:
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        finally:
            self._consumer_task = None
            self._orphan_recovery_task = None
            if self._connected:
                service = self._require_redis_service()
                try:
                    await service.stop_background_tasks()
                finally:
                    await service.disconnect(release_pending=True)
                    self._connected = False
        logger.info("Room audio mix consumer stopped")

    async def _consumer_loop(self) -> None:
        service = self._require_redis_service()
        while self._running:
            try:
                tasks = await service.read_tasks(count=1, block_ms=service._config.block_timeout_ms)
                for task in tasks:
                    if not self._running:
                        break
                    await self._process_task(task)
            except asyncio.CancelledError:
                raise
            except ConnectionError:
                logger.exception("Room audio mix Redis connection error")
                await asyncio.sleep(5)
            except Exception:
                logger.exception("Room audio mix consumer error")
                await asyncio.sleep(1)

    async def _process_task(self, task: RoomAudioMixStreamTask) -> bool:
        # New and recovered jobs share the same processing slot.
        async with self._processing_lock:
            service = self._require_redis_service()
            if self._processor is None:
                raise RuntimeError("No room audio mix processor configured")

            self._current_task = task
            try:
                await service.update_heartbeat(current_task_id=task.task_id)
                logger.info(
                    "Processing room audio mix: task_id=%s room_id=%s tracks=%s/%s",
                    task.task_id, task.room_id, len(task.tracks), task.total_tracks,
                )
                try:
                    await self._processor(task)
                except Exception as exc:
                    logger.exception("Room audio mix failed: task_id=%s room_id=%s", task.task_id, task.room_id)
                    # A malformed task can never succeed: straight to the DLQ
                    # (the processor already reported "failed" for it).
                    # Anything else is retried; the processor reports
                    # "failed" itself on the last attempt.
                    should_retry = await service.reject(
                        task, error=str(exc), retry=not isinstance(exc, NonRetriableMixError),
                    )
                    await service.increment_worker_stats(failed=1)
                    logger.info(
                        "Room audio mix failure handled: task_id=%s retry_scheduled=%s",
                        task.task_id, should_retry,
                    )
                    return False

                # An ACK failure must not be treated as a processor failure.
                acknowledged = await service.acknowledge(task)
                if not acknowledged:
                    logger.warning("Room audio mix was not acknowledged: task_id=%s", task.task_id)
                    return False
                await service.increment_worker_stats(processed=1)
                logger.info("Room audio mix completed: task_id=%s room_id=%s", task.task_id, task.room_id)
                return True
            finally:
                self._current_task = None
                await service.update_heartbeat(current_task_id="")

    async def _orphan_recovery_loop(self) -> None:
        service = self._require_redis_service()
        await asyncio.sleep(30)
        while self._running:
            try:
                await asyncio.sleep(service._config.worker_timeout_sec)
                if not self._running:
                    break
                if self._processing_lock.locked():
                    continue
                tasks = await service.claim_orphaned_tasks(
                    min_idle_time_ms=self._claim_min_idle_time_ms, count=1,
                )
                for task in tasks:
                    if not self._running:
                        break
                    task.retry_count += 1
                    await self._process_task(task)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Room audio mix orphan recovery error")
