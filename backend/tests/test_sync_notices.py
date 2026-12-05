from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from app.bot_jobs import SummaryQueue
from app.db import create_db_engine
from app.migration import upgrade_database
from app.planner_reconcile import _queue, pending
from app.sync_notices import (
    SyncNotices,
    activate_review,
    enqueue_notice,
    notices,
    release_review,
)


def test_drive_notice_is_durable_deduplicated_and_only_reaches_active_owner(tmp_path: Path) -> None:
    path = tmp_path / "sample.sqlite3"
    upgrade_database(path)
    now = datetime(2027, 1, 5, 15, tzinfo=UTC)
    engine = create_db_engine(path)
    bot = SummaryQueue(path, 42, timedelta(hours=2))
    owner = SyncNotices(path, 42)
    stranger = SyncNotices(path, 99)
    try:
        with engine.begin() as connection:
            enqueue_notice(connection, "old", "Synthetic old notification", now=now)
        assert owner.claim(now) is None  # not subscribed
        bot.subscribe(now + timedelta(seconds=1))
        now += timedelta(minutes=1)
        with engine.begin() as connection:
            enqueue_notice(connection, "version:1", "Synthetic parser finished", now=now)
            enqueue_notice(connection, "version:1", "Synthetic duplicate", now=now)
        assert stranger.claim(now) is None
        first = owner.claim(now)
        assert first is not None
        assert (first.owner, first.message, first.attempts) == (42, "Synthetic parser finished", 1)
        owner.finish(first, now, delivered=False, retry_after=timedelta(seconds=80))
    finally:
        owner.close()
        stranger.close()
        bot.close()
        engine.dispose()

    reopened = SyncNotices(path, 42)
    try:
        assert reopened.claim(now + timedelta(seconds=79)) is None
        retry = reopened.claim(now + timedelta(seconds=80))
        assert retry is not None and retry.attempts == 2
        assert reopened.claim(now + timedelta(seconds=81)) is None  # leased by this delivery
        reopened.finish(retry, now + timedelta(seconds=80), delivered=True)
        assert reopened.claim(now + timedelta(hours=1)) is None
    finally:
        reopened.close()


