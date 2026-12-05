import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path

from app.bot_jobs import (
    DeliveryFailure,
    SummaryJob,
    SummaryQueue,
    deliver,
    format_summary,
)
from app.calendar_domain import EventTiming, Span
from app.migration import upgrade_database
from app.owner_types import OwnerEntry
from app.work_calendar import load_work_calendar


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value + "+03:00")


def test_due_windows_and_delivery_survive_restart(tmp_path: Path) -> None:
    database = tmp_path / "bot.sqlite3"
    upgrade_database(database)
    queue = SummaryQueue(database, 42, timedelta(hours=2))
    due = instant("2027-01-11T10:00")
    assert queue.claim(due) is None  # not subscribed
    queue.subscribe(due - timedelta(days=1))
    assert queue.claim(due - timedelta(seconds=1)) is None
    job = queue.claim(due)
    assert job is not None
    assert (job.kind, job.day, job.attempts) == ("today", date(2027, 1, 11), 1)
    queue.finish(job, due, delivered=True)
    queue.close()

    reopened = SummaryQueue(database, 42, timedelta(hours=2))
    try:
        reopened.subscribe(due + timedelta(minutes=5))  # repeated /start doesn't reset state
        assert reopened.claim(due + timedelta(minutes=6)) is None
        evening = instant("2027-01-11T22:00")
        assert reopened.claim(evening - timedelta(seconds=1)) is None
        job = reopened.claim(evening + timedelta(minutes=25))
        assert job is not None
        assert (job.kind, job.day) == ("tomorrow", date(2027, 1, 12))
        reopened.finish(job, evening, delivered=True)
        assert reopened.claim(instant("2027-01-12T12:00")) is None  # catch-up boundary is exclusive
    finally:
        reopened.close()


def test_transient_failure_retries_after_provider_delay_and_deduplicates(tmp_path: Path) -> None:
    database = tmp_path / "bot.sqlite3"
    upgrade_database(database)
    now = instant("2027-02-02T10:00")
    queue = SummaryQueue(database, 42, timedelta(hours=2))
    sent = []

    async def transport(owner, text):
        sent.append((owner, text))
        if len(sent) == 1:
            raise DeliveryFailure(retry_after=timedelta(seconds=80))

    try:
        queue.subscribe(now - timedelta(days=1))
        job = queue.claim(now)
        assert job is not None
        asyncio.run(deliver(queue, job, "Синтетическая сводка", transport, lambda: now))
        assert queue.claim(now + timedelta(seconds=79)) is None
        retry = queue.claim(now + timedelta(seconds=80))
        assert retry is not None and retry.attempts == 2
        assert queue.claim(now + timedelta(seconds=81)) is None  # claimed lease
        asyncio.run(deliver(queue, retry, "Синтетическая сводка", transport, lambda: now))
        assert queue.claim(now + timedelta(minutes=10)) is None
        assert sent == [(42, "Синтетическая сводка")] * 2
    finally:
        queue.close()


def test_reconfigure_owner_does_not_send_old_jobs_to_a_new_account(tmp_path: Path) -> None:
    database = tmp_path / "bot.sqlite3"
    upgrade_database(database)
    old = SummaryQueue(database, 42, timedelta(hours=2))
    new = SummaryQueue(database, 43, timedelta(hours=2))
    due = instant("2027-03-05T22:00")
    try:
        old.subscribe(due - timedelta(hours=1))
        assert old.claim(due) is not None
        assert new.claim(due) is None
        new.subscribe(due + timedelta(minutes=1))
        assert new.claim(due + timedelta(minutes=2)) is None
        assert old.claim(due + timedelta(minutes=20)) is None
        due = instant("2027-03-06T10:00")
        assert new.claim(due) == SummaryJob(43, "today", date(2027, 3, 6), 1)
    finally:
        old.close()
        new.close()


def test_summary_reports_only_actual_time_without_echoing_markup_parser() -> None:
    job = SummaryJob(42, "tomorrow", date(2028, 2, 29), 1)
    event = Span(instant("2028-02-29T23:15"), instant("2028-02-29T23:55"))
    busy = Span(instant("2028-02-29T22:55"), instant("2028-03-01T00:15"))
    entry = OwnerEntry("e99", "<Синтетика> & пример", EventTiming(event, busy), "sample")
    work_calendar = load_work_calendar()
    text = format_summary(job, [entry], work_calendar, instant("2028-02-28T22:00"))
    assert text.startswith("Завтра, ")
    assert "29.02.2028" in text and "2028 год не подтверждён" in text
    assert "23:15–23:55 — <Синтетика> & пример" in text
    assert "22:55" not in text and "00:15" not in text
    assert "e99" not in text
    caught_up = format_summary(job, [entry], work_calendar, instant("2028-02-29T00:01"))
    assert caught_up.startswith("Сегодня, ")
