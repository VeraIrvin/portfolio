import asyncio
import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.run_owner_bot import BotConfig, register_menu, single_poller, sync_notice_loop
from app.sync_notices import Notice


def test_uses_local_secret_and_rejects_broad_permissions(monkeypatch, tmp_path: Path) -> None:
    token = tmp_path / "test.secret"
    token.write_text("1" + ":" + "synthetic-token", encoding="utf-8")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_FILE", str(token))
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "42")
    monkeypatch.setenv("SCHEDULE_PUBLIC_URL", "https://example.com/schedule/")
    monkeypatch.setenv("SCHEDULE_BOT_CATCH_UP_MINUTES", "90")
    token.chmod(0o644)
    with pytest.raises(ValueError, match="permissions"):
        BotConfig.from_env()
    token.chmod(0o600)
    config = BotConfig.from_env()
    assert config.owner == 42 and config.catch_up == timedelta(minutes=90)
    assert config.token not in repr(config)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "0")
    with pytest.raises(ValueError, match="owner ID"):
        BotConfig.from_env()


def test_poller_cannot_start_twice_for_shared_path(tmp_path: Path) -> None:
    db_path = tmp_path / "schedule.sqlite3"
    with single_poller(db_path):
        with pytest.raises(BlockingIOError), single_poller(db_path):
            pytest.fail("A competing poller got the same lock")
    with single_poller(db_path):
        assert os.stat(tmp_path / "schedule.sqlite3.bot.lock").st_mode & 0o077 == 0


def test_native_command_menu_is_registered_for_owner_chat_only():
    bot = SimpleNamespace(set_my_commands=AsyncMock(), set_chat_menu_button=AsyncMock())
    asyncio.run(register_menu(bot, 42))
    command_call = bot.set_my_commands.await_args
    assert command_call.kwargs["scope"].chat_id == 42
    assert [item.command for item in command_call.args[0]] == [
        "pending", "add", "change", "delete", "today", "requests", "menu",
    ]
    assert bot.set_chat_menu_button.await_args.kwargs["chat_id"] == 42


@pytest.mark.parametrize(("key", "item", "current", "expected"), [
    ("planner-review:10:14", None, True, True),
    ("planner-review:10:14", None, False, False),
    ("planner-review:10:14", 12, True, True),
    ("sync-accepted:synthetic", None, True, False),
])
def test_review_push_only_sends_current_card_not_import_summary(monkeypatch, key, item, current, expected):
    class Queue:
        def claim(self, now):
            return Notice(key, 42, "Synthetic import summary", 1, item)

        def finish(self, notice, now, *, delivered):
            assert delivered

    calls = []

    def notification(first, last, *, now):
        calls.append((first, last))
        return object() if current else None

    bot = SimpleNamespace(send_message=AsyncMock())
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть", callback_data="review:10")]])
    monkeypatch.setattr("app.run_owner_bot.review_notification", lambda card: ("Карточка для владельца", keyboard))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sync_notice_loop(bot, Queue(), SimpleNamespace(notification=notification)))
    assert calls == ([(item or 10, item or 14)] if key.startswith("planner-review:") else [])
    if expected:
        call = bot.send_message.await_args
        assert call.args == (42, "Карточка для владельца")
        assert call.kwargs["protect_content"] and call.kwargs["reply_markup"] == keyboard
    else:
        bot.send_message.assert_not_called()


@pytest.mark.parametrize(("can_preview", "fragment"), [(True, b"synthetic-image"), (True, None), (False, None)])
def test_review_push_uses_owner_only_photo_when_verified(monkeypatch, can_preview, fragment):
    results = []
    notice = Notice("planner-review:10:10", 42, "not sent", 1, 10)
    queue = SimpleNamespace(claim=lambda now: notice,
                            finish=lambda item, now, *, delivered: results.append((item, delivered)))
    card = SimpleNamespace(id=10, key="synthetic-key", can_preview=can_preview)
    bot = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock())
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Уточнить", callback_data="review:10")]])
    previews = []

    def preview(item, key):
        previews.append((item, key))
        return fragment

    monkeypatch.setattr("app.run_owner_bot.review_notification", lambda card: ("Карточка для владельца", keyboard))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sync_notice_loop(bot, queue, SimpleNamespace(notification=lambda *_, **kw: card), preview=preview))
    assert previews == ([(card.id, card.key)] if can_preview else [])
    assert results == [(notice, True)]
    if fragment is not None:
        args, kwargs = bot.send_photo.await_args
        assert args[0] == notice.owner and args[1].data == fragment
        assert kwargs["caption"] == "Карточка для владельца"
        bot.send_message.assert_not_called()
    else:
        args, kwargs = bot.send_message.await_args
        assert args == (notice.owner, "Карточка для владельца")
        bot.send_photo.assert_not_called()
    assert kwargs["protect_content"] and kwargs["reply_markup"] == keyboard
