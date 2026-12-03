import os
from datetime import timedelta
from pathlib import Path

import pytest

from app.run_owner_bot import BotConfig, single_poller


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
