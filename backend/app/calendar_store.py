import json
from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Time,
    and_,
    select,
)
from sqlalchemy.engine import Connection

from app.calendar_domain import (
    DAY,
    TRIP_BUFFER,
    CalendarInputs,
    CategorySpec,
    Event,
    EventTiming,
    OccurrenceOverride,
    Routine,
    Span,
    Trip,
)
from app.db import Base, Category

metadata = Base.metadata
calendar_settings = Table(
    "calendar_settings", metadata,
    Column("id", Integer, primary_key=True),
    Column("published", Boolean, nullable=False),
    Column("monochrome", Boolean, nullable=False),
    CheckConstraint("id = 1", name="calendar_settings_single_row"),
)
routines = Table(
    "recurrence_rules", metadata,
    Column("key", String, primary_key=True),
    Column("category_id", ForeignKey("categories.id"), nullable=False),
    Column("weekday_mask", Integer, nullable=False),
    Column("start", Time, nullable=False),
    Column("end", Time, nullable=False),
    Column("mode", String, nullable=False),
    Column("skip_vacation", Boolean, nullable=False),
    Column("trip_policy", String, nullable=False),
    Column("valid_from", Date),
    Column("valid_through", Date),
    Column("category_defaults", String),
    CheckConstraint("start != end", name="recurrence_rule_positive_duration"),
    CheckConstraint("weekday_mask BETWEEN 0 AND 127", name="recurrence_rule_weekdays"),
    CheckConstraint("mode IN ('regular','work','transfer')", name="recurrence_rule_mode"),
    CheckConstraint("trip_policy IN ('keep','overlap','day')", name="recurrence_rule_trip_policy"),
)


def timing_columns(*, nullable: bool) -> tuple:
    return (
        Column("event_start", DateTime, nullable=nullable),
        Column("event_end", DateTime, nullable=nullable),
        Column("busy_start", DateTime, nullable=nullable),
        Column("busy_end", DateTime, nullable=nullable),
    )


def timing_constraint(name: str) -> CheckConstraint:
    return CheckConstraint(
        "event_start < event_end AND busy_start <= event_start AND event_end <= busy_end",
        name=name,
    )


exceptions = Table(
    "recurrence_exceptions", metadata,
    Column("rule_key", ForeignKey("recurrence_rules.key"), primary_key=True),
    Column("original_day", Date, primary_key=True),
    Column("manual", Boolean, primary_key=True),
    Column("title", String),
    Column("timing_mask", Integer, nullable=False, server_default="0"),
    *timing_columns(nullable=True),
    timing_constraint("recurrence_exception_timing"),
    CheckConstraint(
        "(event_start IS NULL AND event_end IS NULL AND busy_start IS NULL AND busy_end IS NULL) "
        "OR (event_start IS NOT NULL AND event_end IS NOT NULL "
        "AND busy_start IS NOT NULL AND busy_end IS NOT NULL)",
        name="recurrence_exception_all_or_none",
    ),
)
events = Table(
    "events", metadata,
    Column("id", Integer, primary_key=True),
    Column("category_id", ForeignKey("categories.id"), nullable=False),
    Column("title", String, nullable=False),
    Column("cancelled", Boolean, nullable=False),
    Column("timing_mask", Integer, nullable=False, server_default="0"),
    *timing_columns(nullable=False),
    timing_constraint("event_timing"),
)
Index("ix_events_busy", events.c.cancelled, events.c.busy_start, events.c.busy_end)
trips = Table(
    "trips", metadata,
    Column("id", Integer, primary_key=True),
    Column("category_id", ForeignKey("categories.id"), nullable=False),
    Column("departure", DateTime, nullable=False),
    Column("arrival", DateTime, nullable=False),
    Column("cancelled", Boolean, nullable=False, server_default="0"),
    CheckConstraint("departure < arrival", name="trip_positive_duration"),
)
Index("ix_trips_away", trips.c.departure, trips.c.arrival)
vacations = Table("vacations", metadata, Column("day", Date, primary_key=True))
work_overrides = Table(
    "work_calendar_overrides", metadata,
    Column("day", Date, primary_key=True),
    Column("kind", String, nullable=False),
    CheckConstraint("kind IN ('working','nonworking','short','transferred')", name="work_override_kind"),
)

