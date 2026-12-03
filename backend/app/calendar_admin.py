from __future__ import annotations

import argparse
import os
import sys
from datetime import date, time
from pathlib import Path
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.calendar_domain import (
    MOSCOW,
    CategorySpec,
    RoutineMode,
    Span,
    TripPolicy,
    WorkKind,
    event_timing,
    publication_window,
)
from app.calendar_store import (
    calendar_settings,
    default_timing_mask,
    events,
    exceptions,
    read_settings,
    routines,
    stored,
    timing_values,
    trips,
    vacations,
    work_overrides,
)
from app.config import Settings
from app.db import Category, create_db_engine
from app.migration import upgrade_database
from app.owner_service import aliases
from app.work_calendar import load_work_calendar

Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Title = Annotated[str, Field(min_length=1, max_length=256)]
Minutes = Annotated[int, Field(ge=0, le=1440)]
Weekday = Annotated[int, Field(ge=0, le=6)]


class PrivateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class CategoryInput(PrivateModel):
    key: Code
    name: Title
    aliases: tuple[Title, ...] = ()
    color: Annotated[str, Field(pattern=r"^#[a-fA-F0-9]{6}$")]
    blocking: bool = True
    duration: Annotated[int, Field(gt=0, le=1440)] | None = None
    before: Minutes | None = 0
    after: Minutes | None = 0

    def spec(self) -> CategorySpec:
        return CategorySpec(self.color.upper(), self.blocking, self.duration, self.before, self.after)


class RoutineInput(PrivateModel):
    key: Code
    category: Code
    weekdays: frozenset[Weekday] = frozenset()
    start: time
    end: time
    mode: RoutineMode = "regular"
    skip_vacation: bool = False
    trip_policy: TripPolicy = "keep"
    valid_from: date | None = None
    valid_through: date | None = None

    @model_validator(mode="after")
    def valid_rule(self) -> RoutineInput:
        if self.start.tzinfo or self.end.tzinfo or self.start == self.end:
            raise ValueError("Recurring times must be distinct local times")
        if (self.mode == "transfer") == bool(self.weekdays):
            raise ValueError("Only transfer rules omit weekdays")
        if self.valid_from and self.valid_through and self.valid_from > self.valid_through:
            raise ValueError("Invalid rule dates")
        return self


class TimingInput(PrivateModel):
    start: AwareDatetime
    end: AwareDatetime | None = None
    busy_start: AwareDatetime | None = None
    busy_end: AwareDatetime | None = None

    def resolve(self, category: CategorySpec):
        return event_timing(
            category, self.start, end=self.end, busy_start=self.busy_start, busy_end=self.busy_end,
        )


class EventInput(PrivateModel):
    category: Code
    title: Title
    timing: TimingInput
    cancelled: bool = False


class ExceptionInput(PrivateModel):
    routine: Code
    original_day: date
    manual: bool = True
    replacement: TimingInput | None = None


class TripInput(PrivateModel):
    category: Code
    departure: AwareDatetime
    arrival: AwareDatetime


class InitialCalendar(PrivateModel):
    monochrome: bool = False
    categories: list[CategoryInput] = Field(min_length=1)
    routines: list[RoutineInput] = Field(default_factory=list)
    events: list[EventInput] = Field(default_factory=list)
    exceptions: list[ExceptionInput] = Field(default_factory=list)
    trips: list[TripInput] = Field(default_factory=list)
    vacations: frozenset[date] = frozenset()
    work_overrides: dict[date, WorkKind] = Field(default_factory=dict)


