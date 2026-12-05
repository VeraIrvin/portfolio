import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, SendPhoto
from aiogram.types import Update

from app.calendar_domain import free_spans
from app.meeting_requests import MeetingError
from app.owner_bot import build_dispatcher, review_notification
from app.owner_types import OwnerError, Preview, Receipt
from app.run_owner_bot import sync_notice_loop
from app.sync_notices import Notice

NOW = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
OWNER = 700001


class LocalSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        return True

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("No downloads are allowed")
        yield b""


class Service:
    def __init__(self):
        self.calls = []
        self.revision = 8
        self.applied = []

    def catalog(self):
        self.calls.append("catalog")
        return []

    def snapshot(self, window):
        self.calls.append("snapshot")
        return []

    def free(self, window, minutes):
        self.calls.append(("free", window))
        return [span for span in free_spans((), window) if span.end - span.start >= timedelta(minutes=minutes)]

    def preview(self, action):
        self.calls.append("preview")
        return Preview(self.revision, "Просмотр синтетического изменения", requires_confirmation=True)

    def apply(self, action, *, expected, confirmed=False):
        if expected != self.revision:
            raise OwnerError("Расписание изменилось; повторите команду.")
        assert confirmed
        self.revision += 1
        self.applied.append(action)
        return Receipt(12, "Синтетическое изменение применено")

    def undo(self, change_id=None):
        self.calls.append(("undo", change_id))
        return Receipt(13, "Изменение отменено")


def message(text="/today", *, sender=OWNER, chat=OWNER, kind="private", **extra):
    return {"message_id": 1, "date": int(NOW.timestamp()), "chat": {"id": chat, "type": kind}, "from": {"id": sender, "is_bot": False, "first_name": "Synthetic"}, "text": text, **extra}


def callback(data="forged", *, sender=OWNER, chat=OWNER, kind="private", inline=False, inaccessible=False):
    result = {"id": "synthetic-query", "from": {"id": sender, "is_bot": False, "first_name": "Synthetic"}, "chat_instance": "synthetic", "data": data}
    if inline:
        result["inline_message_id"] = "synthetic-inline"
    else:
        result["message"] = message("button", chat=chat, kind=kind)
        if inaccessible:
            result["message"]["date"] = 0
    return result


def harness(now=NOW, **options):
    service, session, started = Service(), LocalSession(), []
    bot = Bot("123456:synthetic-offline-token", session=session)
    dispatcher = build_dispatcher(service, owner_id=OWNER, public_url="https://example.invalid/schedule/", started=lambda: started.append(True), clock=lambda: now, **options)
    return service, session, started, bot, dispatcher


async def feed(bot, dispatcher, **data):
    await dispatcher.feed_update(bot, Update.model_validate({"update_id": 1, **data}))


def sent(session):
    return [call for call in session.calls if isinstance(call, SendMessage)]


def buttons(session):
    return [item.callback_data for row in sent(session)[-1].reply_markup.inline_keyboard for item in row]


def test_planner_decision_requires_private_confirmation_and_cannot_replay():
    async def scenario():
        reviews = Reviews()
        reviews.item.action = "delete"
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        command = f"/pending {reviews.item.id} delete"
        await feed(bot, dispatcher, message=message(command, sender=OWNER + 1))
        assert not sent(session)
        await feed(bot, dispatcher, message=message(command))
        token = labeled(session, "Подтвердить")
        assert not reviews.decisions
        await feed(bot, dispatcher, callback_query=callback(token, sender=OWNER + 1))
        assert not reviews.decisions
        await feed(bot, dispatcher, callback_query=callback(token))
        await feed(bot, dispatcher, callback_query=callback(token))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, "delete")]
    asyncio.run(scenario())


@pytest.mark.parametrize("data", [
    {"message": message(sender=OWNER + 1)},
    {"message": message(chat=OWNER + 1)},
    {"message": message(kind="group")},
    {"message": message(forward_origin={"type": "user", "date": int(NOW.timestamp()), "sender_user": {"id": OWNER, "first_name": "Synthetic", "is_bot": False}})},
    {"edited_message": message()},
    {"callback_query": callback(sender=OWNER + 1)},
    {"callback_query": callback(chat=OWNER + 1)},
    {"callback_query": callback(kind="group")},
    {"callback_query": callback(inline=True)},
    {"callback_query": callback(inaccessible=True)},
])
def test_unauthorized_updates_never_reach_service(data):
    service, session, started, bot, dispatcher = harness()
    asyncio.run(feed(bot, dispatcher, **data))
    assert service.calls == []
    assert session.calls == []
    assert started == []


