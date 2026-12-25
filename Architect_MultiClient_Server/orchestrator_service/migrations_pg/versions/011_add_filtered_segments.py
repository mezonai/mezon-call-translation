"""Store the transcript segments that were filtered out.

Revision ID: 011_add_filtered_segments
Revises: 010_add_room_full_audio_info
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "011_add_filtered_segments"
down_revision = "010_add_room_full_audio_info"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "filtered_segments",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("track_ref_id", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("filter_reason", sa.Text(), nullable=False),
        sa.Column("filter_score", sa.Float(), nullable=True),
        sa.Column("start_time", sa.Float(), nullable=False),
        sa.Column("end_time", sa.Float(), nullable=False),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("segment_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
    )
    # A batch can be processed more than once; this key makes the second write an update.
    op.create_index(
        "uq_filtered_segments_span",
        "filtered_segments",
        ["track_ref_id", "source", "filter_reason", "start_time", "end_time"],
        unique=True,
    )
    op.create_index("ix_filtered_segments_created_at", "filtered_segments", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_table("filtered_segments")
