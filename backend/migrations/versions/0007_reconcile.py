"""Private planner identities, owner guards and review proposals."""

import sqlalchemy as sa
from alembic import op

revision = "0007_reconcile"
down_revision = "0006_sync_notices"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "planner_objects",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("signature", sa.String(), nullable=False),
        sa.Column("proposal", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("snapshot", sa.Text(), nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("owner_change", sa.Integer(), nullable=False),
        sa.Column("tombstone", sa.Boolean(), nullable=False, server_default="0"),
    )
    op.create_table(
        "planner_pending",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("proposal", sa.Text(), nullable=False),
        sa.Column("object_id", sa.Integer()),
        sa.Column("state", sa.String(), nullable=False),
    )
    op.create_index("planner_objects_source", "planner_objects", ["source"])
    op.create_index("planner_pending_source_key", "planner_pending", ["source", "key"])
    op.create_index("planner_pending_state_id", "planner_pending", ["state", "id"])
    op.create_table(
        "planner_cell_cache",
        sa.Column("source", sa.String(), primary_key=True),
        sa.Column("day", sa.String(), primary_key=True),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("candidates", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("planner_cell_cache")
    op.drop_table("planner_pending")
    op.drop_table("planner_objects")