def test_mini_launch_button_is_only_sent_to_private_owner_chat():
    async def scenario():
        url = "https://example.invalid/schedule/mini/"
        _, session, started, bot, dispatcher = harness(mini_url=url)
        await feed(bot, dispatcher, message=message("/mini", sender=OWNER + 1))
        await feed(bot, dispatcher, message=message("/start", kind="group"))
        assert not session.calls and not started
        await feed(bot, dispatcher, message=message("/mini"))
        await feed(bot, dispatcher, message=message("/start"))
        assert started == [True]
        assert sent(session)[0].reply_markup.inline_keyboard[0][0].web_app.url == url
        controls = [item for row in sent(session)[1].reply_markup.inline_keyboard for item in row]
        assert any(item.web_app and item.web_app.url == url for item in controls)
        assert any(item.callback_data == "menu:pending" for item in controls)

    asyncio.run(scenario())


def test_authentication_is_checked_again_for_real_confirmation_token():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/cancel e99"))
        token = buttons(session)[0]
        count = len(session.calls)
        await feed(bot, dispatcher, callback_query=callback(token, sender=OWNER + 1))
        assert len(session.calls) == count
        assert service.applied == []
        await feed(bot, dispatcher, callback_query=callback(token))
        assert len(service.applied) == 1
        await feed(bot, dispatcher, callback_query=callback(token))
        assert len(service.applied) == 1
        assert "использована" in sent(session)[-1].text
    asyncio.run(scenario())


def test_dismiss_invalidates_sibling_confirmation():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/cancel e99"))
        accept, dismiss = buttons(session)
        await feed(bot, dispatcher, callback_query=callback(dismiss))
        await feed(bot, dispatcher, callback_query=callback(accept))
        assert service.applied == []
        assert "использована" in sent(session)[-1].text
    asyncio.run(scenario())


def test_revision_change_prevents_application():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/cancel e99"))
        token = buttons(session)[0]
        service.revision += 1
        await feed(bot, dispatcher, callback_query=callback(token))
        assert service.applied == []
        assert "изменилось" in sent(session)[-1].text
    asyncio.run(scenario())


def test_expired_confirmation_cannot_mutate(monkeypatch):
    tick = [1.0]
    monkeypatch.setattr("app.owner_bot.monotonic", lambda: tick[0])

    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/cancel e99"))
        token = buttons(session)[0]
        tick[0] += 301
        await feed(bot, dispatcher, callback_query=callback(token))
        assert service.applied == []
        assert "устарела" in sent(session)[-1].text
    asyncio.run(scenario())


def test_start_subscribes_and_voice_never_downloads():
    async def scenario():
        service, session, started, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/start"))
        assert started == [True]
        assert all(call.parse_mode is None for call in sent(session))
        await feed(bot, dispatcher, message=message(text=None, voice={"file_id": "synthetic", "file_unique_id": "synthetic", "duration": 3}))
        assert "не скачивается" in sent(session)[-1].text
        assert service.calls == []
    asyncio.run(scenario())


def test_new_rule_is_explicit_and_choices_are_mutually_exclusive():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message('/add "Лаборатория" 2026-12-10 14:00 15:00 before=10 after=20'))
        remember, once = buttons(session)
        assert service.applied == []
        await feed(bot, dispatcher, callback_query=callback(once))
        confirm = buttons(session)[0]
        await feed(bot, dispatcher, callback_query=callback(remember))
        assert "использована" in sent(session)[-1].text
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert service.applied[0].remember is None
        undo = buttons(session)[0]
        await feed(bot, dispatcher, callback_query=callback(undo))
        assert ("undo", 12) in service.calls
    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["/pending", "/sync"])
def test_future_stage_commands_do_not_claim_success(command):
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message(command))
        assert service.calls == []
        assert "не подключена" in sent(session)[-1].text
    asyncio.run(scenario())


def test_unknown_owner_callback_is_neutral():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, callback_query=callback("owner:guessed"))
        assert service.calls == []
        assert isinstance(session.calls[0], AnswerCallbackQuery)
        assert "неизвестна" in sent(session)[-1].text
    asyncio.run(scenario())


def test_remember_rule_is_attached_only_after_explicit_choice():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message('/add "Лаборатория" 2026-12-10 14:00 15:00 before=10 after=20'))
        await feed(bot, dispatcher, callback_query=callback(buttons(session)[0]))
        assert service.applied == []
        await feed(bot, dispatcher, callback_query=callback(buttons(session)[0]))
        assert service.applied[0].remember.name == "Лаборатория"
        assert service.applied[0].remember.duration == 60
        assert service.applied[0].remember.after == 20
    asyncio.run(scenario())


