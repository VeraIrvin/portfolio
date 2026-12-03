"""Track owner opt-in and durable daily summaries."""

import sqlalchemy as sa
from alembic import op

revision = "0004_bot_jobs"
down_revision = "0003_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "owner_bot_subscription",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("id = 1", name="owner_bot_single_subscription"),
    )
    op.create_table(
        "scheduled_jobs",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("local_day", sa.Date(), primary_key=True),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("next_attempt", sa.DateTime(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.CheckConstraint("kind IN ('today', 'tomorrow')", name="summary_kind"),
        sa.CheckConstraint("state IN ('pending', 'sent', 'expired', 'failed')", name="summary_state"),
    )


def downgrade() -> None:
    op.drop_table("scheduled_jobs")
    op.drop_table("owner_bot_subscription")
