"""Private service contracts shared by the Telegram UI and the owner worker."""

from dataclasses import dataclass
from datetime import date, datetime, time

from app.calendar_domain import EventTiming, RoutineMode, Span, TripPolicy


class OwnerError(ValueError):
    """A safe, actionable Russian message for the authenticated owner."""


@dataclass(frozen=True, slots=True)
class CategoryDraft:
    key: str
    name: str
    color: str = "#C6CBD3"
    aliases: tuple[str, ...] = ()
    duration: int | None = None
    before: int | None = 0
    after: int | None = 0
    blocking: bool = True


@dataclass(frozen=True, slots=True)
class OwnerCategory(CategoryDraft):
    pass


@dataclass(frozen=True, slots=True)
class OwnerRule:
    key: str
    category: str
    weekdays: frozenset[int]
    start: time
    end: time
    mode: RoutineMode = "regular"
    skip_vacation: bool = False
    trip_policy: TripPolicy = "keep"
    valid_from: date | None = None
    valid_through: date | None = None


@dataclass(frozen=True, slots=True)
class OwnerEntry:
    ref: str
    title: str
    timing: EventTiming
    category: str
    blocking: bool = True


@dataclass(frozen=True, slots=True)
class Times:
    start: datetime
    end: datetime | None = None
    busy_start: datetime | None = None
    busy_end: datetime | None = None


@dataclass(frozen=True, slots=True)
class AddEvent:
    title: str
    times: Times
    category: str | None = None
    remember: CategoryDraft | None = None


@dataclass(frozen=True, slots=True)
class AddEvents:
    events: tuple[AddEvent, ...]


@dataclass(frozen=True, slots=True)
class Move:
    ref: str
    times: Times
    title: str | None = None
    category: str | None = None


@dataclass(frozen=True, slots=True)
class Cancel:
    ref: str


@dataclass(frozen=True, slots=True)
class SetCategory:
    draft: CategoryDraft
    apply_existing: bool = False


@dataclass(frozen=True, slots=True)
class SetRoutine:
    rule: OwnerRule


@dataclass(frozen=True, slots=True)
class CancelRoutine:
    key: str
    from_day: date


@dataclass(frozen=True, slots=True)
class Vacation:
    start: date
    end: date
    remove: bool = False


@dataclass(frozen=True, slots=True)
class SaveTrip:
    away: Span
    ref: str | None = None
    category: str | None = None


Action = AddEvent | AddEvents | Move | Cancel | SetCategory | SetRoutine | CancelRoutine | Vacation | SaveTrip


@dataclass(frozen=True, slots=True)
class Preview:
    revision: int
    text: str
    requires_confirmation: bool = False


@dataclass(frozen=True, slots=True)
class Receipt:
    change_id: int
    text: str
