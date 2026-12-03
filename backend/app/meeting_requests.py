"""Private meeting requests; pending/counter proposals never reserve calendar time."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from app.calendar_domain import (
    MOSCOW,
    CategorySpec,
    Span,
    event_timing,
    local_at,
    private_events,
    publication_window,
)
from app.calendar_store import (
    events,
    metadata,
    read_calendar,
    read_settings,
    stored,
    timing_values,
)
from app.db import Category
from app.sync_notices import enqueue_notice
from app.work_calendar import WorkCalendar

requests = Table(
    "meeting_requests", metadata,
    Column("id", Integer, primary_key=True),
    Column("key", String(36), nullable=False, unique=True),
    Column("content_digest", String(64), nullable=False),
    Column("name", String(100), nullable=False),
    Column("telegram_username", String(32), nullable=False),
    Column("comment", Text, nullable=False),
    Column("start", DateTime, nullable=False),
    Column("end", DateTime, nullable=False),
    Column("counter_start", DateTime),
    Column("counter_end", DateTime),
    Column("status", String, nullable=False),
    Column("version", Integer, nullable=False),
    Column("event_id", ForeignKey("events.id", ondelete="SET NULL")),
    Column("created_at", DateTime, nullable=False),
    Column("updated_at", DateTime, nullable=False),
    CheckConstraint("start < end", name="meeting_request_range"),
    CheckConstraint(
        "(counter_start IS NULL AND counter_end IS NULL) OR "
        "(counter_start IS NOT NULL AND counter_end IS NOT NULL AND counter_start < counter_end)",
        name="meeting_counter_range",
    ),
    CheckConstraint("status IN ('pending', 'accepted', 'declined', 'counterproposed')",
                    name="meeting_request_status"),
    CheckConstraint("version >= 1", name="meeting_request_version"),
)
Index("ix_meeting_requests_open", requests.c.status, requests.c.id)


class MeetingError(Exception):
    def __init__(self, code: str, message: str = "Не удалось обработать заявку.") -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class MeetingRequest:
    id: int
    name: str
    telegram_username: str
    comment: str
    start: datetime
    end: datetime
    status: str
    version: int
    conflict: bool


def _text(value: str, limit: int, *, multiline: bool = False) -> str:
    if not isinstance(value, str) or any(
        unicodedata.category(char).startswith("C") and not (multiline and char in "\n\t\r")
        for char in value
    ):
        raise MeetingError("invalid", "Проверьте текстовые поля заявки.")
    result = value.strip() if multiline else " ".join(value.split())
    if len(result) > limit:
        raise MeetingError("invalid", "Текст заявки слишком длинный.")
    return result


def _local(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC).astimezone(MOSCOW)


class MeetingRequests:
    def __init__(
        self, engine: Engine, holidays: WorkCalendar, *, min_minutes: int = 5,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if type(min_minutes) is not int or not 1 <= min_minutes <= 960:
            raise ValueError("Meeting minimum must be between 1 and 960 minutes")
        self.engine = engine
        self.holidays = holidays
        self.min_minutes = min_minutes
        self.clock = clock

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[Connection]:
        try:
            with self.engine.connect() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection
                if write:
                    connection.commit()
        except SQLAlchemyError:
            raise MeetingError("unavailable", "Календарь временно недоступен.") from None

    def _range(self, day: date, start: time, end: time, next_day: bool) -> Span:
        if (type(day) is not date or type(start) is not time or type(end) is not time
                or type(next_day) is not bool or start.tzinfo is not None or end.tzinfo is not None
                or start.second or start.microsecond or end.second or end.microsecond):
            raise MeetingError("invalid", "Укажите дату и точное время с точностью до минуты.")
        try:
            span = Span(local_at(day, start), local_at(day + timedelta(days=int(next_day)), end))
        except (ValueError, OverflowError):
            raise MeetingError("invalid", "Проверьте начало и конец встречи.") from None
        return span

    def _shape(self, span: Span) -> None:
        start, end = span.start.astimezone(MOSCOW), span.end.astimezone(MOSCOW)
        try:
            awake_day = start.date() - timedelta(days=int(start.time() < time(1)))
            awake_start = local_at(awake_day, time(9))
            awake_end = local_at(awake_day + timedelta(days=1), time(1))
        except OverflowError:
            raise MeetingError("invalid", "Дата вне допустимого диапазона.") from None
        if (start.second or start.microsecond or end.second or end.microsecond
                or span.end - span.start < timedelta(minutes=self.min_minutes)
                or span.start < awake_start or span.end > awake_end):
            raise MeetingError("invalid", "Встреча должна быть в диапазоне 09:00–01:00 и не короче минимума.")

    def _published_range(self, connection: Connection, span: Span, now: datetime) -> None:
        state = read_settings(connection)
        if state is None or not state.published:
            raise MeetingError("unavailable", "Календарь пока недоступен.")
        allowed = publication_window(now)
        if span.start < allowed.start or span.end > allowed.end:
            raise MeetingError("invalid", "Время в прошлом или за пределами опубликованного календаря.")

    def _busy(self, connection: Connection, span: Span, *, exclude: int | None = None) -> bool:
        try:
            return any(
                event.category.blocking and event.ref != f"e{exclude}"
                and event.timing.busy.overlaps(span)
                for event in private_events(read_calendar(connection, span), span, self.holidays)
            )
        except (ValueError, KeyError, OverflowError):
            raise MeetingError("unavailable", "Не удалось проверить доступность календаря.") from None

    def submit(
        self, key: UUID, *, name: str, telegram_username: str, date: date,
        start_time: time, end_time: time, next_day: bool = False, comment: str = "",
    ) -> bool:
        if not isinstance(key, UUID):
            raise MeetingError("invalid", "Некорректный ключ заявки.")
        name = _text(name, 100)
        username = _text(telegram_username, 33).removeprefix("@").lower()
        comment = _text(comment, 2000, multiline=True)
        if not name or not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", username):
            raise MeetingError("invalid", "Укажите имя и корректный Telegram username.")
        span = self._range(date, start_time, end_time, next_day)
        digest = hashlib.sha256(json.dumps(
            [name, username, comment, span.start.isoformat(), span.end.isoformat()],
            ensure_ascii=False, separators=(",", ":"),
        ).encode()).hexdigest()
        with self._transaction(write=True) as connection:
            previous = connection.execute(select(requests).where(requests.c.key == str(key))).first()
            if previous is not None:
                if previous.content_digest != digest:
                    raise MeetingError("conflict", "Этот ключ уже использован для другой заявки.")
                return False
            self._shape(span)
            now = self.clock()
            self._published_range(connection, span, now)
            if self._busy(connection, span):
                raise MeetingError("conflict", "Выбранное время уже занято.")
            request_id = connection.execute(insert(requests).values(
                key=str(key), content_digest=digest, name=name, telegram_username=username,
                comment=comment, start=stored(span.start), end=stored(span.end),
                status="pending", version=1, created_at=stored(now), updated_at=stored(now),
            )).inserted_primary_key[0]
            enqueue_notice(connection, f"meeting-request:{request_id}",
                           f"Новая заявка на встречу. Открыть: /requests {request_id}", now=now)
        return True

    @staticmethod
    def _row(connection: Connection, request_id: int):
        if type(request_id) is not int or request_id < 1:
            raise MeetingError("not_found", "Заявка не найдена.")
        row = connection.execute(select(requests).where(requests.c.id == request_id)).first()
        if row is None:
            raise MeetingError("not_found", "Заявка не найдена.")
        return row

    def _request(self, connection: Connection, row) -> MeetingRequest:
        start = _local(row.counter_start if row.counter_start is not None else row.start)
        end = _local(row.counter_end if row.counter_end is not None else row.end)
        conflict = self._busy(connection, Span(start, end), exclude=row.event_id)
        return MeetingRequest(row.id, row.name, row.telegram_username, row.comment,
                              start, end, row.status, row.version, conflict)

    def list_open(self, page: int = 0) -> list[MeetingRequest]:
        if type(page) is not int or page < 0:
            raise MeetingError("invalid", "Некорректная страница заявок.")
        with self._transaction() as connection:
            rows = connection.execute(select(requests).where(
                requests.c.status.in_(("pending", "counterproposed")),
            ).order_by(requests.c.id).limit(10).offset(page * 10))
            return [self._request(connection, row) for row in rows]

    def get(self, id: int) -> MeetingRequest:
        with self._transaction() as connection:
            return self._request(connection, self._row(connection, id))

    def _meeting_category(self, connection: Connection):
        row = connection.execute(select(Category).where(Category.slug == "meeting")).first()
        if row is None:
            category_id = connection.execute(insert(Category).values(
                slug="meeting", name="Встреча", public_color="#C6CBD3", blocking=True,
                duration=None, before=0, after=0,
            )).inserted_primary_key[0]
            row = connection.execute(select(Category).where(Category.id == category_id)).one()
        if not row.blocking or row.before is None or row.after is None:
            raise MeetingError("unavailable", "Проверьте блокировку и буферы категории meeting.")
        return row

    def decide(
        self, id: int, action: str, *, expected: int, counter: Span | None = None,
    ) -> MeetingRequest:
        if (action not in ("accept", "decline", "counter") or type(expected) is not int
                or expected < 1 or (action == "counter") != (counter is not None)
                or counter is not None and not isinstance(counter, Span)):
            raise MeetingError("invalid", "Некорректное действие с заявкой.")
        with self._transaction(write=True) as connection:
            row = self._row(connection, id)
            if (row.status == "accepted" and action == "accept"
                    and expected in (row.version, row.version - 1)):
                return self._request(connection, row)
            if row.version != expected:
                raise MeetingError("stale", "Заявка уже изменилась; откройте её заново.")
            if row.status not in ("pending", "counterproposed"):
                raise MeetingError("stale", "Заявка уже обработана.")
            now = self.clock()
            values = dict(version=row.version + 1, updated_at=stored(now))
            if action == "decline":
                values["status"] = "declined"
            else:
                span = counter if counter is not None else Span(
                    _local(row.counter_start if row.counter_start is not None else row.start),
                    _local(row.counter_end if row.counter_end is not None else row.end),
                )
                self._shape(span)
                self._published_range(connection, span, now)
                if action == "counter":
                    if self._busy(connection, span):
                        raise MeetingError("conflict", "Предлагаемое время уже занято.")
                    values.update(status="counterproposed", counter_start=stored(span.start),
                                  counter_end=stored(span.end))
                else:
                    category = self._meeting_category(connection)
                    timing = event_timing(CategorySpec(
                        category.public_color, category.blocking, category.duration,
                        category.before, category.after,
                    ), span.start, end=span.end)
                    if self._busy(connection, timing.busy):
                        raise MeetingError("conflict", "Время уже занято; предложите другой интервал.")
                    event_id = connection.execute(insert(events).values(
                        category_id=category.id, title="Встреча", cancelled=False,
                        timing_mask=0, **timing_values(timing),
                    )).inserted_primary_key[0]
                    values.update(status="accepted", event_id=event_id)
            connection.execute(update(requests).where(requests.c.id == id).values(**values))
            return self._request(connection, self._row(connection, id))
