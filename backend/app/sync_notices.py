"""Private Drive notifications; transport and delivery share the calendar SQLite file."""

import re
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
from app.calendar_domain import MOSCOW
from app.calendar_store import metadata, stored
from app.db import create_db_engine
from app.planner_reconcile import _catalog
from app.planner_reconcile import pending as planner_pending
from app.planner_review import _card, _upcoming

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
REVIEW_KEY = re.compile(r"planner-review:([1-9][0-9]{0,18}):([1-9][0-9]{0,18})")
ACTIVE_PREFIX = "planner-active:"


def release_review(database: Connection | Path, item: int) -> None:
    """Release a deferred card without resolving it or re-enqueuing its delivered notice."""
    if isinstance(database, Connection):
        database.execute(update(notices).where(
            notices.c.key == f"{ACTIVE_PREFIX}{item}", notices.c.state == "sent",
        ).values(state="expired"))
        return
    engine = create_db_engine(database)
    try:
        with engine.begin() as connection:
            release_review(connection, item)
    finally:
        engine.dispose()


def activate_review(database: Connection | Path, item: int, *, now: datetime | None = None) -> None:
    """Make a manually shown card the sole active review and consume its queued push."""
    if not isinstance(database, Connection):
        engine = create_db_engine(database)
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                activate_review(connection, item, now=now)
        finally:
            engine.dispose()
        return
    _expand_legacy(database)
    database.execute(update(notices).where(
        notices.c.key.like(f"{ACTIVE_PREFIX}%"), notices.c.state == "sent",
    ).values(state="expired"))
    database.execute(update(notices).where(
        notices.c.key == f"planner-review:{item}:{item}", notices.c.state == "pending",
    ).values(state="sent"))
    stamp = stored(now or datetime.now(UTC))
    database.execute(insert(notices).values(
        key=f"{ACTIVE_PREFIX}{item}", message="", created_at=stamp,
        next_attempt=stamp, attempts=0, state="sent",
    ).on_conflict_do_update(index_elements=[notices.c.key], set_={"state": "sent"}))


def _actionable(connection: Connection, item: int, now: datetime) -> bool:
    row = connection.execute(select(planner_pending).where(
        planner_pending.c.id == item, planner_pending.c.state == "pending",
    )).one_or_none()
    if row is None:
        return False
    categories, catalog = _catalog(connection)
    card = _card(connection, row, categories, catalog)
    return _upcoming(card, now.astimezone(MOSCOW)) and (
        card.section == "ready" or (
            card.section == "clarify" and card.can_edit
            and (card.start is not None or card.title is not None or card.has_visible_note)
        )
    )


def _expand_legacy(connection: Connection) -> None:
    """Turn old batch notices into deduplicated single-card work exactly once."""
    for row in connection.execute(select(notices).where(
        notices.c.state == "pending", notices.c.key.like("planner-review:%"),
    )).all():
        match = REVIEW_KEY.fullmatch(row.key)
        if match is None or match[1] == match[2]:
            continue
        first, last = map(int, match.groups())
        for item in connection.scalars(select(planner_pending.c.id).where(
            planner_pending.c.id >= first, planner_pending.c.id <= last,
            planner_pending.c.state == "pending",
        ).order_by(planner_pending.c.id)):
            connection.execute(insert(notices).values(
                key=f"planner-review:{item}:{item}", message=row.message,
                created_at=row.created_at, next_attempt=row.next_attempt,
                attempts=row.attempts, state="pending",
            ).on_conflict_do_nothing(index_elements=[notices.c.key]))
        connection.execute(update(notices).where(notices.c.key == row.key).values(state="sent"))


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
    review_item: int | None = None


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
            _expand_legacy(connection)
            pending = notices.c.state == "pending"
            connection.execute(update(notices).where(
                pending,
                (notices.c.created_at < subscribed)
                | ((notices.c.created_at < stored(now - NOTICE_TTL))
                   & ~notices.c.key.like("planner-review:%")),
            ).values(state="expired"))
            connection.execute(update(notices).where(
                pending, notices.c.attempts >= MAX_ATTEMPTS, notices.c.next_attempt <= stamp,
            ).values(state="failed"))
            review_blocked = False
            for key in connection.scalars(select(notices.c.key).where(
                notices.c.key.like(f"{ACTIVE_PREFIX}%"), notices.c.state == "sent",
            )).all():
                if _actionable(connection, int(key[len(ACTIVE_PREFIX):]), now):
                    review_blocked = True
                else:
                    connection.execute(update(notices).where(notices.c.key == key).values(state="expired"))
            # A leased delivery or a retry in backoff owns the review lane as well.
            for key in connection.scalars(select(notices.c.key).where(
                pending, notices.c.key.like("planner-review:%"),
                notices.c.attempts > 0, notices.c.next_attempt > stamp,
            )).all():
                match = REVIEW_KEY.fullmatch(key)
                if match and _actionable(connection, int(match[1]), now):
                    review_blocked = True
                else:
                    connection.execute(update(notices).where(notices.c.key == key).values(state="expired"))
            rows = connection.execute(select(notices).where(
                pending, notices.c.next_attempt <= stamp, notices.c.attempts < MAX_ATTEMPTS,
            ).order_by(notices.c.attempts.desc(), notices.c.created_at, notices.c.key))
            for row in rows:
                match = REVIEW_KEY.fullmatch(row.key)
                item = int(match[1]) if match else None
                if item is not None:
                    if review_blocked:
                        continue
                    if not _actionable(connection, item, now):
                        connection.execute(update(notices).where(notices.c.key == row.key).values(state="expired"))
                        continue
                attempts = row.attempts + 1
                connection.execute(update(notices).where(notices.c.key == row.key).values(
                    attempts=attempts, next_attempt=stored(now + LEASE),
                ))
                return Notice(row.key, self.owner, row.message, attempts, item)
            return None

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
            result = connection.execute(update(notices).where(
                notices.c.key == notice.key, notices.c.attempts == notice.attempts,
                notices.c.state == "pending",
            ).values(values))
            if result.rowcount and delivered and notice.review_item is not None:
                stamp = stored(now)
                connection.execute(insert(notices).values(
                    key=f"{ACTIVE_PREFIX}{notice.review_item}", message="",
                    created_at=stamp, next_attempt=stamp, attempts=0, state="sent",
                ).on_conflict_do_update(
                    index_elements=[notices.c.key], set_={"state": "sent"},
                ))
