"""Create the category catalog."""

import sqlalchemy as sa
from alembic import op

revision = "0001_categories"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "categories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("public_color", sa.String(), nullable=False),
        sa.UniqueConstraint("slug"),
    )


def downgrade() -> None:
    op.drop_table("categories")