@pytest.fixture
def review_queue(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    upgrade_database(path)
    now = datetime(2098, 6, 10, 8, tzinfo=UTC)
    engine = create_db_engine(path)
    subscription = SummaryQueue(path, 42, timedelta(hours=2))
    subscription.subscribe(now)
    queue = SyncNotices(path, 42)

    def imported(day="2098-06-11", *, enqueue=True, **facts):
        with engine.begin() as connection:
            _queue(connection, "planner", "review", {
                "date": day, "reason": "unresolved_native_note", **facts,
            })
            item = connection.scalar(select(pending.c.id).order_by(pending.c.id.desc()).limit(1))
            if enqueue:
                enqueue_notice(connection, f"planner-review:{item}:{item}", "Synthetic review", now=now)
            return item

    try:
        yield path, engine, queue, now, imported
    finally:
        queue.close()
        subscription.close()
        engine.dispose()


def test_active_review_survives_restart_and_separate_import_without_blocking_other_notices(review_queue):
    path, engine, queue, now, imported = review_queue
    first = imported()
    notice = queue.claim(now)
    assert notice.review_item == first
    queue.finish(notice, now, delivered=True)
    queue.close()
    second = imported("2098-06-12")  # a later import cannot bypass the active card
    reopened = SyncNotices(path, 42)
    try:
        with engine.begin() as connection:
            for key in ("meeting-request:7", "sync-accepted:synthetic", "system:synthetic"):
                enqueue_notice(connection, key, "Synthetic unrelated notice", now=now)
        received = set()
        for _ in range(3):
            unrelated = reopened.claim(now)
            assert unrelated.review_item is None
            received.add(unrelated.key)
            reopened.finish(unrelated, now, delivered=True)
        assert received == {"meeting-request:7", "sync-accepted:synthetic", "system:synthetic"}
        assert reopened.claim(now + timedelta(minutes=5)) is None
        # Deferring an unrelated card must not unlock the actual active card.
        release_review(path, second)
        assert reopened.claim(now) is None
        release_review(path, first)
        next_notice = reopened.claim(now)
        assert next_notice.review_item == second
        reopened.finish(next_notice, now, delivered=True)
        release_review(path, second)
        assert reopened.claim(now + timedelta(minutes=1)) is None
        with engine.connect() as connection:
            assert connection.scalar(select(pending.c.state).where(pending.c.id == first)) == "pending"
    finally:
        reopened.close()


@pytest.mark.parametrize("state", ["approved", "superseded"])
def test_resolved_or_superseded_active_card_releases_next_review(review_queue, state):
    _, engine, queue, now, imported = review_queue
    first, second = imported(), imported("2098-06-12")
    notice = queue.claim(now)
    queue.finish(notice, now, delivered=True)
    with engine.begin() as connection:
        connection.execute(update(pending).where(pending.c.id == first).values(state=state))
    assert queue.claim(now).review_item == second


def test_passed_active_event_does_not_block_upcoming_card(review_queue):
    _, _, queue, now, imported = review_queue
    first, second = imported("2098-06-10", start="2098-06-10T12:00:00+03:00"), imported("2098-06-12")
    notice = queue.claim(now)
    assert notice.review_item == first
    queue.finish(notice, now, delivered=True)
    assert queue.claim(now + timedelta(hours=2)).review_item == second


def test_legacy_batch_expands_once_and_deduplicates_single_card_notices(review_queue):
    path, engine, queue, now, imported = review_queue
    first = imported(enqueue=False)
    second = imported("2098-06-12")
    third = imported("2098-06-13", enqueue=False)
    with engine.begin() as connection:
        enqueue_notice(connection, f"planner-review:{first}:{third}", "Synthetic legacy batch", now=now)
    for item in (first, second, third):
        notice = queue.claim(now)
        assert notice.key == f"planner-review:{item}:{item}" and notice.review_item == item
        queue.finish(notice, now, delivered=True)
        assert queue.claim(now) is None
        release_review(path, item)
    assert queue.claim(now) is None
    with engine.connect() as connection:
        assert connection.scalar(select(notices.c.state).where(
            notices.c.key == f"planner-review:{first}:{third}",
        )) == "sent"


def test_review_lease_and_retry_backoff_hold_lane_but_permanent_failure_releases_it(review_queue):
    _, engine, queue, now, imported = review_queue
    first, second = imported(), imported("2098-06-12")
    notice = queue.claim(now)
    assert notice.review_item == first
    assert queue.claim(now) is None
    queue.finish(notice, now, delivered=False, retry_after=timedelta(seconds=80))
    assert queue.claim(now + timedelta(seconds=79)) is None
    with engine.begin() as connection:
        enqueue_notice(connection, "meeting-request:8", "Synthetic request", now=now)
    unrelated = queue.claim(now)
    assert unrelated.key == "meeting-request:8"
    queue.finish(unrelated, now, delivered=True)
    retry = queue.claim(now + timedelta(seconds=80))
    assert retry.review_item == first and retry.attempts == 2
    queue.finish(retry, now, delivered=False, permanent=True)
    assert queue.claim(now).review_item == second


def test_resolved_leased_review_does_not_block_queue_during_backoff(review_queue):
    _, engine, queue, now, imported = review_queue
    first, second = imported(), imported("2098-06-12")
    notice = queue.claim(now)
    queue.finish(notice, now, delivered=False, retry_after=timedelta(minutes=5))
    with engine.begin() as connection:
        connection.execute(update(pending).where(pending.c.id == first).values(state="superseded"))
    assert queue.claim(now).review_item == second


def test_manually_opened_review_consumes_push_and_replaces_active_card(review_queue):
    path, engine, queue, now, imported = review_queue
    first, second, third = imported(), imported("2098-06-12"), imported("2098-06-13")
    notice = queue.claim(now)
    queue.finish(notice, now, delivered=True)
    activate_review(path, second, now=now)
    with engine.begin() as connection:
        release_review(connection, first)
    assert queue.claim(now) is None
    release_review(path, second)
    assert queue.claim(now).review_item == third


def test_waiting_actionable_reviews_do_not_expire_behind_active_card(review_queue):
    path, _, queue, now, imported = review_queue
    first, second = imported("2098-06-20"), imported("2098-06-21")
    notice = queue.claim(now)
    assert notice.review_item == first
    queue.finish(notice, now, delivered=True)
    later = now + timedelta(days=3)
    assert queue.claim(later) is None
    release_review(path, first)
    assert queue.claim(later).review_item == second