def initialize(connection: Connection, config: InitialCalendar) -> None:
    # Serialize the one-time preflight and write without replacing initialized data.
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    if read_settings(connection) is not None:
        raise ValueError("Calendar already initialized")
    category_table = Category.__table__
    if connection.scalar(select(Category.id).limit(1)) is not None:
        raise ValueError("Category catalog already contains records")
    catalog = {item.key: item.spec() for item in config.categories}
    ids = {}
    for item in config.categories:
        ids[item.key] = connection.execute(insert(category_table).values(
            slug=item.key, name=item.name, public_color=catalog[item.key].color,
            blocking=item.blocking, duration=item.duration, before=item.before, after=item.after,
        )).inserted_primary_key[0]
        names = {" ".join(value.casefold().split()) for value in (item.key, item.name, *item.aliases)}
        if "" in names:
            raise ValueError("Empty category alias")
        connection.execute(insert(aliases), [
            {"alias": name, "category_id": ids[item.key]} for name in sorted(names)
        ])
    by_rule = {item.key: item.category for item in config.routines}
    for item in config.routines:
        category = catalog[item.category]
        if category.before is None or category.after is None:
            raise ValueError("Recurring travel buffers must be explicit")
        connection.execute(insert(routines).values(
            key=item.key, category_id=ids[item.category],
            weekday_mask=sum(1 << day for day in item.weekdays), start=item.start, end=item.end,
            mode=item.mode, skip_vacation=item.skip_vacation, trip_policy=item.trip_policy,
            valid_from=item.valid_from, valid_through=item.valid_through,
        ))
    for item in config.exceptions:
        category = catalog[by_rule[item.routine]]
        timing = item.replacement.resolve(category) if item.replacement else None
        connection.execute(insert(exceptions).values(
            rule_key=item.routine, original_day=item.original_day, manual=item.manual, **timing_values(timing),
            timing_mask=default_timing_mask(item.replacement) if item.replacement else 0,
        ))
    for item in config.events:
        connection.execute(insert(events).values(
            category_id=ids[item.category], title=item.title, cancelled=item.cancelled,
            timing_mask=default_timing_mask(item.timing),
            **timing_values(item.timing.resolve(catalog[item.category])),
        ))
    for item in config.trips:
        if not catalog[item.category].blocking:
            raise ValueError("Trip category must block availability")
        away = Span(item.departure, item.arrival)
        connection.execute(insert(trips).values(
            category_id=ids[item.category], departure=stored(away.start), arrival=stored(away.end),
        ))
    if config.vacations:
        connection.execute(insert(vacations), [{"day": day} for day in config.vacations])
    if config.work_overrides:
        connection.execute(insert(work_overrides), [
            {"day": day, "kind": kind} for day, kind in config.work_overrides.items()
        ])
    connection.execute(insert(calendar_settings).values(id=1, published=False, monochrome=config.monochrome))
    connection.commit()


def warn_unverified_years(settings: Settings) -> None:
    from app.calendar_api import utc_now

    now = utc_now()
    horizon = publication_window(now)
    work = load_work_calendar(settings.work_calendar)
    last_year = (horizon.end.astimezone(MOSCOW) - horizon.end.resolution).year
    for year in range(now.astimezone(MOSCOW).year, last_year + 1):
        if year not in work.years:
            print(f"Warning: production calendar not verified for {year}.", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage the local calendar (owner only)")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="initialize an empty calendar; publication remains off")
    init.add_argument("file", help="path to private JSON or - for stdin")
    commands.add_parser("publish", help="enable public availability")
    commands.add_parser("pause", help="disable public availability")
    commands.add_parser("status", help="report publication status and unverified calendar years")
    args = parser.parse_args()
    os.umask(0o077)
    settings = Settings.from_env()
    engine = create_db_engine(settings.database)
    try:
        warn_unverified_years(settings)
        if args.command == "init":
            raw = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            config = InitialCalendar.model_validate_json(raw)
            settings.database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            upgrade_database(settings.database)
            with engine.connect() as connection:
                initialize(connection, config)
            print("Calendar initialized; publication paused.")
        else:
            if not settings.database.is_file():
                raise ValueError("No calendar database")
            with engine.begin() as connection:
                if args.command == "status":
                    state = read_settings(connection)
                    print("Not configured." if state is None else (
                        "Published." if state.published else "Publication paused."
                    ))
                else:
                    result = connection.execute(update(calendar_settings).where(
                        calendar_settings.c.id == 1,
                    ).values(published=args.command == "publish"))
                    if result.rowcount != 1:
                        raise ValueError("Calendar has not been initialized")
                    print("Published." if args.command == "publish" else "Publication paused.")
    except (OSError, SQLAlchemyError, ValueError, KeyError, OverflowError):
        raise SystemExit("Calendar operation failed; check the database state and input format locally.") from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