def test_default_free_starts_now_not_at_elapsed_week_start():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/free"))
        text = "\n".join(call.text for call in sent(session))
        assert "2026-12-03 13:00" in text
        assert "2026-11-30" not in text
        assert "2026-12-03 09:00" not in text
        assert service.calls[0][1].start == NOW
    asyncio.run(scenario())


def test_evening_free_keeps_previous_evening_midnight_tail():
    async def scenario():
        now = datetime(2026, 12, 3, 21, 15, tzinfo=timezone.utc)
        _, session, _, bot, dispatcher = harness(now=now)
        await feed(bot, dispatcher, message=message("Когда я свободна на этой неделе вечером?"))
        text = "\n".join(call.text for call in sent(session))
        assert "2026-12-04 00:15 — 2026-12-04 01:00" in text
        assert "2026-12-04 18:00" in text
        assert "2026-12-04 09:00" not in text
    asyncio.run(scenario())


class Requests:
    def __init__(self):
        self.item = SimpleNamespace(
            id=7, name="Synthetic Guest", telegram_username="synthetic_guest",
            comment="<b>Plain comment</b> & not markup", start=NOW + timedelta(days=1),
            end=NOW + timedelta(days=1, hours=1), status="pending", version=3, conflict=True,
        )
        self.calls = []
        self.decisions = []

    def list_open(self, page=0):
        self.calls.append(("list", page))
        return [self.item] if page == 0 else []

    def get(self, item_id):
        self.calls.append(("get", item_id))
        assert item_id == self.item.id
        return self.item

    def decide(self, item_id, action, *, expected, counter=None):
        assert item_id == self.item.id
        if expected != self.item.version:
            raise MeetingError("stale", "Заявка изменилась. Откройте её заново.")
        self.decisions.append((item_id, action, expected, counter))
        self.item.version += 1
        self.item.status = {"accept": "accepted", "decline": "declined", "counter": "counterproposed"}[action]
        if counter is not None:
            self.item.start, self.item.end = counter.start, counter.end
        return self.item


def test_requests_list_detail_and_contact_are_private_plain_text():
    async def scenario():
        requests = Requests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests", sender=OWNER + 1))
        await feed(bot, dispatcher, message=message("/requests 7", kind="group"))
        assert requests.calls == []
        assert not session.calls
        await feed(bot, dispatcher, message=message("/requests"))
        assert "/requests 7" in sent(session)[-1].text
        assert "конфликт" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("/requests page 2"))
        assert requests.calls[-1] == ("list", 1)
        assert "нет" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("/requests 7"))
        detail = sent(session)[-1]
        assert detail.parse_mode is None
        assert "2026-12-04 13:00 — 2026-12-04 14:00 (Москва)" in detail.text
        assert "Synthetic Guest" in detail.text
        assert "@synthetic_guest" in detail.text
        assert requests.item.comment in detail.text
        assert "https://t.me/synthetic_guest" in detail.text
        assert "конфликт" in detail.text
        assert not requests.decisions
        assert all(call.chat_id == OWNER for call in sent(session))
    asyncio.run(scenario())


@pytest.mark.parametrize("action,index", [("accept", 0), ("decline", 1)])
def test_request_decisions_confirm_authorization_and_replay(action, index):
    async def scenario():
        requests = Requests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests 7"))
        choose = buttons(session)[index]
        count = len(session.calls)
        await feed(bot, dispatcher, callback_query=callback(choose, sender=OWNER + 1))
        assert len(session.calls) == count
        await feed(bot, dispatcher, callback_query=callback(choose))
        assert not requests.decisions
        confirm, dismiss = buttons(session)
        count = len(session.calls)
        for forged in (callback(confirm, sender=OWNER + 1), callback(confirm, chat=OWNER + 1), callback(confirm, kind="group")):
            await feed(bot, dispatcher, callback_query=forged)
        assert len(session.calls) == count
        assert not requests.decisions
        await feed(bot, dispatcher, callback_query=callback(confirm))
        await feed(bot, dispatcher, callback_query=callback(confirm))
        await feed(bot, dispatcher, callback_query=callback(dismiss))
        assert requests.decisions == [(7, action, 3, None)]
        assert "использована" in sent(session)[-1].text
        assert all(call.chat_id == OWNER for call in sent(session))
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["choice", "confirmation"])
def test_changed_request_rejects_stale_buttons(phase):
    async def scenario():
        requests = Requests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests 7"))
        token = buttons(session)[0]
        if phase == "confirmation":
            await feed(bot, dispatcher, callback_query=callback(token))
            token = buttons(session)[0]
        requests.item.version += 1
        await feed(bot, dispatcher, callback_query=callback(token))
        assert requests.decisions == []
        assert "изменилась" in sent(session)[-1].text
    asyncio.run(scenario())