# SQLite stores timezone-free values; normalization is at this persistence boundary.


def stored(instant: datetime) -> datetime:
    return instant.astimezone(UTC).replace(tzinfo=None)


def _instant(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC)


def _timing(row) -> EventTiming:
    return EventTiming(
        Span(_instant(row.event_start), _instant(row.event_end)),
        Span(_instant(row.busy_start), _instant(row.busy_end)),
    )


DEFAULT_END = 1
DEFAULT_BEFORE = 2
DEFAULT_AFTER = 4


def default_timing_mask(times) -> int:
    return (
        (DEFAULT_END if times.end is None else 0)
        | (DEFAULT_BEFORE if times.busy_start is None else 0)
        | (DEFAULT_AFTER if times.busy_end is None else 0)
    )


def timing_values(timing: EventTiming | None) -> dict:
    if timing is None:
        return dict.fromkeys(("event_start", "event_end", "busy_start", "busy_end"))
    return dict(
        event_start=stored(timing.event.start), event_end=stored(timing.event.end),
        busy_start=stored(timing.busy.start), busy_end=stored(timing.busy.end),
    )


def read_settings(connection: Connection):
    return connection.execute(select(calendar_settings)).one_or_none()


def rule_defaults(raw: str) -> tuple[dict, list]:
    defaults = json.loads(raw)
    changes = defaults.pop("changes", [])
    return defaults, changes


def _rule(row, category: CategorySpec, key: str, name: str) -> Routine:
    changes = ()
    if row.category_defaults:
        baseline, effective = rule_defaults(row.category_defaults)
        changes = tuple(
            (datetime.fromisoformat(since), CategorySpec(category.color, category.blocking, **values))
            for since, values in effective
        )
        category = CategorySpec(category.color, category.blocking, **baseline)
    return Routine(
        row.key, category, frozenset(day for day in range(7) if row.weekday_mask & (1 << day)),
        row.start, row.end, row.mode, row.skip_vacation, row.trip_policy,
        row.valid_from, row.valid_through, name, key, changes,
    )


def read_calendar(connection: Connection, window: Span) -> CalendarInputs:
    start, end = stored(window.start), stored(window.end)
    categories, names = {}, {}
    for row in connection.execute(select(Category)):
        categories[row.id] = CategorySpec(row.public_color, row.blocking, row.duration, row.before, row.after)
        names[row.id] = (row.slug, row.name)
    return CalendarInputs(
        routines=tuple(
            _rule(row, categories[row.category_id], *names[row.category_id])
            for row in connection.execute(select(routines))
        ),
        occurrences=tuple(
            OccurrenceOverride(
                row.rule_key, row.original_day, row.manual,
                _timing(row) if row.event_start is not None else None,
                row.title,
            )
            for row in connection.execute(select(exceptions))
        ),
        events=tuple(
            Event(
                categories[row.category_id], _timing(row), f"e{row.id}",
                row.title, names[row.category_id][0],
            )
            for row in connection.execute(select(events).where(and_(
                events.c.cancelled.is_(False), events.c.busy_start < end, events.c.busy_end > start,
            )))
        ),
        trips=tuple(
            Trip(
                categories[row.category_id], Span(_instant(row.departure), _instant(row.arrival)),
                f"t{row.id}", names[row.category_id][1], names[row.category_id][0],
            )
            for row in connection.execute(select(trips).where(
                trips.c.cancelled.is_(False),
                trips.c.departure < end + TRIP_BUFFER + DAY,
                trips.c.arrival > start - TRIP_BUFFER - DAY,
            ))
        ),
        vacations=frozenset(connection.execute(select(vacations.c.day)).scalars()),
        work_overrides=dict(connection.execute(select(work_overrides)).tuples().all()),
    )
