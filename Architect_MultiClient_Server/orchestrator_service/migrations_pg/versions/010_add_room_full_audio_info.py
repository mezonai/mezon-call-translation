"""add room full audio

Revision ID: 010_add_room_full_audio_info
Revises: 009_remove_derivative_tracking
Create Date: 2026-10-16 00:00:00.000000

Renumbered from 008 when merging develop (09/12/2026), to sit after
008_summary_dm_deliveries -> 009_remove_derivative_tracking.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "010_add_room_full_audio_info"
down_revision = "009_remove_derivative_tracking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "rooms",
        sa.Column("full_audio_info", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("rooms", "full_audio_info")