def test_request_counter_is_explicit_confirmed_and_never_messages_guest():
    async def scenario():
        requests = Requests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests 7"))
        await feed(bot, dispatcher, callback_query=callback(buttons(session)[2]))
        assert "YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM" in sent(session)[-1].text
        assert not requests.decisions
        await feed(bot, dispatcher, message=message("/requests 7 counter 2026-12-10T23:37 2026-12-11T00:42"))
        confirm = buttons(session)[0]
        assert not requests.decisions
        await feed(bot, dispatcher, callback_query=callback(confirm, sender=OWNER + 1))
        assert not requests.decisions
        await feed(bot, dispatcher, callback_query=callback(confirm))
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert len(requests.decisions) == 1
        item_id, action, version, span = requests.decisions[0]
        assert (item_id, action, version) == (7, "counter", 3)
        assert span.start.isoformat() == "2026-12-10T20:37:00+00:00"
        assert span.end.isoformat() == "2026-12-10T21:42:00+00:00"
        result = sent(session)[-2]
        assert "counterproposed" in result.text
        assert "Текст для копирования" in result.text
        assert "2026-12-10 23:37 — 2026-12-11 00:42" in result.text
        assert "не забронировано" in result.text
        assert result.parse_mode is None
        assert result.link_preview_options is not None and result.link_preview_options.is_disabled
        assert all(call.chat_id == OWNER for call in sent(session))
    asyncio.run(scenario())


def test_expired_request_confirmation_does_not_decide(monkeypatch):
    tick = [1.0]
    monkeypatch.setattr("app.owner_bot.monotonic", lambda: tick[0])

    async def scenario():
        requests = Requests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests 7"))
        await feed(bot, dispatcher, callback_query=callback(buttons(session)[0]))
        token = buttons(session)[0]
        tick[0] += 301
        await feed(bot, dispatcher, callback_query=callback(token))
        assert not requests.decisions
        assert "устарела" in sent(session)[-1].text
    asyncio.run(scenario())


@pytest.mark.parametrize("command", [
    "/requests page 0", "/requests 7 accept",
    "/requests 7 counter 2026-12-10T23:30:01 2026-12-11T00:30",
    "/requests 7 counter 2026-12-10T23:30+03:00 2026-12-11T00:30",
])
def test_invalid_request_commands_never_mutate(command):
    async def scenario():
        requests = Requests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message(command))
        assert not requests.decisions
        assert sent(session)[-1].reply_markup is None
    asyncio.run(scenario())


def test_request_unvalidated_username_never_becomes_contact_url():
    async def scenario():
        requests = Requests()
        requests.item.telegram_username = "unsafe/name?target=someone"
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests 7"))
        assert "https://t.me/" not in sent(session)[-1].text
    asyncio.run(scenario())


@pytest.mark.parametrize("code,text", [
    ("conflict", "Время уже занято. Предложите другое время."),
    ("unavailable", "Календарь временно недоступен."),
])
def test_request_decision_service_errors_stay_private_without_success(code, text):
    class FailedRequests(Requests):
        def decide(self, item_id, action, *, expected, counter=None):
            raise MeetingError(code, text)

    async def scenario():
        requests = FailedRequests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests 7"))
        await feed(bot, dispatcher, callback_query=callback(buttons(session)[0]))
        token = buttons(session)[0]
        await feed(bot, dispatcher, callback_query=callback(token))
        assert sent(session)[-1].text == text
        assert requests.item.status == "pending"
        assert all(call.chat_id == OWNER for call in sent(session))
        await feed(bot, dispatcher, callback_query=callback(token))
        assert "использована" in sent(session)[-1].text
    asyncio.run(scenario())


