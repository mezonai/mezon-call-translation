"""Wire shared adapters and the derivative and room audio mix queues.

Mirrors record-service/src/record_service/bootstrap.py's role/shape.
"""

from __future__ import annotations

from dataclasses import dataclass

from audio_processing_service.config import Config, get_config
from audio_processing_service.infra.event_reporter import EventReporter
from audio_processing_service.infra.storage import S3Storage
from audio_processing_service.services.derivative_processor import DerivativeProcessor
from audio_processing_service.services.redis_derivative_queue_service import (
    RedisDerivativeQueueService,
)
from audio_processing_service.services.redis_room_audio_mix_queue_service import (
    RedisRoomAudioMixQueueService,
)
from audio_processing_service.services.room_audio_mix_processor import RoomAudioMixProcessor


@dataclass
class Application:
    config: Config
    storage: S3Storage
    event_reporter: EventReporter
    processor: DerivativeProcessor
    queue_service: RedisDerivativeQueueService
    room_audio_mix_processor: RoomAudioMixProcessor
    room_audio_mix_queue_service: RedisRoomAudioMixQueueService


def build_application(config: Config | None = None) -> Application:
    config = config or get_config()

    storage = S3Storage(config.minio)
    event_reporter = EventReporter(config.orchestrator)
    processor = DerivativeProcessor(config, storage, event_reporter)
    queue_service = RedisDerivativeQueueService()
    queue_service.set_processor(processor.process)

    room_audio_mix_processor = RoomAudioMixProcessor(config, storage, event_reporter)
    room_audio_mix_queue_service = RedisRoomAudioMixQueueService(
        claim_min_idle_time_ms=config.room_mix.claim_min_idle_time_ms,
    )
    room_audio_mix_queue_service.set_processor(room_audio_mix_processor.process)

    return Application(
        config=config,
        storage=storage,
        event_reporter=event_reporter,
        processor=processor,
        queue_service=queue_service,
        room_audio_mix_processor=room_audio_mix_processor,
        room_audio_mix_queue_service=room_audio_mix_queue_service,
    )
