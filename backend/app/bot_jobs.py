"""Durable private summaries. This module never calls Telegram or logs payloads."""

from asyncio import to_thread
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Integer,
    String,
    Table,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert

from app.calendar_domain import DAY, MOSCOW, Span, local_at
from app.calendar_store import metadata, stored
from app.db import create_db_engine
from app.owner_types import OwnerEntry
from app.work_calendar import WorkCalendar

subscriptions = Table(
    "owner_bot_subscription", metadata,
    Column("id", Integer, primary_key=True),
    Column("owner_id", Integer, nullable=False),
    Column("started_at", DateTime, nullable=False),
    CheckConstraint("id = 1", name="owner_bot_single_subscription"),
)
jobs = Table(
    "scheduled_jobs", metadata,
    Column("owner_id", Integer, primary_key=True),
    Column("kind", String, primary_key=True),
    Column("local_day", Date, primary_key=True),
    Column("due_at", DateTime, nullable=False),
    Column("expires_at", DateTime, nullable=False),
    Column("next_attempt", DateTime, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("state", String, nullable=False),
    CheckConstraint("kind IN ('today', 'tomorrow')", name="summary_kind"),
    CheckConstraint("state IN ('pending', 'sent', 'expired', 'failed')", name="summary_state"),
)

MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=2)
RETRY_MINIMUM = timedelta(seconds=30)
RETRY_MAXIMUM = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class SummaryJob:
    owner: int
    kind: str
    day: date
    attempts: int

    @property
    def window(self) -> Span:
        return Span(local_at(self.day), local_at(self.day + DAY))


def periods(now: datetime, catch_up: timedelta) -> Iterable[tuple[str, date, datetime]]:
    today = now.astimezone(MOSCOW).date()
    for scheduled_day in (today - DAY, today):
        for kind, hour, day in (("today", 10, scheduled_day), ("tomorrow", 22, scheduled_day + DAY)):
            due = local_at(scheduled_day, time(hour)).astimezone(UTC)
            if due <= now < due + catch_up:
                yield kind, day, due


class SummaryQueue:
    def __init__(self, path: Path, owner: int, catch_up: timedelta) -> None:
        self.engine = create_db_engine(path)
        self.owner = owner
        self.catch_up = catch_up

    def close(self) -> None:
        self.engine.dispose()

    def subscribe(self, now: datetime) -> None:
        proposed = insert(subscriptions).values(id=1, owner_id=self.owner, started_at=stored(now))
        with self.engine.begin() as connection:
            connection.execute(proposed.on_conflict_do_update(
                index_elements=[subscriptions.c.id],
                set_={"owner_id": self.owner, "started_at": stored(now)},
                where=subscriptions.c.owner_id != self.owner,
            ))

    def claim(self, now: datetime) -> SummaryJob | None:
        timestamp = stored(now)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            subscription = connection.execute(select(subscriptions).where(
                subscriptions.c.owner_id == self.owner,
            )).one_or_none()
            if subscription is None:
                return None
            for kind, day, due in periods(now, self.catch_up):
                if stored(due) >= subscription.started_at:
                    connection.execute(insert(jobs).values(
                        owner_id=self.owner, kind=kind, local_day=day,
                        due_at=stored(due), expires_at=stored(due + self.catch_up),
                        next_attempt=timestamp, attempts=0, state="pending",
                    ).on_conflict_do_nothing())
            pending = (jobs.c.owner_id == self.owner, jobs.c.state == "pending")
            connection.execute(update(jobs).where(
                *pending, jobs.c.expires_at <= timestamp,
            ).values(state="expired"))
            connection.execute(update(jobs).where(
                *pending, jobs.c.attempts >= MAX_ATTEMPTS, jobs.c.next_attempt <= timestamp,
            ).values(state="failed"))
            row = connection.execute(select(jobs).where(
                *pending, jobs.c.next_attempt <= timestamp, jobs.c.attempts < MAX_ATTEMPTS,
            ).order_by(jobs.c.due_at).limit(1)).one_or_none()
            if row is None:
                return None
            job = SummaryJob(self.owner, row.kind, row.local_day, row.attempts + 1)
            connection.execute(update(jobs).where(*self._key(job)).values(
                attempts=job.attempts, next_attempt=stored(now + LEASE),
            ))
            return job

    def finish(
        self, job: SummaryJob, now: datetime, *, delivered: bool,
        retry_after: timedelta | None = None, permanent: bool = False,
    ) -> None:
        if job.owner != self.owner:
            raise ValueError("Summary owner changed")
        if delivered or permanent or job.attempts >= MAX_ATTEMPTS:
            values = {"state": "sent" if delivered else "failed"}
        else:
            backoff = min(RETRY_MINIMUM * 2 ** (job.attempts - 1), RETRY_MAXIMUM)
            values = {"next_attempt": stored(now + max(backoff, retry_after or timedelta()))}
        with self.engine.begin() as connection:
            connection.execute(update(jobs).where(
                *self._key(job), jobs.c.attempts == job.attempts, jobs.c.state == "pending",
            ).values(values))

    @staticmethod
    def _key(job: SummaryJob) -> tuple:
        return (jobs.c.owner_id == job.owner, jobs.c.kind == job.kind, jobs.c.local_day == job.day)


class DeliveryFailure(Exception):
    def __init__(self, *, retry_after: timedelta | None = None, permanent: bool = False) -> None:
        super().__init__("Summary delivery failed")
        self.retry_after = retry_after
        self.permanent = permanent


def _time_span(span: Span, on: date) -> str:
    def timestamp(value: datetime) -> str:
        value = value.astimezone(MOSCOW)
        return value.strftime("%H:%M" if value.date() == on else "%d.%m %H:%M")

    return f"{timestamp(span.start)}–{timestamp(span.end)}"


def format_summary(
    job: SummaryJob, events: list[OwnerEntry], work_calendar: WorkCalendar, now: datetime,
) -> str:
    day = job.day
    offset = (day - now.astimezone(MOSCOW).date()).days
    heading = "Сегодня, " if offset == 0 else "Завтра, " if offset == 1 else "Расписание на "
    lines = [f"{heading}{day:%d.%m.%Y} · Москва"]
    if day.year not in work_calendar.years:
        lines.append(f"⚠ Производственный календарь на {day.year} год не подтверждён.")
    if not events:
        lines.append("В расписании ничего не записано.")
    used = sum(len(line.encode("utf-16-le")) // 2 + 1 for line in lines)
    for i, entry in enumerate(events):
        line = f"• {_time_span(entry.timing.event, day)} — {' '.join(entry.title.split())}"
        if entry.timing.event != entry.timing.busy:
            line += f" (занято {_time_span(entry.timing.busy, day)})"
        if not entry.blocking:
            line += " (не блокирует)"
        used += len(line.encode("utf-16-le")) // 2 + 1
        if used > 3_900:
            command = "/today" if offset == 0 else "/week"
            lines.append(f"Ещё событий: {len(events) - i}. Полный список: {command}.")
            break
        lines.append(line)
    return "\n".join(lines)


async def deliver(
    queue: SummaryQueue, job: SummaryJob, text: str,
    send: Callable[[int, str], Awaitable[None]], clock: Callable[[], datetime],
) -> None:
    try:
        await send(job.owner, text)
    except DeliveryFailure as exc:
        await to_thread(
            queue.finish, job, clock(), delivered=False,
            retry_after=exc.retry_after, permanent=exc.permanent,
        )
    else:
        await to_thread(queue.finish, job, clock(), delivered=True)