def test_durable_notice_button_reads_fresh_request_only_for_owner(monkeypatch):
    class Queue:
        def __init__(self):
            self.finished = []

        def claim(self, now):
            return Notice("meeting-request:7", OWNER, "Новая заявка. /requests 7", 1)

        def finish(self, notice, now, *, delivered):
            self.finished.append(delivered)

    async def scenario():
        requests, queue = Requests(), Queue()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await sync_notice_loop(bot, queue)
        assert queue.finished == [True]
        notice = sent(session)[-1]
        assert "Synthetic Guest" not in notice.text
        assert requests.item.comment not in notice.text
        control = notice.reply_markup.inline_keyboard[0][0]
        assert control.text == "Открыть заявку"
        assert control.callback_data == "request-view:7"
        count = len(session.calls)
        await feed(bot, dispatcher, callback_query=callback(control.callback_data, sender=OWNER + 1))
        assert len(session.calls) == count
        assert requests.calls == []
        requests.item.version += 1
        await feed(bot, dispatcher, callback_query=callback(control.callback_data))
        assert requests.calls == [("get", 7)]
        assert "версия 4" in sent(session)[-1].text
        assert "Synthetic Guest" in sent(session)[-1].text
        await feed(bot, dispatcher, callback_query=callback(buttons(session)[0]))
        await feed(bot, dispatcher, callback_query=callback(buttons(session)[0]))
        assert requests.decisions == [(7, "accept", 4, None)]
        await feed(bot, dispatcher, callback_query=callback(control.callback_data))
        assert "accepted" in sent(session)[-1].text
        assert sent(session)[-1].reply_markup is None
        assert all(call.chat_id == OWNER for call in sent(session))
    asyncio.run(scenario())


class Reviews:
    def __init__(self):
        self.item = SimpleNamespace(
            id=31, key="synthetic-full-row-key-" + "x" * 100, section="ready",
            date=NOW.date().isoformat(), title="Синтетическая категория",
            start=NOW, end=NOW + timedelta(hours=1), before=0, after=15,
            reason="Нужно решение владельца", action="approve", can_edit=True, can_preview=True,
            time_source="native", duration_source="category",
        )
        self.decisions = []
        self.corrections = []
        self.browsed = []

    def card(self, item):
        return self.item if item == self.item.id and not self.decisions else None

    def browse(self, section, current=None, direction=1, *, now=None):
        self.browsed.append((section, current, direction))
        return self.item if section == self.item.section else None

    def decide(self, item, key, decision):
        if item != self.item.id or key != self.item.key or self.decisions:
            raise OwnerError("Карточка изменилась.")
        self.decisions.append((item, key, decision))
        return "Решение принято"

    def prepare_correction(self, item, key, text):
        assert key == self.item.key
        return SimpleNamespace(title="Каноническая категория", start=NOW,
                               end=NOW + timedelta(minutes=45), before=5, after=10,
                               token="synthetic-proposal-token")

    def apply_correction(self, item, key, text, token):
        if key != self.item.key:
            raise OwnerError("Карточка изменилась.")
        self.corrections.append((item, key, text, token))
        return "Исправление принято"


def labeled(session, label):
    return next(item.callback_data for row in sent(session)[-1].reply_markup.inline_keyboard
                for item in row if item.text == label)


def test_persistent_menu_and_review_card_are_owner_only():
    async def scenario():
        reviews, crops = Reviews(), []
        _, session, _, bot, dispatcher = harness(
            planner_reviews=reviews, review_preview=lambda *args: crops.append(args) or b"synthetic-image")
        for command in ("/menu", "/pending"):
            await feed(bot, dispatcher, message=message(command, sender=OWNER + 1))
        await feed(bot, dispatcher, callback_query=callback("menu:pending", kind="group"))
        assert not session.calls and not reviews.browsed and not crops
        await feed(bot, dispatcher, message=message("/menu"))
        durable_menu = labeled(session, "Проверить расписание")
        await feed(bot, dispatcher, callback_query=callback(durable_menu))
        assert len(sent(session)) == 2
        text = sent(session)[-1].text
        assert text.count("Проверка №") == 1
        assert "13:00" in text and "14:00" in text and "Москва" in text
        assert "Длительность: 60 мин" in text and "Дорога до: 0 мин" in text
        assert "Время прочитано из текста PDF." in text and "Почему ожидает" in text
        assert "Длительность взята из настроек категории." in text
        assert sent(session)[-1].protect_content is True
        assert not crops
        photo = labeled(session, "Фото фрагмента")
        await feed(bot, dispatcher, callback_query=callback(photo, sender=OWNER + 1))
        assert not crops
        await feed(bot, dispatcher, callback_query=callback(photo))
        images = [call for call in session.calls if isinstance(call, SendPhoto)]
        assert len(images) == 1 and images[0].protect_content is True
        assert images[0].photo.filename == "fragment.png"
        assert crops == [(reviews.item.id, reviews.item.key)]
        await feed(bot, dispatcher, callback_query=callback(durable_menu))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Отложить")))
        assert "Оставлено на проверке" in sent(session)[-1].text
        assert reviews.decisions == [] and reviews.corrections == []
    asyncio.run(scenario())


