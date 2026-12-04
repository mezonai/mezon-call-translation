"""add room full audio

Revision ID: 008_add_room_full_audio_info
Revises: 007_add_correction_progress
Create Date: 2026-10-16 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "008_add_room_full_audio_info"
down_revision = "007_add_correction_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "rooms",
        sa.Column("full_audio_info", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("rooms", "full_audio_info")
