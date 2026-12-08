from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from orchestrator_service.auth.authorization import AuthContext, require_any_permission
from orchestrator_service.constants.permissions import METADATA_EVENTS_VIEW_ALL
from orchestrator_service.models.summary_dm_models import (
    SummaryDMClaimRequest,
    SummaryDMClaimResponse,
    SummaryDMResultRequest,
)
from orchestrator_service.services.postgresql.pg_summary_dm_repository import PgSummaryDMRepository

router = APIRouter(prefix="/rooms", tags=["Summary DM"])


@router.post("/{room_id}/summary-dm/claim", response_model=SummaryDMClaimResponse)
async def claim_summary_dms(
    room_id: UUID,
    body: SummaryDMClaimRequest,
    auth: AuthContext = Depends(require_any_permission(METADATA_EVENTS_VIEW_ALL)),
    repository: PgSummaryDMRepository = Depends(PgSummaryDMRepository),
) -> SummaryDMClaimResponse:
    recipients = await repository.claim(room_id, body.recipient_ids)
    return SummaryDMClaimResponse(recipient_ids=recipients)


@router.post("/{room_id}/summary-dm/result")
async def record_summary_dm_result(
    room_id: UUID,
    body: SummaryDMResultRequest,
    auth: AuthContext = Depends(require_any_permission(METADATA_EVENTS_VIEW_ALL)),
    repository: PgSummaryDMRepository = Depends(PgSummaryDMRepository),
) -> dict[str, str]:
    recorded = await repository.record_result(
        room_id, body.recipient_id, body.status, body.channel_id, body.message_id, body.error,
    )
    if not recorded:
        raise HTTPException(status_code=404, detail="Summary DM delivery claim not found")
    return {"status": "ok"}
