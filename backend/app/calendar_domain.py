from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from app.work_calendar import WorkCalendar

MOSCOW = ZoneInfo("Europe/Moscow")
DAY = timedelta(days=1)
TRIP_BUFFER = timedelta(hours=24)
WorkKind = Literal["working", "nonworking", "short", "transferred"]
RoutineMode = Literal["regular", "work", "transfer"]
TripPolicy = Literal["keep", "overlap", "day"]


def local_at(day: date, clock: time = time()) -> datetime:
    return datetime.combine(day, clock, MOSCOW)


@dataclass(frozen=True, slots=True)
class Span:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("An instant must include a time zone")
        start, end = self.start.astimezone(UTC), self.end.astimezone(UTC)
        if start >= end:
            raise ValueError("An interval must have a positive duration")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    def intersect(self, other: Span) -> Span | None:
        start, end = max(self.start, other.start), min(self.end, other.end)
        return Span(start, end) if start < end else None

    def overlaps(self, other: Span) -> bool:
        return self.start < other.end and other.start < self.end


def publication_window(now: datetime) -> Span:
    local = now.astimezone(MOSCOW)
    year, month = divmod(local.month - 1 + 3, 12)
    return Span(now, local_at(date(local.year + year, month + 1, 1)))


def local_days(window: Span, *, previous: bool = False) -> Iterator[date]:
    day = window.start.astimezone(MOSCOW).date() - (DAY if previous else timedelta())
    while local_at(day) < window.end:
        yield day
        day += DAY


def visible_windows(window: Span) -> Iterator[Span]:
    for day in local_days(window, previous=True):
        awake = Span(local_at(day, time(9)), local_at(day + DAY, time(1)))
        if visible := awake.intersect(window):
            yield visible


@dataclass(frozen=True, slots=True)
class CategorySpec:
    color: str
    blocking: bool = True
    duration: int | None = None
    before: int | None = 0
    after: int | None = 0


@dataclass(frozen=True, slots=True)
class EventTiming:
    event: Span
    busy: Span


def event_timing(
    category: CategorySpec,
    start: datetime,
    *,
    end: datetime | None = None,
    busy_start: datetime | None = None,
    busy_end: datetime | None = None,
) -> EventTiming:
    if start.utcoffset() is None:
        raise ValueError("An instant must include a time zone")
    start = start.astimezone(UTC)
    if end is None:
        if category.duration is None:
            raise ValueError("Event duration is required")
        end = start + timedelta(minutes=category.duration)
    event = Span(start, end)
    if busy_start is None:
        if category.before is None:
            raise ValueError("Departure time is required")
        busy_start = event.start - timedelta(minutes=category.before)
    if busy_end is None:
        if category.after is None:
            raise ValueError("Return time is required")
        busy_end = event.end + timedelta(minutes=category.after)
    busy = Span(busy_start, busy_end)
    if busy.start > event.start or busy.end < event.end:
        raise ValueError("Busy time must contain the event")
    return EventTiming(event, busy)


@dataclass(frozen=True, slots=True)
class Routine:
    key: str
    category: CategorySpec
    weekdays: frozenset[int]
    start: time
    end: time
    mode: RoutineMode = "regular"
    skip_vacation: bool = False
    trip_policy: TripPolicy = "keep"
    valid_from: date | None = None
    valid_through: date | None = None
    title: str = ""
    category_key: str = ""
    category_history: tuple[tuple[datetime, CategorySpec], ...] = ()

    def timing_on(self, day: date) -> EventTiming:
        end_day = day + DAY if self.end < self.start else day
        start = local_at(day, self.start)
        category = next((value for since, value in reversed(self.category_history) if since <= start), self.category)
        return event_timing(category, start, end=local_at(end_day, self.end))


@dataclass(frozen=True, slots=True)
class OccurrenceOverride:
    routine: str
    original_day: date
    manual: bool
    replacement: EventTiming | None
    title: str | None = None


@dataclass(frozen=True, slots=True)
class Event:
    category: CategorySpec
    timing: EventTiming
    ref: str = ""
    title: str = ""
    category_key: str = ""


