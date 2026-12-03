"""Private Drive notifications; transport and delivery share the calendar SQLite file."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Table,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from app.bot_jobs import (
    LEASE,
    MAX_ATTEMPTS,
    RETRY_MAXIMUM,
    RETRY_MINIMUM,
    subscriptions,
)
from app.calendar_store import metadata, stored
from app.db import create_db_engine

notices = Table(
    "drive_notices", metadata,
    Column("key", String, primary_key=True),
    Column("message", String, nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("next_attempt", DateTime, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("state", String, nullable=False),
    CheckConstraint("state IN ('pending', 'sent', 'expired', 'failed')", name="drive_notice_state"),
)
Index("ix_drive_notices_ready", notices.c.state, notices.c.next_attempt)
NOTICE_TTL = timedelta(days=2)


def enqueue_notice(connection: Connection, key: str, message: str, *, now: datetime | None = None) -> None:
    """Use in the same transaction as the outcome; message must be a sanitized aggregate."""
    stamp = stored(now or datetime.now(UTC))
    connection.execute(insert(notices).values(
        key=key, message=message, created_at=stamp, next_attempt=stamp, attempts=0, state="pending",
    ).on_conflict_do_nothing(index_elements=[notices.c.key]))


@dataclass(frozen=True, slots=True)
class Notice:
    key: str
    owner: int
    message: str
    attempts: int


class SyncNotices:
    def __init__(self, path: Path, owner: int) -> None:
        self.engine = create_db_engine(path)
        self.owner = owner

    def close(self) -> None:
        self.engine.dispose()

    def claim(self, now: datetime) -> Notice | None:
        stamp = stored(now)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            subscribed = connection.scalar(select(subscriptions.c.started_at).where(
                subscriptions.c.owner_id == self.owner,
            ))
            if subscribed is None:
                return None
            pending = notices.c.state == "pending"
            lower = max(subscribed, stored(now - NOTICE_TTL))
            connection.execute(update(notices).where(pending, notices.c.created_at < lower).values(state="expired"))
            connection.execute(update(notices).where(
                pending, notices.c.attempts >= MAX_ATTEMPTS, notices.c.next_attempt <= stamp,
            ).values(state="failed"))
            row = connection.execute(select(notices).where(
                pending, notices.c.next_attempt <= stamp, notices.c.attempts < MAX_ATTEMPTS,
            ).order_by(notices.c.created_at, notices.c.key).limit(1)).one_or_none()
            if row is None:
                return None
            attempts = row.attempts + 1
            connection.execute(update(notices).where(notices.c.key == row.key).values(
                attempts=attempts, next_attempt=stored(now + LEASE),
            ))
            return Notice(row.key, self.owner, row.message, attempts)

    def finish(
        self, notice: Notice, now: datetime, *, delivered: bool,
        retry_after: timedelta | None = None, permanent: bool = False,
    ) -> None:
        if notice.owner != self.owner:
            raise ValueError("Notice owner changed")
        if delivered or permanent or notice.attempts >= MAX_ATTEMPTS:
            values = {"state": "sent" if delivered else "failed"}
        else:
            backoff = min(RETRY_MINIMUM * 2 ** (notice.attempts - 1), RETRY_MAXIMUM)
            values = {"next_attempt": stored(now + max(backoff, retry_after or timedelta()))}
        with self.engine.begin() as connection:
            connection.execute(update(notices).where(
                notices.c.key == notice.key, notices.c.attempts == notice.attempts,
                notices.c.state == "pending",
            ).values(values))
