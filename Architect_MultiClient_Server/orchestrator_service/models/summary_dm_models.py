from typing import Literal

from pydantic import BaseModel, Field


class SummaryDMClaimRequest(BaseModel):
    recipient_ids: list[str]


class SummaryDMClaimResponse(BaseModel):
    recipient_ids: list[str]


class SummaryDMResultRequest(BaseModel):
    recipient_id: str = Field(min_length=1)
    status: Literal["sent", "failed"]
    channel_id: str | None = None
    message_id: str | None = None
    error: str | None = None