def test_review_card_one_tap_checks_full_key_owner_and_replay():
    async def scenario():
        reviews = Reviews()
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        confirm = labeled(session, "Подтвердить")
        await feed(bot, dispatcher, callback_query=callback(confirm, sender=OWNER + 1))
        assert not reviews.decisions
        reviews.item.key += "changed"
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert not reviews.decisions and "изменилась" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("/pending"))
        confirm = labeled(session, "Подтвердить")
        count = len(sent(session))
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert len(sent(session)) == count + 1
        assert sent(session)[-1].text == "Решение принято"
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, "approve")]
    asyncio.run(scenario())


def test_review_correction_previews_canonical_facts_before_single_use_confirmation():
    async def scenario():
        reviews = Reviews()
        service, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Уточнить / Исправить")))
        assert "обычным текстом" in sent(session)[-1].text
        proposal = "Встреча в субботу 17:30-21:30"
        await feed(bot, dispatcher, message=message(proposal, sender=OWNER + 1))
        await feed(bot, dispatcher, message=message(proposal))
        preview = sent(session)[-1].text
        assert "Каноническая категория" in preview and "Длительность: 45 мин" in preview
        assert "до: 5 мин; после: 10 мин" in preview and "Ничего не изменено" in preview
        assert service.calls == [] and reviews.corrections == []
        confirm = labeled(session, "Подтвердить исправление")
        await feed(bot, dispatcher, callback_query=callback(confirm, kind="group"))
        assert not reviews.corrections
        await feed(bot, dispatcher, callback_query=callback(confirm))
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert reviews.corrections == [(reviews.item.id, reviews.item.key, proposal, "synthetic-proposal-token")]
    asyncio.run(scenario())


def test_review_retries_free_text_when_detail_is_missing():
    class NeedsTime(Reviews):
        def prepare_correction(self, item, key, text):
            if text == "Встреча в субботу":
                raise OwnerError("Во сколько встреча?")
            return super().prepare_correction(item, key, text)

    async def scenario():
        reviews = NeedsTime()
        service, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Уточнить / Исправить")))
        await feed(bot, dispatcher, message=message("Встреча в субботу"))
        assert "Во сколько" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("Встреча в субботу 17:30–21:30"))
        assert labeled(session, "Подтвердить исправление")
        assert not service.calls and not reviews.corrections
    asyncio.run(scenario())


@pytest.mark.parametrize("escape", ["command", "expired"])
def test_review_correction_cannot_apply_after_escape_or_expiry(monkeypatch, escape):
    tick = [1.0]
    monkeypatch.setattr("app.owner_bot.monotonic", lambda: tick[0])

    async def scenario():
        reviews = Reviews()
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Уточнить / Исправить")))
        await feed(bot, dispatcher, message=message("категория | 13:00 | 13:45"))
        confirm = labeled(session, "Подтвердить исправление")
        if escape == "command":
            await feed(bot, dispatcher, message=message("/menu"))
        else:
            tick[0] += 301
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert reviews.corrections == []
    asyncio.run(scenario())


def test_review_push_approval_survives_restart_without_intermediate_card():
    async def scenario():
        reviews = Reviews()
        text, keyboard = review_notification(reviews.item)
        assert text.count("Проверка №") == 1 and "Только для владельца" in text
        controls = [item for row in keyboard.inline_keyboard for item in row]
        assert [item.text for item in controls].count("Подтвердить") == 1
        assert all(len(item.callback_data.encode()) <= 64 for item in controls)
        confirm = controls[0].callback_data
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        for control in controls:
            await feed(bot, dispatcher, callback_query=callback(control.callback_data, sender=OWNER + 1))
        assert session.calls == [] and not reviews.decisions
        # A newly built dispatcher has no in-memory token from the notification.
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert [call.text for call in sent(session)] == ["Решение принято"]
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, "approve")]
        assert "изменилась" in sent(session)[-1].text
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["key", "id", "delete", "unavailable"])
def test_review_push_rejects_stale_mismatched_or_nonadditive_approval(change):
    async def scenario():
        reviews = Reviews()
        _, keyboard = review_notification(reviews.item)
        confirm = keyboard.inline_keyboard[0][0].callback_data
        if change == "key":
            reviews.item.key += "changed"
        elif change == "id":
            reviews.item.id += 1
        else:
            reviews.item.action = "delete" if change == "delete" else None
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert not reviews.decisions
        assert "Решение принято" not in sent(session)[-1].text
    asyncio.run(scenario())


