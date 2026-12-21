"""
Endpoint for record-service lifecycle events and audio-processing-service
room audio mix status.

Path matches record-service's default OrchestratorConfig.events_path
(record-service/src/record_service/config.py).
"""

from fastapi import APIRouter, Depends

from orchestrator_service.auth.transcript_auth import verify_api_key
from orchestrator_service.models.recording_event_models import (
    RecordingEventPayload,
    RecordingEventResponse,
    RoomAudioMixEventRequest,
)
from orchestrator_service.services.recording_event_service import RecordingEventService

router = APIRouter(prefix="/recordings", tags=["recording events"])

recording_event_service = RecordingEventService()


@router.post("/events", response_model=RecordingEventResponse)
async def recording_events_endpoint(  # type: ignore[explicit-any]
    body: RecordingEventPayload,
    auth: dict[str, str | bool] = Depends(verify_api_key),
) -> RecordingEventResponse:
    """
    Single idempotent entrypoint, dispatched on `event`: recording.* from
    record-service, room_audio_mix.updated from audio-processing-service.
    """

    if isinstance(body, RoomAudioMixEventRequest):
        return await recording_event_service.handle_room_audio_mix_event(body)

    return await recording_event_service.handle_recording_event(body)
