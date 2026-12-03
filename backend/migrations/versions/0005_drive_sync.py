"""Private planner snapshots and restart-safe Drive transport state."""

import sqlalchemy as sa
from alembic import op

revision = "0005_drive_sync"
down_revision = "0004_bot_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "drive_sync_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("data", sa.String(), nullable=False),
    )
    op.create_table(
        "planner_snapshots",
        sa.Column("sha256", sa.String(), primary_key=True),
        sa.Column("horizon_start", sa.String(), primary_key=True),
        sa.Column("horizon_end", sa.String(), primary_key=True),
        sa.Column("result", sa.String()),
        sa.Column("analyzed_at", sa.String(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("planner_snapshots")
    op.drop_table("drive_sync_state")
