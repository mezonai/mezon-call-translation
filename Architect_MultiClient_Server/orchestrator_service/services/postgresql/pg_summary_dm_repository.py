from uuid import UUID

from sqlalchemy import and_, func, or_, text, update
from sqlalchemy.dialects.postgresql import insert

from orchestrator_service.services.postgresql.database import get_session_factory
from orchestrator_service.services.postgresql.models import SummaryDMDelivery


class PgSummaryDMRepository:
    async def claim(self, room_id: UUID, recipient_ids: list[str]) -> list[str]:
        recipients = sorted(set(recipient_ids))
        if not recipients:
            return []
        async with get_session_factory()() as session, session.begin():
            inserted = await session.scalars(
                insert(SummaryDMDelivery)
                .values([
                    dict(room_id=room_id, recipient_id=recipient, status="pending", attempts=1, claimed_at=func.now())
                    for recipient in recipients
                ])
                .on_conflict_do_nothing(index_elements=["room_id", "recipient_id"])
                .returning(SummaryDMDelivery.recipient_id)
            )
            claimed = list(inserted.all())
            reclaimed = await session.scalars(
                update(SummaryDMDelivery)
                .where(
                    SummaryDMDelivery.room_id == room_id,
                    SummaryDMDelivery.recipient_id.in_(recipients),
                    or_(
                        SummaryDMDelivery.status == "failed",
                        and_(
                            SummaryDMDelivery.status == "pending",
                            SummaryDMDelivery.claimed_at < func.now() - text("interval '10 minutes'"),
                        ),
                    ),
                )
                .values(status="pending", claimed_at=func.now(), attempts=SummaryDMDelivery.attempts + 1)
                .returning(SummaryDMDelivery.recipient_id)
            )
            claimed.extend(reclaimed.all())
        return sorted(claimed)

    async def record_result(
        self, room_id: UUID, recipient_id: str, status: str,
        channel_id: str | None, message_id: str | None, error: str | None,
    ) -> bool:
        async with get_session_factory()() as session, session.begin():
            recipient = await session.scalar(
                update(SummaryDMDelivery)
                .where(SummaryDMDelivery.room_id == room_id, SummaryDMDelivery.recipient_id == recipient_id)
                .values(
                    status=status, channel_id=channel_id, message_id=message_id,
                    sent_at=func.now() if status == "sent" else None,
                    last_error=error if status == "failed" else None,
                )
                .returning(SummaryDMDelivery.recipient_id)
            )
        return recipient is not None
