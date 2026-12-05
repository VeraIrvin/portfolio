"""Run the one private long-polling instance and its summary worker."""

import argparse
import asyncio
import fcntl
import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
)
from aiogram.utils.token import TokenValidationError, validate_token
from sqlalchemy.exc import SQLAlchemyError

from app.bot_jobs import DeliveryFailure, SummaryQueue, deliver, format_summary
from app.calendar_domain import MOSCOW, Span
from app.config import Settings
from app.drive_sync import request_reprocess, sync_status
from app.meeting_requests import MeetingRequests
from app.migration import upgrade_database
from app.owner_bot import build_dispatcher, review_notification
from app.owner_service import OwnerService
from app.owner_types import OwnerError
from app.planner_preview import review_preview
from app.planner_review import PlannerReviews
from app.sync_notices import SyncNotices, activate_review
from app.work_calendar import WorkCalendar, load_work_calendar

logger = logging.getLogger(__name__)

MENU_COMMANDS = (
    ("mini", "Открыть личный календарь"),
    ("pending", "События на проверке"),
    ("add", "Добавить событие"),
    ("delete", "Удалить событие по дате"),
    ("today", "Расписание на сегодня"),
    ("requests", "Заявки на встречу"),
    ("menu", "Меню действий"),
)


@dataclass(frozen=True, slots=True, repr=False)
class BotConfig:
    owner: int
    token: str
    public_url: str
    catch_up: timedelta
    mini_enabled: bool = False

    @classmethod
    def from_env(cls) -> "BotConfig":
        owner = int(os.environ["OWNER_TELEGRAM_ID"])
        if not 0 < owner < 2**52:
            raise ValueError("Invalid owner ID")
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        if token:
            validate_token(token)
        else:
            secret = Path(os.environ["TELEGRAM_BOT_TOKEN_FILE"])
            if secret.stat().st_mode & 0o077:
                raise ValueError("Restrict bot token file permissions")
            token = secret.read_text(encoding="utf-8").strip()
            validate_token(token)
        url = os.environ["SCHEDULE_PUBLIC_URL"]
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path.rstrip("/") != "/schedule"
            or any(char.isspace() for char in url)
        ):
            raise ValueError("An HTTPS Schedule URL is required")
        minutes = int(os.environ.get("SCHEDULE_BOT_CATCH_UP_MINUTES", "120"))
        if not 1 <= minutes <= 1440:
            raise ValueError("Catch-up must be 1–1440 minutes")
        return cls(owner, token, url, timedelta(minutes=minutes), os.environ.get("SCHEDULE_MINI_ENABLED") == "1")


def utc_now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def single_poller(database: Path) -> Iterator[None]:
    path = database.resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The descriptor owns the lock; don't unlink the inode while a process may hold it.
    fd = os.open(path.with_name(path.name + ".bot.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


async def send_telegram(
    bot: Bot, user: int, text: str, *, reply_markup: InlineKeyboardMarkup | None = None,
    protect_content: bool = False, photo: bytes | None = None,
) -> None:
    try:
        if photo is None:
            await bot.send_message(user, text, parse_mode=None, reply_markup=reply_markup, protect_content=protect_content)
        else:
            await bot.send_photo(user, BufferedInputFile(photo, filename="fragment.png"), caption=text,
                                 parse_mode=None, reply_markup=reply_markup, protect_content=protect_content)
    except TelegramRetryAfter as exc:
        raise DeliveryFailure(retry_after=timedelta(seconds=exc.retry_after)) from None
    except (TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError):
        raise DeliveryFailure(permanent=True) from None
    except (TelegramAPIError, TimeoutError, OSError):
        raise DeliveryFailure() from None


async def summary_loop(
    bot: Bot, queue: SummaryQueue, owner: OwnerService, work_calendar: WorkCalendar,
) -> None:
    async def send(user: int, text: str) -> None:
        await send_telegram(bot, user, text)

    while True:
        try:
            job = await asyncio.to_thread(queue.claim, utc_now())
            if job is not None:
                events = await asyncio.to_thread(owner.snapshot, job.window)
                text = format_summary(job, events, work_calendar, utc_now())
                await deliver(queue, job, text, send, utc_now)
        except (SQLAlchemyError, OwnerError):
            logger.warning("Summary temporarily unavailable")
        await asyncio.sleep(15)


async def sync_notice_loop(bot: Bot, queue: SyncNotices, reviews: PlannerReviews | None = None, *,
                           review_lock: asyncio.Lock | None = None,
                           preview: Callable[[int, str], bytes | None] | None = None) -> None:
    lock = review_lock if review_lock is not None else asyncio.Lock()
    while True:
        # A manual decision can select and consume the next notification itself.
        async with lock:
            try:
                notice = await asyncio.to_thread(queue.claim, utc_now())
                if notice is not None:
                    try:
                        summary = notice.key.startswith(("sync-accepted:", "sync-horizon:"))
                        batch = re.fullmatch(r"planner-review:([1-9][0-9]{0,18}):([1-9][0-9]{0,18})", notice.key)
                        if batch:
                            first = notice.review_item or int(batch[1])
                            last = notice.review_item or int(batch[2])
                            card = await asyncio.to_thread(reviews.notification, first, last,
                                                           now=utc_now()) if reviews else None
                            if card is not None:
                                text, keyboard = review_notification(card)
                                photo = (await asyncio.to_thread(preview, card.id, card.key)
                                         if preview is not None and card.can_preview else None)
                                await send_telegram(bot, notice.owner, text, reply_markup=keyboard,
                                                    protect_content=True, photo=photo)
                        elif not summary:
                            match = re.fullmatch(r"meeting-request:([1-9][0-9]*)", notice.key)
                            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                                InlineKeyboardButton(text="Открыть заявку", callback_data=f"request-view:{match[1]}"),
                            ]]) if match else None
                            await send_telegram(bot, notice.owner, notice.message, reply_markup=keyboard)
                    except DeliveryFailure as exc:
                        await asyncio.to_thread(
                            queue.finish, notice, utc_now(), delivered=False,
                            retry_after=exc.retry_after, permanent=exc.permanent,
                        )
                    else:
                        await asyncio.to_thread(queue.finish, notice, utc_now(), delivered=True)
            except SQLAlchemyError:
                logger.warning("Owner notifications temporarily unavailable")
        await asyncio.sleep(15)