@dataclass(frozen=True, slots=True)
class Trip:
    category: CategorySpec
    away: Span
    ref: str = ""
    title: str = ""
    category_key: str = ""

    @property
    def timing(self) -> EventTiming:
        return EventTiming(
            self.away,
            Span(self.away.start - TRIP_BUFFER, self.away.end + TRIP_BUFFER),
        )


@dataclass(frozen=True, slots=True)
class CalendarInputs:
    routines: tuple[Routine, ...]
    occurrences: tuple[OccurrenceOverride, ...]
    events: tuple[Event, ...]
    trips: tuple[Trip, ...]
    vacations: frozenset[date]
    work_overrides: Mapping[date, WorkKind]


def private_events(inputs: CalendarInputs, window: Span, calendar: WorkCalendar) -> Iterator[Event]:
    """Expand confirmed events. The caller decides what to publish or merge."""
    yield from (event for event in inputs.events if event.timing.busy.overlaps(window))
    for trip in inputs.trips:
        if (timing := trip.timing).busy.overlaps(window):
            yield Event(trip.category, timing, trip.ref, trip.title, trip.category_key)

    routines = {routine.key: routine for routine in inputs.routines}
    overrides: dict[tuple[str, date], OccurrenceOverride] = {}
    for item in inputs.occurrences:
        key = (item.routine, item.original_day)
        if item.manual or key not in overrides:
            overrides[key] = item
    for item in overrides.values():
        if (timing := item.replacement) is not None and timing.busy.overlaps(window):
            routine = routines[item.routine]
            if (
                not item.manual
                and (routine.skip_vacation or routine.mode != "regular")
                and timing.event.start.astimezone(MOSCOW).date() in inputs.vacations
            ):
                continue
            yield Event(
                routine.category, timing, f"r:{item.routine}:{item.original_day.isoformat()}",
                item.title if item.title is not None else routine.title, routine.category_key,
            )

    # Buffers can extend into adjacent days; the catalog limits each to one day.
    candidates = Span(window.start - 2 * DAY, window.end + DAY)
    for day in local_days(candidates):
        work = inputs.work_overrides.get(day)
        if work is None:
            work = calendar.kind(day)
        for routine in inputs.routines:
            if (routine.key, day) in overrides:
                continue
            if routine.valid_from and day < routine.valid_from:
                continue
            if routine.valid_through and day > routine.valid_through:
                continue
            if routine.mode == "transfer":
                if work != "transferred":
                    continue
            elif day.weekday() not in routine.weekdays or (
                routine.mode == "work" and work in ("nonworking", "transferred")
            ):
                continue
            if day in inputs.vacations and (routine.skip_vacation or routine.mode != "regular"):
                continue
            timing = routine.timing_on(day)
            if not timing.busy.overlaps(window):
                continue
            if routine.trip_policy != "keep":
                affected = (
                    Span(local_at(day), local_at(day + DAY))
                    if routine.trip_policy == "day"
                    else timing.event
                )
                if any(trip.away.overlaps(affected) for trip in inputs.trips):
                    continue
            yield Event(
                routine.category, timing, f"r:{routine.key}:{day.isoformat()}",
                routine.title, routine.category_key,
            )


def busy_segments(events: tuple[Event, ...], window: Span) -> Iterator[tuple[Span, str]]:
    for event in events:
        if event.category.blocking and (visible := event.timing.busy.intersect(window)):
            for segment in visible_windows(visible):
                yield segment, event.category.color


def free_spans(events: tuple[Event, ...], window: Span) -> Iterator[Span]:
    """Subtract the union of blocking events from each allowed appointment window."""
    busy = sorted((event.timing.busy for event in events if event.category.blocking), key=lambda s: s.start)
    for awake in visible_windows(window):
        cursor = awake.start
        for interval in busy:
            if interval.end <= cursor:
                continue
            if interval.start >= awake.end:
                break
            if cursor < interval.start:
                yield Span(cursor, interval.start)
            cursor = max(cursor, interval.end)
            if cursor >= awake.end:
                break
        if cursor < awake.end:
            yield Span(cursor, awake.end)
