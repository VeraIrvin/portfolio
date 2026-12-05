"""Private calendar mutations, serialized with every other SQLite calendar writer."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    Time,
    and_,
    delete,
    insert,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError

from app.calendar_domain import (
    DAY,
    MOSCOW,
    CategorySpec,
    EventTiming,
    Span,
    event_timing,
    free_spans,
    local_at,
    private_events,
)
from app.calendar_store import (
    DEFAULT_END,
    _instant,
    calendar_settings,
    default_timing_mask,
    events,
    exceptions,
    metadata,
    read_calendar,
    routines,
    rule_defaults,
    stored,
    timing_values,
    trips,
    vacations,
    work_overrides,
)
from app.db import Category, create_db_engine
from app.owner_types import (
    Action,
    AddEvent,
    AddEvents,
    Cancel,
    CancelRoutine,
    CategoryDraft,
    Move,
    OwnerCategory,
    OwnerEntry,
    OwnerError,
    OwnerRule,
    Preview,
    Receipt,
    SaveTrip,
    SetCategory,
    SetRoutine,
    Times,
    Vacation,
)
from app.work_calendar import WorkCalendar

aliases = Table(
    "category_aliases", metadata,
    Column("alias", String, primary_key=True),
    Column("category_id", ForeignKey("categories.id"), nullable=False),
)
revision = Table(
    "owner_revision", metadata, Column("id", Integer, primary_key=True),
    Column("revision", Integer, nullable=False),
    CheckConstraint("id = 1", name="owner_revision_single_row"),
)
changes = Table(
    "owner_changes", metadata, Column("id", Integer, primary_key=True),
    Column("created_at", DateTime, nullable=False),
    Column("after_revision", Integer, nullable=False),
    Column("before_rows", Text, nullable=False), Column("after_rows", Text, nullable=False),
    Column("undone", Boolean, nullable=False, server_default="0"),
)
# Dependency order also defines safe reversal ordering for undo.
TABLES = (
    Category.__table__, calendar_settings, routines, exceptions, events, trips,
    vacations, work_overrides, aliases,
)
TABLE_BY_NAME = {table.name: table for table in TABLES}

TELEGRAM_EVENT_CATEGORIES = {
    "meeting": ("Встреча", ("встречи",)),
    "other": ("Другое", ("owner-event", "событие")),
    "gym": ("Зал", ("тренировка", "тренировки", "спортзал")),
    "massage": ("Массаж", ()),
    "french": ("Французский", ("французский язык", "français")),
    "psychotherapy": ("Психотерапия", ("терапия",)),
    "remote-work": ("Работа на удалёнке", ("работа на удаленке", "удалённая работа", "удаленная работа", "remote")),
    "office-work": ("Работа в офисе", ("офис", "офисная работа", "office")),
    "cosmetologist": ("Косметолог", ("косметология",)),
    "dentist": ("Зубной", ("стоматолог", "стоматология", "зубы")),
    "doctor": ("Врач", ("приём врача", "прием врача")),
    "travel": ("Путешествие", ("поездка", "owner-trip")),
}


def _normalize(value: str) -> str:
    return " ".join(value.casefold().split())


def ensure_default_category(connection, *, trip=False):
    key, name = ("owner-trip", "Поездка") if trip else ("owner-event", "Событие")
    existing = connection.execute(select(Category).where(Category.slug == key)).one_or_none()
    if existing is not None:
        return existing
    names = {key, _normalize(name)}
    if (connection.scalar(select(aliases.c.alias).where(aliases.c.alias.in_(names)).limit(1)) is not None
            or any({_normalize(row.slug), _normalize(row.name)} & names
                   for row in connection.execute(select(Category.slug, Category.name)))):
        raise OwnerError("Имя стандартной категории уже используется. Выберите категорию события.")
    draft = CategoryDraft(key, name)
    category_id = connection.execute(insert(Category).values(
        slug=key, name=name, public_color=draft.color,
        blocking=draft.blocking, duration=draft.duration, before=draft.before, after=draft.after,
    )).inserted_primary_key[0]
    connection.execute(insert(aliases), [dict(alias=alias, category_id=category_id) for alias in sorted(names)])
    return connection.execute(select(Category).where(Category.id == category_id)).one()


def _spec(row) -> CategorySpec:
    return CategorySpec(row.public_color, row.blocking, row.duration, row.before, row.after)


def _defaults(row) -> dict:
    return dict(duration=row.duration, before=0, after=0)


def _describe(span: Span) -> str:
    weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
    start, end = span.start.astimezone(MOSCOW), span.end.astimezone(MOSCOW)
    return (f"{weekdays[start.weekday()]} {start:%d.%m.%Y %H:%M} — "
            f"{weekdays[end.weekday()]} {end:%d.%m.%Y %H:%M} МСК")


def _where(table, row):
    return and_(*(column == row[column.name] for column in table.primary_key))


def _encode(rows) -> str:
    return json.dumps(rows, default=lambda value: value.isoformat(), ensure_ascii=False)


def _decode(payload: str) -> dict:
    result = json.loads(payload)
    for name, rows in result.items():
        table = TABLE_BY_NAME[name]
        for row in rows:
            for column in table.columns:
                value = row.get(column.name)
                if value is not None:
                    if isinstance(column.type, DateTime):
                        row[column.name] = datetime.fromisoformat(value)
                    elif isinstance(column.type, Date):
                        row[column.name] = date.fromisoformat(value)
                    elif isinstance(column.type, Time):
                        row[column.name] = time.fromisoformat(value)
    return result


class OwnerService:
    def __init__(
        self, database: Path, work_calendar: WorkCalendar, *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.engine = create_db_engine(database)
        self.work_calendar = work_calendar
        self.clock = clock

    def close(self) -> None:
        self.engine.dispose()

    def _entries(self, connection, window: Span, inputs=None) -> list[OwnerEntry]:
        return sorted(
            (OwnerEntry(e.ref, e.title, e.timing, e.category_key, e.category.blocking)
             for e in private_events(inputs if inputs is not None else read_calendar(connection, window),
                                     window, self.work_calendar)),
            key=lambda e: (e.timing.event.start, e.ref),
        )

    def snapshot(self, window: Span) -> list[OwnerEntry]:
        with self.engine.connect() as connection:
            # SQLAlchemy's autobegin alone does not start a SQLite read snapshot.
            connection.exec_driver_sql("BEGIN")
            return self._entries(connection, window)

    def deletion_options(self, day: date) -> tuple[int, list[OwnerEntry]]:
        with self.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            return self._revision(connection), self._entries(
                connection, Span(local_at(day), local_at(day + DAY)))

    def free(self, window: Span, minutes: int) -> list[Span]:
        if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes <= 0:
            raise OwnerError("Укажите положительную длительность в минутах.")
        with self.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            expanded = tuple(private_events(read_calendar(connection, window), window, self.work_calendar))
            return [span for span in free_spans(expanded, window)
                    if span.end - span.start >= timedelta(minutes=minutes)]

    def _catalog(self, connection) -> list[OwnerCategory]:
        by_category: dict[int, list[str]] = {}
        for row in connection.execute(select(aliases)):
            by_category.setdefault(row.category_id, []).append(row.alias)
        return [OwnerCategory(
            key=row.slug, name=row.name, color=row.public_color,
            aliases=tuple(sorted(by_category.get(row.id, ()))), duration=row.duration,
            before=0, after=0, blocking=row.blocking,
        ) for row in connection.execute(select(Category).order_by(Category.slug))]

    def catalog(self) -> list[OwnerCategory]:
        with self.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            return self._catalog(connection)

    def _rules(self, connection) -> list[OwnerRule]:
        return [OwnerRule(
            row.key, row.slug, frozenset(i for i in range(7) if row.weekday_mask & (1 << i)),
            row.start, row.end, row.mode, row.skip_vacation, row.trip_policy,
            row.valid_from, row.valid_through,
        ) for row in connection.execute(
            select(routines, Category.slug).join(Category, routines.c.category_id == Category.id)
            .order_by(routines.c.key)
        )]

    def rules(self) -> list[OwnerRule]:
        with self.engine.connect() as connection:
            return self._rules(connection)

    def _trips(self, connection) -> list[OwnerEntry]:
        result = []
        for row in connection.execute(
            select(trips, Category.slug, Category.name, Category.blocking)
            .join(Category, trips.c.category_id == Category.id)
            .where(trips.c.cancelled.is_(False)).order_by(trips.c.departure)
        ):
            start, end = _instant(row.departure), _instant(row.arrival)
            result.append(OwnerEntry(
                f"t{row.id}", row.name,
                EventTiming(Span(start, end), Span(start, end)),
                row.slug, row.blocking,
            ))
        return result

    def trips(self) -> list[OwnerEntry]:
        with self.engine.connect() as connection:
            return self._trips(connection)

    def calendar_snapshot(self, window: Span) -> dict:
        """Read the entire private calendar view from one SQLite snapshot."""
        with self.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            inputs = read_calendar(connection, window)
            return {
                "entries": self._entries(connection, window, inputs),
                "categories": self._catalog(connection),
                "routines": self._rules(connection),
                "trips": self._trips(connection),
                "vacations": sorted(inputs.vacations),
                "exceptions": inputs.occurrences,
            }

    def _revision(self, connection) -> int:
        return connection.scalar(select(revision.c.revision).where(revision.c.id == 1))

    def _rows(self, connection) -> dict:
        return {table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
                for table in TABLES}

    def _category(self, connection, key: str):
        normalized = _normalize(key)
        found = []
        alias_ids = set(connection.execute(
            select(aliases.c.category_id).where(aliases.c.alias == normalized)
        ).scalars())
        for row in connection.execute(select(Category)):
            if normalized in (_normalize(row.slug), _normalize(row.name)) or row.id in alias_ids:
                found.append(row)
        if len(found) != 1:
            raise OwnerError("Категория не найдена или неоднозначна; укажите её ключ.")
        return found[0]

    def _blocking_change(self, connection, draft: CategoryDraft) -> bool:
        old = connection.scalar(select(Category.blocking).where(Category.slug == draft.key))
        return old is not None and old != draft.blocking

    def _save_category(self, connection, draft: CategoryDraft, apply_existing: bool = False):
        if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", draft.key)
                or not draft.name.strip() or len(draft.name) > 256
                or not re.fullmatch(r"#[0-9a-fA-F]{6}", draft.color)):
            raise OwnerError("Проверьте ключ, название и цвет категории.")
        if draft.duration is not None and (
            type(draft.duration) is not int or not 0 < draft.duration <= 1440
        ):
            raise OwnerError("Проверьте длительность категории.")
        own = connection.execute(select(Category).where(Category.slug == draft.key)).one_or_none()
        keys = {_normalize(draft.key), _normalize(draft.name), *map(_normalize, draft.aliases)}
        if "" in keys:
            raise OwnerError("Псевдоним категории не может быть пустым.")
        for category in self._catalog(connection):
            if category.key == draft.key:
                continue
            if keys & {_normalize(category.key), _normalize(category.name), *category.aliases}:
                raise OwnerError("Название или псевдоним уже принадлежит другой категории.")
        if own:
            if not draft.blocking and connection.scalar(
                select(trips.c.id).where(trips.c.category_id == own.id, trips.c.cancelled.is_(False)).limit(1)
            ) is not None:
                raise OwnerError("Категория действующей поездки должна блокировать время.")
            # Old provisioned rules inherit defaults until the first catalog edit.
            connection.execute(update(routines).where(
                routines.c.category_id == own.id, routines.c.category_defaults.is_(None),
            ).values(category_defaults=json.dumps(_defaults(own))))
        values = dict(slug=draft.key, name=draft.name.strip(), public_color=draft.color.upper(),
                      blocking=draft.blocking, duration=draft.duration, before=0, after=0)
        if own:
            category_id = own.id
            connection.execute(update(Category).where(Category.id == category_id).values(**values))
        else:
            category_id = connection.execute(insert(Category).values(**values)).inserted_primary_key[0]
        connection.execute(delete(aliases).where(aliases.c.category_id == category_id))
        connection.execute(insert(aliases), [dict(alias=key, category_id=category_id) for key in sorted(keys)])
        new = self._category(connection, draft.key)
        if apply_existing:
            now = self.clock().astimezone(UTC)
            for rule in connection.execute(select(routines).where(routines.c.category_id == category_id)).all():
                baseline, history = rule_defaults(rule.category_defaults)
                history = [item for item in history if datetime.fromisoformat(item[0]) < now]
                history.append((now.isoformat(), _defaults(new)))
                connection.execute(update(routines).where(routines.c.key == rule.key).values(
                    category_defaults=json.dumps(dict(baseline, changes=history)),
                ))
            for row in connection.execute(select(events).where(
                events.c.category_id == category_id, events.c.cancelled.is_(False),
                events.c.event_start >= stored(now), events.c.timing_mask != 0,
            )).all():
                connection.execute(update(events).where(events.c.id == row.id).values(
                    **timing_values(self._retime(_spec(new), row)),
                ))
            rule_keys = select(routines.c.key).where(routines.c.category_id == category_id)
            for row in connection.execute(select(exceptions).where(
                exceptions.c.rule_key.in_(rule_keys), exceptions.c.event_start >= stored(now),
                exceptions.c.timing_mask != 0,
            )).all():
                connection.execute(update(exceptions).where(_where(exceptions, row._mapping)).values(
                    **timing_values(self._retime(_spec(new), row)),
                ))
        return new

    def _retime(self, category: CategorySpec, row):
        return self._timing(category, Times(
            _instant(row.event_start),
            None if row.timing_mask & DEFAULT_END and category.duration is not None else _instant(row.event_end),
        ))

    def _timing(self, category: CategorySpec, times: Times):
        try:
            return event_timing(category, times.start, end=times.end,
                                busy_start=times.busy_start, busy_end=times.busy_end)
        except (ValueError, OverflowError) as error:
            raise OwnerError("Уточните длительность и время начала/окончания события.") from error


    def _target(self, connection, ref: str):
        if re.fullmatch(r"[et][1-9][0-9]*", ref):
            table = events if ref[0] == "e" else trips
            row = connection.execute(select(table).where(table.c.id == int(ref[1:]))).one_or_none()
            if row is None or row.cancelled:
                raise OwnerError("Запись уже отменена или не найдена.")
            category = connection.execute(select(Category).where(Category.id == row.category_id)).one()
            return table, row, category
        if ref.startswith("r:"):
            try:
                _, key, raw_day = ref.split(":")
                day = date.fromisoformat(raw_day)
            except ValueError as error:
                raise OwnerError("Укажите точный идентификатор вхождения.") from error
            rule = connection.execute(select(routines).where(routines.c.key == key)).one_or_none()
            if rule is not None:
                # Look at the original date AND moved override, never match by displayed date.
                override = connection.execute(select(exceptions).where(
                    exceptions.c.rule_key == key, exceptions.c.original_day == day,
                ).order_by(exceptions.c.manual.desc())).first()
                window = Span(local_at(day) - 2 * DAY, local_at(day) + 3 * DAY)
                if override is not None and override.event_start is not None:
                    window = Span(_instant(override.event_start), _instant(override.event_end))
                if any(entry.ref == ref for entry in self._entries(connection, window)):
                    category = connection.execute(select(Category).where(Category.id == rule.category_id)).one()
                    if rule.category_defaults:
                        values = dict(category._mapping)
                        baseline, history = rule_defaults(rule.category_defaults)
                        when = local_at(day, rule.start)
                        values.update(next(
                            (defaults for since, defaults in reversed(history) if datetime.fromisoformat(since) <= when),
                            baseline,
                        ))
                        category = SimpleNamespace(**values)
                    return exceptions, (key, day), category
        raise OwnerError("Запись не найдена; обновите расписание.")

    def _put_occurrence(self, connection, target, timing, title=None, timing_mask=0):
        key, day = target
        where = and_(exceptions.c.rule_key == key, exceptions.c.original_day == day,
                     exceptions.c.manual.is_(True))
        old = connection.execute(select(exceptions).where(where)).one_or_none()
        effective = old or connection.execute(select(exceptions).where(
            exceptions.c.rule_key == key, exceptions.c.original_day == day,
        ).order_by(exceptions.c.manual.desc())).first()
        values = timing_values(timing)
        values["timing_mask"] = timing_mask
        values["title"] = title if title is not None else (effective.title if effective else None)
        if old:
            connection.execute(update(exceptions).where(where).values(**values))
        else:
            connection.execute(insert(exceptions).values(
                rule_key=key, original_day=day, manual=True, **values,
            ))

    def _execute(self, connection, action: Action) -> tuple[str, bool, list[Span], set[str]]:
        """Return result, intrinsic confirmation, affected windows and overlap exclusions."""
        if isinstance(action, AddEvents):
            if not action.events:
                raise OwnerError("Укажите хотя бы одно событие.")
            texts, windows, excluded = [], [], set()
            confirmation = False
            for event in action.events:
                text, intrinsic, affected, refs = self._execute(connection, event)
                texts.append(text)
                confirmation |= intrinsic
                windows.extend(affected)
                excluded.update(refs)
            return "\n".join(texts), confirmation, windows, excluded
        if isinstance(action, AddEvent):
            if not action.title.strip() or len(action.title) > 256:
                raise OwnerError("Укажите название события (до 256 символов).")
            confirmation = False
            if action.remember:
                confirmation = self._blocking_change(connection, action.remember)
                if action.category and _normalize(action.category) not in {
                    _normalize(action.remember.key), _normalize(action.remember.name),
                    *map(_normalize, action.remember.aliases),
                }:
                    raise OwnerError("Новая категория не соответствует выбранной.")
                category = self._save_category(connection, action.remember)
            else:
                category = (self._category(connection, action.category) if action.category
                            else ensure_default_category(connection))
            timing = self._timing(_spec(category), action.times)
            for entry in self._entries(connection, timing.event):
                if entry.timing.event == timing.event and (
                    _normalize(entry.title) == _normalize(action.title)
                    or entry.ref.startswith("r:") and entry.category == category.slug
                ):
                    return (f"Уже есть {entry.ref}: {_describe(timing.event)}.",
                            confirmation, [], {entry.ref})
            event_id = connection.execute(insert(events).values(
                category_id=category.id, title=action.title.strip(), cancelled=False,
                timing_mask=default_timing_mask(action.times),
                **timing_values(timing),
            )).inserted_primary_key[0]
            return (f"Добавлено e{event_id}: {_describe(timing.event)}.",
                    confirmation, [timing.event], {f"e{event_id}"})
        if isinstance(action, (Move, Cancel)):
            table, target, category = self._target(connection, action.ref)
            if isinstance(action, Cancel):
                if table is exceptions:
                    self._put_occurrence(connection, target, None)
                else:
                    connection.execute(update(table).where(table.c.id == target.id).values(cancelled=True))
                return f"Отменено {action.ref}.", table is trips, [], set()
            if action.title is not None and (not action.title.strip() or len(action.title) > 256):
                raise OwnerError("Укажите непустое название (до 256 символов).")
            if table is trips:
                if action.times.end is None or action.title:
                    raise OwnerError("Для поездки укажите только точные отправление и возвращение.")
                try:
                    away = Span(action.times.start, action.times.end)
                except ValueError as error:
                    raise OwnerError("Проверьте точные отправление и возвращение поездки.") from error
                return self._execute(connection, SaveTrip(away, action.ref, action.category or category.slug))
            if action.category:
                requested = self._category(connection, action.category)
                if table is exceptions and requested.id != category.id:
                    raise OwnerError("Для отдельного вхождения категория серии сохраняется.")
                if table is events:
                    category = requested
            timing = self._timing(_spec(category), action.times)
            if table is exceptions:
                self._put_occurrence(connection, target, timing, action.title, default_timing_mask(action.times))
            else:
                values = timing_values(timing)
                values["timing_mask"] = default_timing_mask(action.times)
                values["category_id"] = category.id
                if action.title is not None:
                    values["title"] = action.title.strip()
                connection.execute(update(events).where(events.c.id == target.id).values(**values))
            return (f"Изменено {action.ref}: {_describe(timing.event)}.",
                    False, [timing.event], {action.ref})
        if isinstance(action, SetCategory):
            blocking_change = self._blocking_change(connection, action.draft)
            self._save_category(connection, action.draft, action.apply_existing)
            return ("Категория сохранена. " + ("Изменены существующие записи." if action.apply_existing
                    else "Новая длительность — только для будущих добавлений."),
                    action.apply_existing or blocking_change, [], set())
        if isinstance(action, SetRoutine):
            rule = action.rule
            if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", rule.key)
                    or (rule.mode == "transfer") == bool(rule.weekdays)
                    or any(type(day) is not int or not 0 <= day <= 6 for day in rule.weekdays)
                    or rule.start == rule.end or rule.start.tzinfo or rule.end.tzinfo
                    or rule.mode not in ("regular", "work", "transfer")
                    or rule.trip_policy not in ("keep", "overlap", "day")
                    or rule.valid_from and rule.valid_through and rule.valid_from > rule.valid_through):
                raise OwnerError("Проверьте параметры повторения и точные даты серии.")
            category = self._category(connection, rule.category)
            self._timing(_spec(category), Times(local_at(date(2026, 1, 5), rule.start),
                local_at(date(2026, 1, 5) + (DAY if rule.end < rule.start else timedelta()), rule.end)))
            values = dict(
                category_id=category.id, weekday_mask=sum(1 << day for day in rule.weekdays),
                start=rule.start, end=rule.end, mode=rule.mode, skip_vacation=rule.skip_vacation,
                trip_policy=rule.trip_policy, valid_from=rule.valid_from,
                valid_through=rule.valid_through, category_defaults=json.dumps(_defaults(category)),
            )
            exists = connection.scalar(select(routines.c.key).where(routines.c.key == rule.key))
            if exists:
                connection.execute(update(routines).where(routines.c.key == rule.key).values(**values))
            else:
                connection.execute(insert(routines).values(key=rule.key, **values))
            return "Серия сохранена; отдельные ручные исключения сохранены.", True, [], set()
        if isinstance(action, CancelRoutine):
            rule = connection.execute(select(routines).where(routines.c.key == action.key)).one_or_none()
            if rule is None:
                raise OwnerError("Серия не найдена.")
            through = action.from_day - DAY
            if rule.valid_through is None or rule.valid_through > through:
                connection.execute(update(routines).where(routines.c.key == action.key)
                                   .values(valid_through=through))
            # Explicit replacements are emitted independently of base rule validity.
            for row in connection.execute(select(exceptions).where(
                exceptions.c.rule_key == action.key, exceptions.c.original_day >= action.from_day,
            )).all():
                self._put_occurrence(connection, (action.key, row.original_day), None)
            return "Серия отменена с указанной даты.", True, [], set()
        if isinstance(action, Vacation):
            if action.start > action.end:
                raise OwnerError("Дата окончания отпуска раньше начала.")
            day = action.start
            while day <= action.end:
                if action.remove:
                    connection.execute(delete(vacations).where(vacations.c.day == day))
                elif connection.scalar(select(vacations.c.day).where(vacations.c.day == day)) is None:
                    connection.execute(insert(vacations).values(day=day))
                day += DAY
            return (f"Отпуск {'снят' if action.remove else 'сохранён'}: "
                    f"{action.start.isoformat()} — {action.end.isoformat()} включительно.", True, [], set())
        if isinstance(action, SaveTrip):
            if action.ref:
                table, row, old_category = self._target(connection, action.ref)
                if table is not trips:
                    raise OwnerError("Укажите идентификатор поездки.")
                category = self._category(connection, action.category) if action.category else old_category
            else:
                category = (self._category(connection, action.category) if action.category
                            else ensure_default_category(connection, trip=True))
            if not category.blocking:
                raise OwnerError("Категория поездки должна блокировать время.")
            period = action.away
            values = dict(category_id=category.id, departure=stored(action.away.start),
                          arrival=stored(action.away.end), cancelled=False)
            if action.ref:
                connection.execute(update(trips).where(trips.c.id == row.id).values(**values))
                ref = action.ref
            else:
                trip_id = connection.execute(insert(trips).values(**values)).inserted_primary_key[0]
                ref = f"t{trip_id}"
            return (f"Поездка {ref}: {_describe(action.away)}.", True, [period], {ref})
        raise OwnerError("Операция не поддерживается.")

    def _evaluate(self, connection, action: Action) -> tuple[str, bool]:
        text, confirmation, _, _ = self._execute(connection, action)
        if confirmation:
            text += " Требуется подтверждение."
        return text, confirmation

    def preview(self, action: Action) -> Preview:
        try:
            with self.engine.connect() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                expected = self._revision(connection)
                text, confirmation = self._evaluate(connection, action)
                # Closing an uncommitted connection rolls back even category creation.
                return Preview(expected, text, confirmation)
        except IntegrityError as error:
            raise OwnerError("Изменение нарушает целостность календаря; проверьте параметры.") from error

    def apply(self, action: Action, *, expected: int, confirmed: bool = False) -> Receipt:
        try:
            with self.engine.connect() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                if self._revision(connection) != expected:
                    raise OwnerError("Календарь изменился; обновите предварительный просмотр.")
                before = self._rows(connection)
                text, confirmation = self._evaluate(connection, action)
                if confirmation and not confirmed:
                    raise OwnerError("Требуется явное подтверждение изменения.")
                after = self._rows(connection)
                before_changed, after_changed = self._diff(before, after)
                if not before_changed and not after_changed:
                    return Receipt(0, text)
                change_id = connection.execute(insert(changes).values(
                    created_at=stored(self.clock()), after_revision=self._revision(connection),
                    before_rows=_encode(before_changed), after_rows=_encode(after_changed), undone=False,
                )).inserted_primary_key[0]
                connection.commit()
                return Receipt(change_id, text)
        except IntegrityError as error:
            raise OwnerError("Изменение нарушает целостность календаря; проверьте параметры.") from error

    def categorize_created_events(self, change_id: int, choice: str) -> Receipt:
        """Categorize the just-created batch without introducing a second undo step."""
        label, synonyms = TELEGRAM_EVENT_CATEGORIES[choice]
        with self.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            latest = connection.execute(select(changes).order_by(changes.c.id.desc()).limit(1)).first()
            if (latest is None or latest.id != change_id or latest.undone
                    or latest.after_revision != self._revision(connection)):
                raise OwnerError("Расписание изменилось. Категорию можно изменить в личном календаре.")
            before, after = _decode(latest.before_rows), _decode(latest.after_rows)
            created = after.get(events.name, [])
            if not created or before.get(events.name):
                raise OwnerError("Выбор категории для этой записи недоступен.")
            names = (f"owner-choice-{choice}", choice, label, *synonyms)
            known = self._catalog(connection)
            category = next((item for name in names for item in known
                             if _normalize(name) in (_normalize(item.key), _normalize(item.name), *item.aliases)), None)
            if category is None:
                # Create missing choices only on explicit selection; never rewrite existing settings.
                target = self._save_category(connection, CategoryDraft(f"owner-choice-{choice}", label))
                after.setdefault(Category.__tablename__, []).append(dict(target._mapping))
                after.setdefault(aliases.name, []).extend(dict(row) for row in connection.execute(
                    select(aliases).where(aliases.c.category_id == target.id)).mappings())
            else:
                target = self._category(connection, category.key)
            if any(row["category_id"] != target.id for row in created):
                connection.execute(update(events).where(events.c.id.in_([row["id"] for row in created]))
                                   .values(category_id=target.id))
                for row in created:
                    row["category_id"] = target.id
                connection.execute(update(changes).where(changes.c.id == change_id).values(
                    after_rows=_encode(after), after_revision=self._revision(connection)))
            return Receipt(change_id, f"Категория: {label}.")

    @staticmethod
    def _diff(before, after):
        left, right = {}, {}
        for table in TABLES:
            name = table.name
            def index(rows):
                return {tuple(row[c.name] for c in table.primary_key): row for row in rows}
            old, new = index(before[name]), index(after[name])
            keys = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
            if keys:
                left[name] = [row for key, row in old.items() if key in keys]
                right[name] = [row for key, row in new.items() if key in keys]
        return left, right

    def undo(self, change_id: int | None = None) -> Receipt:
        with self.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            latest = connection.execute(select(changes).order_by(changes.c.id.desc())).first()
            if (latest is None or latest.undone or change_id is not None and latest.id != change_id
                    or latest.after_revision != self._revision(connection)):
                raise OwnerError("Отмена недоступна: после изменения календарь уже изменился.")
            before, after = _decode(latest.before_rows), _decode(latest.after_rows)
            # Version guard covers external writes and potential new interval conflicts.
            for table in reversed(TABLES):
                old_rows = before.get(table.name, [])
                old_keys = {tuple(row[c.name] for c in table.primary_key) for row in old_rows}
                for row in after.get(table.name, []):
                    if tuple(row[c.name] for c in table.primary_key) not in old_keys:
                        connection.execute(delete(table).where(_where(table, row)))
            for table in TABLES:
                new_rows = after.get(table.name, [])
                new_keys = {tuple(row[c.name] for c in table.primary_key) for row in new_rows}
                for row in before.get(table.name, []):
                    if tuple(row[c.name] for c in table.primary_key) in new_keys:
                        connection.execute(update(table).where(_where(table, row)).values(**row))
                    else:
                        connection.execute(insert(table).values(**row))
            connection.execute(update(changes).where(changes.c.id == latest.id).values(undone=True))
            connection.commit()
            return Receipt(latest.id, "Последнее изменение отменено; независимые записи сохранены.")