def test_review_one_tap_transaction_rejects_change_after_card_read():
    class ChangedReviews(Reviews):
        def decide(self, item, key, decision):
            self.item.key += "changed-during-approval"
            return super().decide(item, key, decision)

    async def scenario():
        reviews = ChangedReviews()
        _, keyboard = review_notification(reviews.item)
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, callback_query=callback(keyboard.inline_keyboard[0][0].callback_data))
        assert not reviews.decisions
        assert "недоступна" in sent(session)[-1].text
    asyncio.run(scenario())


def test_review_card_photo_survives_restart_and_leaves_approval_usable():
    async def scenario():
        reviews, crops = Reviews(), []
        _, session, _, bot, dispatcher = harness(
            planner_reviews=reviews, review_preview=lambda *args: crops.append(args) or b"synthetic-image")
        await feed(bot, dispatcher, message=message("/pending"))
        confirm, photo = labeled(session, "Подтвердить"), labeled(session, "Фото фрагмента")
        _, session, _, bot, dispatcher = harness(
            planner_reviews=reviews, review_preview=lambda *args: crops.append(args) or b"synthetic-image")
        await feed(bot, dispatcher, callback_query=callback(photo))
        assert crops == [(reviews.item.id, reviews.item.key)]
        assert len([call for call in session.calls if isinstance(call, SendPhoto)]) == 1
        assert not reviews.decisions
        await feed(bot, dispatcher, callback_query=callback(confirm))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, "approve")]
    asyncio.run(scenario())


def test_legacy_review_view_opens_current_card_and_stale_photo_is_rejected():
    async def scenario():
        reviews, crops = Reviews(), []
        _, keyboard = review_notification(reviews.item)
        confirm = keyboard.inline_keyboard[0][0].callback_data
        legacy_view = confirm.replace("review:approve:", "review:view:")
        photo = keyboard.inline_keyboard[1][0].callback_data
        next_card = keyboard.inline_keyboard[2][0].callback_data
        _, session, _, bot, dispatcher = harness(
            planner_reviews=reviews, review_preview=lambda *args: crops.append(args) or b"synthetic-image")
        await feed(bot, dispatcher, callback_query=callback(legacy_view))
        assert labeled(session, "Подтвердить") == confirm
        assert not reviews.decisions
        await feed(bot, dispatcher, callback_query=callback(next_card))
        assert reviews.browsed[-1] == ("ready", reviews.item.id, 1)
        reviews.item.key += "changed"
        await feed(bot, dispatcher, callback_query=callback(photo))
        assert not crops and "изменилась" in sent(session)[-1].text
    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["approve", "delete", "dismiss"])
def test_explicit_slash_review_decisions_still_require_confirmation(decision):
    async def scenario():
        reviews = Reviews()
        reviews.item.action = "delete" if decision == "delete" else "approve"
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message(f"/pending {reviews.item.id} {decision}"))
        assert not reviews.decisions and "Подтвердите изменение" in sent(session)[-1].text
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Подтвердить")))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, decision)]
    asyncio.run(scenario())


@pytest.mark.parametrize("decision,label", [("delete", "Отменить событие"), ("dismiss", "Отклонить")])
def test_destructive_review_card_actions_still_require_confirmation(decision, label):
    async def scenario():
        reviews = Reviews()
        reviews.item.action = "delete"
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        _, keyboard = review_notification(reviews.item)
        await feed(bot, dispatcher, callback_query=callback(keyboard.inline_keyboard[0][0].callback_data))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, label)))
        assert not reviews.decisions and "Подтвердите изменение" in sent(session)[-1].text
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Подтвердить")))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, decision)]
    asyncio.run(scenario())


def test_review_unknown_values_and_sections_do_not_offer_invalid_actions():
    async def scenario():
        reviews = Reviews()
        reviews.item.section = "clarify"
        reviews.item.action = None
        reviews.item.end = reviews.item.before = reviews.item.after = None
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        assert "Нужно уточнить" in sent(session)[-1].text
        assert reviews.browsed == [("ready", None, 1), ("clarify", None, 1)]
        assert "Длительность: неизвестна" in sent(session)[-1].text
        assert "Дорога до: неизвестно; после: неизвестно" in sent(session)[-1].text
        labels = [item.text for row in sent(session)[-1].reply_markup.inline_keyboard for item in row]
        assert "Подтвердить" not in labels and "Отменить событие" not in labels
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Следующая")))
        assert reviews.browsed[-1] == ("clarify", reviews.item.id, 1)
    asyncio.run(scenario())


