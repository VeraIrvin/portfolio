from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.bot_jobs import SummaryQueue
from app.db import create_db_engine
from app.migration import upgrade_database
from app.sync_notices import SyncNotices, enqueue_notice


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
