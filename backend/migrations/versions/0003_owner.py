"""Owner aliases, occurrence titles, audit and serialized calendar revision."""

import sqlalchemy as sa
from alembic import op

revision = "0003_owner"
down_revision = "0002_calendar"
branch_labels = None
depends_on = None

TRACKED = (
    "categories", "calendar_settings", "recurrence_rules", "recurrence_exceptions",
    "events", "trips", "vacations", "work_calendar_overrides", "category_aliases",
)


def upgrade() -> None:
    op.add_column("recurrence_rules", sa.Column("category_defaults", sa.String()))
    op.add_column("recurrence_exceptions", sa.Column("title", sa.String()))
    op.add_column("trips", sa.Column("cancelled", sa.Boolean(), nullable=False, server_default="0"))
    for table in ("events", "recurrence_exceptions"):
        op.add_column(table, sa.Column("timing_mask", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "category_aliases",
        sa.Column("alias", sa.String(), primary_key=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id"), nullable=False),
    )
    op.create_table(
        "owner_revision", sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint("id = 1", name="owner_revision_single_row"),
    )
    op.execute("INSERT INTO owner_revision (id, revision) VALUES (1, 0)")
    op.create_table(
        "owner_changes", sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("after_revision", sa.Integer(), nullable=False),
        sa.Column("before_rows", sa.Text(), nullable=False),
        sa.Column("after_rows", sa.Text(), nullable=False),
        sa.Column("undone", sa.Boolean(), nullable=False, server_default="0"),
    )
    # Triggered revisions also notice writes by calendar import/admin connections.
    for table in TRACKED:
        for operation in ("INSERT", "UPDATE", "DELETE"):
            op.execute(
                f'CREATE TRIGGER "owner_revision_{table}_{operation.lower()}" '
                f'AFTER {operation} ON "{table}" BEGIN '
                'UPDATE owner_revision SET revision = revision + 1 WHERE id = 1; END'
            )


def downgrade() -> None:
    for table in TRACKED:
        for operation in ("insert", "update", "delete"):
            op.execute(f'DROP TRIGGER "owner_revision_{table}_{operation}"')
    op.drop_table("owner_changes")
    op.drop_table("owner_revision")
    op.drop_table("category_aliases")
    for table in ("events", "recurrence_exceptions"):
        op.drop_column(table, "timing_mask")
    op.drop_column("trips", "cancelled")
    op.drop_column("recurrence_exceptions", "title")
    op.drop_column("recurrence_rules", "category_defaults")
