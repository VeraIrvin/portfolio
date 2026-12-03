import asyncio
from datetime import datetime
from pathlib import Path

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from fastapi.testclient import TestClient
from sqlalchemy import update

from app import calendar_api
from app.calendar_admin import InitialCalendar, initialize
from app.calendar_store import calendar_settings
from app.config import Settings
from app.db import create_db_engine
from app.main import create_app
from app.migration import upgrade_database
from app.owner_bot import build_dispatcher
from app.owner_service import OwnerService
from app.work_calendar import load_work_calendar


class OfflineTelegram(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.outgoing = []

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):
        self.outgoing.append(method)
        return True

    async def stream_content(self, *args, **kwargs):
        for chunk in ():
            yield chunk
        raise AssertionError("No files should be downloaded by the owner bot")


def test_telegram_and_public_api_share_schedule_not_private_fields(tmp_path: Path, monkeypatch) -> None:
    now = datetime.fromisoformat("2027-01-15T10:00+03:00")
    monkeypatch.setattr(calendar_api, "utc_now", lambda: now)
    settings = Settings(tmp_path / "test.sqlite3", tmp_path / "dist")
    upgrade_database(settings.database)
    engine = create_db_engine(settings.database)
    work_calendar = load_work_calendar()
    owner = OwnerService(settings.database, work_calendar)
    try:
        with engine.connect() as connection:
            initialize(connection, InitialCalendar.model_validate({
                "categories": [
                    {"key": "sample", "name": "Тестовая категория", "color": "#ABCDEF"},
                    {"key": "second", "name": "Другой тип", "color": "#C0D8E0"},
                ],
                "events": [{"category": "sample", "title": "Синтетическое закрытое событие", "timing": {
                    "start": "2027-01-15T14:15:00+03:00", "end": "2027-01-15T15:40:00+03:00",
                }}],
            }))
            connection.execute(update(calendar_settings).values(published=True))
            connection.commit()
        transport = OfflineTelegram()
        dispatcher = build_dispatcher(
            owner, owner_id=42, public_url="https://example.com/schedule/", started=lambda: None,
            clock=lambda: now,
        )

        async def interact() -> None:
            async with Bot("1" + ":" + "synthetic", session=transport) as bot:
                edit = "/edit e1 2027-01-15 15:15 16:40 second"
                for index, (user, text) in enumerate(((99, edit), (42, "/today"), (42, edit)), 1):
                    await dispatcher.feed_raw_update(bot, {"update_id": index, "message": {
                        "message_id": index, "date": int(now.timestamp()), "chat": {"id": user, "type": "private"},
                        "from": {"id": user, "first_name": "Test", "is_bot": False}, "text": text,
                    }})

        asyncio.run(interact())
        messages = [method for method in transport.outgoing if isinstance(method, SendMessage)]
        assert any(method.chat_id == 42 and "Синтетическое закрытое событие" in method.text for method in messages)
        assert not any(method.chat_id != 42 and "Синтетическое закрытое событие" in method.text for method in messages)
        with TestClient(create_app(settings)) as client:
            response = client.get("/schedule/api/public/calendar")
            assert response.json()["busy"] == [{
                "start": "2027-01-15T15:15:00+03:00", "end": "2027-01-15T16:40:00+03:00",
                "label": "Busy", "color": "#C0D8E0",
            }]
            assert "Синтетическое" not in response.text
    finally:
        owner.close()
        engine.dispose()
