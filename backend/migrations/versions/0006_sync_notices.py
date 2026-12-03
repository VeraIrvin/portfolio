"""Create the durable private Drive notification outbox."""

import sqlalchemy as sa
from alembic import op

revision = "0006_sync_notices"
down_revision = "0005_drive_sync"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "drive_notices",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("message", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("next_attempt", sa.DateTime(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.CheckConstraint("state IN ('pending', 'sent', 'expired', 'failed')", name="drive_notice_state"),
    )
    op.create_index("ix_drive_notices_ready", "drive_notices", ["state", "next_attempt"])


def downgrade() -> None:
    op.drop_table("drive_notices")
