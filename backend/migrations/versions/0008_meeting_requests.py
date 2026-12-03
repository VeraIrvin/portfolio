"""Private meeting requests and optimistic owner decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0008_meeting_requests"
down_revision = "0007_reconcile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "meeting_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(36), nullable=False, unique=True),
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("telegram_username", sa.String(32), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("start", sa.DateTime(), nullable=False),
        sa.Column("end", sa.DateTime(), nullable=False),
        sa.Column("counter_start", sa.DateTime()),
        sa.Column("counter_end", sa.DateTime()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("start < end", name="meeting_request_range"),
        sa.CheckConstraint(
            "(counter_start IS NULL AND counter_end IS NULL) OR "
            "(counter_start IS NOT NULL AND counter_end IS NOT NULL AND counter_start < counter_end)",
            name="meeting_counter_range",
        ),
        sa.CheckConstraint("status IN ('pending', 'accepted', 'declined', 'counterproposed')",
                           name="meeting_request_status"),
        sa.CheckConstraint("version >= 1", name="meeting_request_version"),
    )
    op.create_index("ix_meeting_requests_open", "meeting_requests", ["status", "id"])


def downgrade() -> None:
    op.drop_table("meeting_requests")
