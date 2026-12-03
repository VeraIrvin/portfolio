"""Persist owner calendar settings, rules, and confirmed exceptions."""

import sqlalchemy as sa
from alembic import op

revision = "0002_calendar"
down_revision = "0001_categories"
branch_labels = None
depends_on = None


def _timing(*, nullable: bool):
    return tuple(sa.Column(name, sa.DateTime(), nullable=nullable) for name in (
        "event_start", "event_end", "busy_start", "busy_end",
    ))


def _contained(name: str):
    return sa.CheckConstraint(
        "event_start < event_end AND busy_start <= event_start AND event_end <= busy_end",
        name=name,
    )


def upgrade() -> None:
    op.add_column("categories", sa.Column("blocking", sa.Boolean(), nullable=False, server_default="1"))
    for name in ("duration", "before", "after"):
        op.add_column("categories", sa.Column(name, sa.Integer(), nullable=True))
    op.create_table(
        "calendar_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("published", sa.Boolean(), nullable=False),
        sa.Column("monochrome", sa.Boolean(), nullable=False),
        sa.CheckConstraint("id = 1", name="calendar_settings_single_row"),
    )
    op.create_table(
        "recurrence_rules",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id"), nullable=False),
        sa.Column("weekday_mask", sa.Integer(), nullable=False),
        sa.Column("start", sa.Time(), nullable=False),
        sa.Column("end", sa.Time(), nullable=False),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("skip_vacation", sa.Boolean(), nullable=False),
        sa.Column("trip_policy", sa.String(), nullable=False),
        sa.Column("valid_from", sa.Date()),
        sa.Column("valid_through", sa.Date()),
        sa.CheckConstraint("start != end", name="recurrence_rule_positive_duration"),
        sa.CheckConstraint("weekday_mask BETWEEN 0 AND 127", name="recurrence_rule_weekdays"),
        sa.CheckConstraint("mode IN ('regular','work','transfer')", name="recurrence_rule_mode"),
        sa.CheckConstraint("trip_policy IN ('keep','overlap','day')", name="recurrence_rule_trip_policy"),
    )
    op.create_table(
        "recurrence_exceptions",
        sa.Column("rule_key", sa.String(), sa.ForeignKey("recurrence_rules.key"), primary_key=True),
        sa.Column("original_day", sa.Date(), primary_key=True),
        sa.Column("manual", sa.Boolean(), primary_key=True),
        *_timing(nullable=True),
        _contained("recurrence_exception_timing"),
        sa.CheckConstraint(
            "(event_start IS NULL AND event_end IS NULL AND busy_start IS NULL AND busy_end IS NULL) "
            "OR (event_start IS NOT NULL AND event_end IS NOT NULL "
            "AND busy_start IS NOT NULL AND busy_end IS NOT NULL)",
            name="recurrence_exception_all_or_none",
        ),
    )
    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id"), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("cancelled", sa.Boolean(), nullable=False),
        *_timing(nullable=False),
        _contained("event_timing"),
    )
    op.create_index("ix_events_busy", "events", ["cancelled", "busy_start", "busy_end"])
    op.create_table(
        "trips",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id"), nullable=False),
        sa.Column("departure", sa.DateTime(), nullable=False),
        sa.Column("arrival", sa.DateTime(), nullable=False),
        sa.CheckConstraint("departure < arrival", name="trip_positive_duration"),
    )
    op.create_index("ix_trips_away", "trips", ["departure", "arrival"])
    op.create_table("vacations", sa.Column("day", sa.Date(), primary_key=True))
    op.create_table(
        "work_calendar_overrides",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.CheckConstraint("kind IN ('working','nonworking','short','transferred')", name="work_override_kind"),
    )


def downgrade() -> None:
    for table in (
        "work_calendar_overrides", "vacations", "trips", "events", "recurrence_exceptions",
        "recurrence_rules", "calendar_settings",
    ):
        op.drop_table(table)
    for name in ("after", "before", "duration", "blocking"):
        op.drop_column("categories", name)
