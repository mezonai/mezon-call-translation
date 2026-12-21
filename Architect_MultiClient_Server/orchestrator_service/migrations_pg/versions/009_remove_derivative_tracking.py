"""remove obsolete derivative tracking

Revision ID: 009_remove_derivative_tracking
Revises: 008_summary_dm_deliveries
Create Date: 2026-11-09 00:00:00.000000

Record-service now stores the original capture as client-playable Ogg/Opus,
so tracks no longer need a separate derivative lifecycle.

Renumbered from 008 when merging develop into feat/merge-audio (09/12/2026):
develop had two migrations cut from 007 in parallel (this one and
008_summary_dm_deliveries), so `alembic upgrade head` failed with "multiple
heads". Revision ID renamed too: no DB had applied either 008 yet (dev was
still at 007).
"""

import sqlalchemy as sa
from alembic import op

revision = "009_remove_derivative_tracking"
down_revision = "008_summary_dm_deliveries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_tracks_derivative_status", table_name="tracks")
    op.drop_column("tracks", "derivative_status")


def downgrade() -> None:
    op.add_column("tracks", sa.Column("derivative_status", sa.Text(), nullable=True))
    op.create_index("ix_tracks_derivative_status", "tracks", ["derivative_status"])