@pytest.mark.parametrize("section", ["ready", "clarify", "import", None])
@pytest.mark.parametrize("entry", ["command", "menu"])
def test_pending_default_falls_back_but_explicit_sections_stay_empty(section, entry):
    async def scenario():
        reviews = Reviews()
        reviews.item.section = section
        reviews.item.action = "approve" if section == "ready" else None
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        if entry == "command":
            await feed(bot, dispatcher, message=message("/pending"))
        else:
            await feed(bot, dispatcher, callback_query=callback("menu:pending"))
        selected = ["ready", "clarify", "import"]
        expected = selected[:selected.index(section) + 1] if section else selected
        assert reviews.browsed == [(value, None, 1) for value in expected]
        if section:
            assert f"Проверка №{reviews.item.id}" in sent(session)[-1].text
            assert sent(session)[-1].protect_content is True
        else:
            assert sent(session)[-1].text == "Нет ожидающих предложений."
        empty_label = "Нужно уточнить" if section == "ready" else "Готово к решению"
        await feed(bot, dispatcher, callback_query=callback(labeled(session, empty_label)))
        assert sent(session)[-1].text == "В этом разделе нет записей."
    asyncio.run(scenario())


def test_clarify_notification_opens_editable_card_and_next_preserves_position():
    async def scenario():
        reviews, crops = Reviews(), []
        reviews.item.section = "clarify"
        reviews.item.action = None
        reviews.item.title = None
        reviews.item.end = None
        text, keyboard = review_notification(reviews.item)
        controls = [item for row in keyboard.inline_keyboard for item in row]
        assert "Категория не определена" in text
        assert not any(item.callback_data.startswith("review:approve:") for item in controls)
        _, session, _, bot, dispatcher = harness(
            planner_reviews=reviews, review_preview=lambda *args: crops.append(args))
        await feed(bot, dispatcher, callback_query=callback(controls[0].callback_data))
        assert labeled(session, "Уточнить / Исправить")
        next_card = next(item.callback_data for item in controls if item.text == "Следующая")
        await feed(bot, dispatcher, callback_query=callback(next_card))
        assert reviews.browsed[-1] == ("clarify", reviews.item.id, 1)
        assert not reviews.decisions and not crops
        assert not any(isinstance(call, SendPhoto) for call in session.calls)
    asyncio.run(scenario())


def test_review_navigation_and_defer_replace_the_bot_message():
    async def scenario():
        reviews, active, released = Reviews(), [], []
        _, session, _, bot, dispatcher = harness(
            planner_reviews=reviews, activate_review=active.append, defer_review=released.append)
        _, keyboard = review_notification(reviews.item)
        keys = {item.text: item.callback_data for row in keyboard.inline_keyboard for item in row}

        async def click(label):
            query = callback(keys[label])
            query["message"]["from"] = {"id": bot.id, "first_name": "Synthetic", "is_bot": True}
            await feed(bot, dispatcher, callback_query=query)

        await click("Следующая")
        await click("Отложить")
        edits = [request for request in session.calls if isinstance(request, EditMessageText)]
        assert len(edits) == 2 and edits[0].message_id == edits[1].message_id == 1
        assert "Оставлено на проверке" in edits[1].text
        assert active == released == [reviews.item.id]
        assert not sent(session) and not reviews.decisions
    asyncio.run(scenario())


def test_free_text_meeting_requires_confirmation_after_selecting_saturday():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        service.preview = lambda _: Preview(service.revision, "Суббота 17:30–21:30")
        await feed(bot, dispatcher, message=message("встреча в субботу 17:30-21:30"))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "2026-12-05")))
        assert not service.applied
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Подтвердить")))
        event, = service.applied
        assert event.title.casefold() == "встреча" and event.category is None
        assert event.times.start.isoformat() == "2026-12-05T17:30:00+03:00"
        assert event.times.end.isoformat() == "2026-12-05T21:30:00+03:00"
    asyncio.run(scenario())


def test_native_add_command_and_persistent_menu_help_need_no_calendar_preload():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/add"))
        assert "обычным текстом" in sent(session)[-1].text
        assert service.calls == []
        await feed(bot, dispatcher, message=message("/menu"))
        more = labeled(session, "Синхронизация и помощь")
        await feed(bot, dispatcher, callback_query=callback(more))
        assert labeled(session, "Состояние синхронизации") == "menu:sync"
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Главное меню")))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Сегодня")))
        assert "В этом диапазоне событий нет" in sent(session)[-1].text
    asyncio.run(scenario())