async def register_menu(bot: Bot, owner: int) -> None:
    try:
        await bot.set_my_commands(
            [BotCommand(command=command, description=description) for command, description in MENU_COMMANDS],
            scope=BotCommandScopeChat(chat_id=owner),
        )
        await bot.set_chat_menu_button(chat_id=owner, menu_button=MenuButtonCommands())
    except (TelegramAPIError, TimeoutError, OSError):
        logger.warning("Owner command menu temporarily unavailable; /menu remains available")


async def run(config: BotConfig, settings: Settings, work_calendar: WorkCalendar) -> None:
    owner = OwnerService(settings.database, work_calendar)
    queue = SummaryQueue(settings.database, config.owner, config.catch_up)
    sync_queue = SyncNotices(settings.database, config.owner)
    reviews = PlannerReviews(settings.database)
    review_lock = asyncio.Lock()

    def unverified_years(window: Span) -> tuple[int, ...]:
        first = window.start.astimezone(MOSCOW).year
        last = (window.end - window.end.resolution).astimezone(MOSCOW).year
        return tuple(year for year in range(first, last + 1) if year not in work_calendar.years)

    def preview(item: int, key: str) -> bytes | None:
        return review_preview(settings.database, item, key)

    try:
        dispatcher = build_dispatcher(
            owner, owner_id=config.owner, public_url=config.public_url,
            started=lambda: queue.subscribe(utc_now()),
            unverified_years=unverified_years,
            sync_status=lambda: sync_status(settings.database),
            sync_reprocess=lambda: request_reprocess(settings.database),
            planner_reviews=reviews,
            activate_review=lambda item: activate_review(settings.database, item),
            review_lock=review_lock,
            review_preview=preview,
            meeting_requests=MeetingRequests(
                owner.engine, owner.work_calendar, min_minutes=settings.meeting_min_minutes,
            ),
            mini_url=f"{config.public_url.rstrip('/')}/mini/" if config.mini_enabled else None,
        )
        async with Bot(config.token, session=AiohttpSession(timeout=20)) as bot:
            await register_menu(bot, config.owner)
            summaries = asyncio.create_task(summary_loop(bot, queue, owner, work_calendar))
            notices = asyncio.create_task(sync_notice_loop(bot, sync_queue, reviews, review_lock=review_lock, preview=preview))
            try:
                await dispatcher.start_polling(
                    bot, allowed_updates=["message", "callback_query"],
                    handle_as_tasks=False, close_bot_session=False,
                )
            finally:
                for task in (summaries, notices):
                    task.cancel()
                for task in (summaries, notices):
                    with suppress(asyncio.CancelledError):
                        await task
    finally:
        queue.close()
        sync_queue.close()
        owner.close()


def main() -> None:
    arguments = argparse.ArgumentParser(description="Schedule owner bot")
    arguments.add_argument("--check-config", action="store_true", help="validate settings without network or database access")
    args = arguments.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # Framework errors may include Telegram updates or request URLs. Do not log them.
    for name in ("aiogram.dispatcher", "aiogram.event", "aiohttp.client"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    try:
        config = BotConfig.from_env()
        if args.check_config:
            print("Owner bot configuration valid; no connection made.")
            return
        settings = Settings.from_env()
        work_calendar = load_work_calendar(settings.work_calendar)
        with single_poller(settings.database):
            upgrade_database(settings.database)
            asyncio.run(run(config, settings, work_calendar))
    except BlockingIOError:
        raise SystemExit("The owner bot is already running for this database.") from None
    except (OSError, KeyError, TokenValidationError, ValueError, SQLAlchemyError, TelegramAPIError):
        raise SystemExit("Owner bot unavailable. Check local configuration, database and Telegram credentials.") from None


if __name__ == "__main__":
    main()
