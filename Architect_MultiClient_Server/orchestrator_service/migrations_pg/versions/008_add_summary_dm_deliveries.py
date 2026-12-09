"""Add durable summary DM delivery tracking.

Revision ID: 008_summary_dm_deliveries
Revises: 007_add_correction_progress
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "008_summary_dm_deliveries"
down_revision = "007_add_correction_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "summary_dm_deliveries",
        sa.Column("room_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("recipient_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.Text(), nullable=True),
        sa.Column("message_id", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("room_id", "recipient_id"),
        sa.CheckConstraint("status IN ('pending', 'sent', 'failed')", name="ck_summary_dm_delivery_status"),
    )


def downgrade() -> None:
    op.drop_table("summary_dm_deliveries")
