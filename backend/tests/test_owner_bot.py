import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    SendMessage,
    SendPhoto,
)
from aiogram.types import Update

from app.calendar_domain import EventTiming, Span, free_spans, local_at
from app.meeting_requests import MeetingError
from app.owner_bot import build_dispatcher, review_notification
from app.owner_types import (
    AddEvents,
    Cancel,
    Move,
    OwnerEntry,
    OwnerError,
    Preview,
    Receipt,
    Times,
)
from app.planner_review import MissingReviewTime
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

    def categorize_created_events(self, change_id, choice):
        self.calls.append(("category", change_id, choice))
        return Receipt(change_id, "Категория выбрана")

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


def test_menu_no_longer_launches_mini_app():
    async def scenario():
        _, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/start"))
        controls = [button for row in sent(session)[-1].reply_markup.inline_keyboard for button in row]
        assert all(not button.web_app for button in controls)
        assert {"menu:change", "menu:pending"} <= {button.callback_data for button in controls}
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


def test_complete_message_with_two_dates_applies_one_batch_and_offers_one_undo():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/add"))
        await feed(bot, dispatcher, message=message("Семинар с 10:00 по 19:00 14 декабря и 15 декабря"))
        batch, = service.applied
        assert isinstance(batch, AddEvents)
        assert [(event.times.start.isoformat(), event.times.end.isoformat()) for event in batch.events] == [
            ("2026-12-14T10:00:00+03:00", "2026-12-14T19:00:00+03:00"),
            ("2026-12-15T10:00:00+03:00", "2026-12-15T19:00:00+03:00"),
        ]
        assert len(sent(session)) == 2
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Отменить изменение")))
        assert ("undo", 12) in service.calls
    asyncio.run(scenario())


def test_add_saves_spoken_hours_without_asking_again():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/add"))
        await feed(bot, dispatcher, message=message("14 декабря Синтетический семинар\nс 10 утра до 19 часов"))
        event, = service.applied
        assert event.title == "Синтетический семинар"
        assert event.times.start.isoformat() == "2026-12-14T10:00:00+03:00"
        assert event.times.end.isoformat() == "2026-12-14T19:00:00+03:00"
        assert len(sent(session)) == 2 and labeled(session, "Отменить изменение")
    asyncio.run(scenario())


def test_add_accepts_a_short_month_and_spoken_duration_without_followup():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/add"))
        await feed(bot, dispatcher, message=message("Синтетический семинар 6 дек в 15:00 на один час"))
        event, = service.applied
        assert event.title == "Синтетический семинар"
        assert event.times.start.isoformat() == "2026-12-06T15:00:00+03:00"
        assert event.times.end.isoformat() == "2026-12-06T16:00:00+03:00"
        assert len(sent(session)) == 2 and labeled(session, "Выбрать категорию")
    asyncio.run(scenario())


@pytest.mark.parametrize(("messages", "expected"), [
    (["Синтетическая встреча в 16-19", "12 декабря"], ["Укажите дату или день недели."]),
    (["Синтетическая встреча 12 декабря", "с 16 до 19 часов"], ["Укажите время начала и окончания."]),
    (["12 декабря", "16–19", "Синтетическая встреча"],
     ["Укажите название события и время начала и окончания.", "Укажите название события."]),
])
def test_add_keeps_draft_fields_across_messages(messages, expected):
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("/add"))
        for value in messages:
            await feed(bot, dispatcher, message=message(value))
        event, = service.applied
        assert event.title == "Синтетическая встреча"
        assert event.times.start.isoformat() == "2026-12-12T16:00:00+03:00"
        assert event.times.end.isoformat() == "2026-12-12T19:00:00+03:00"
        assert [response.text for response in sent(session)[1:-1]] == expected
        assert labeled(session, "Выбрать категорию")
    asyncio.run(scenario())


@pytest.mark.parametrize("reset", ["menu", "expired"])
def test_add_draft_does_not_apply_after_reset(monkeypatch, reset):
    async def scenario():
        timer = [1000]
        monkeypatch.setattr("app.owner_bot.monotonic", lambda: timer[0])
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("Синтетическая встреча в 16-19"))
        if reset == "menu":
            await feed(bot, dispatcher, message=message("/menu"))
        else:
            timer[0] += 301
        await feed(bot, dispatcher, message=message("12 декабря"))
        assert not service.applied
        assert "название события" in sent(session)[-1].text
    asyncio.run(scenario())


def test_add_offers_optional_category_menu_in_requested_order_and_keeps_undo():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("Синтетический семинар завтра 10:00–11:00"))
        assert len(service.applied) == 1
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Выбрать категорию")))
        markup = sent(session)[-1].reply_markup.inline_keyboard
        assert [item.text for row in markup for item in row] == [
            "Встреча", "Другое", "Зал", "Массаж", "Французский", "Психотерапия",
            "Работа на удалёнке", "Работа в офисе", "Косметолог", "Зубной", "Врач", "Путешествие",
            "Отменить изменение",
        ]
        select = labeled(session, "Встреча")
        await feed(bot, dispatcher, callback_query=callback(select))
        undo = labeled(session, "Отменить изменение")
        await feed(bot, dispatcher, callback_query=callback(select))
        assert service.calls.count(("category", 12, "meeting")) == 1 and len(service.applied) == 1
        await feed(bot, dispatcher, callback_query=callback(undo))
        assert ("undo", 12) in service.calls
    asyncio.run(scenario())


@pytest.mark.parametrize("count", [0, 1, 2, 26])
def test_delete_lists_each_event_and_only_cancels_the_clicked_one(count):
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        day = date(2026, 12, 12)
        event = Span(local_at(day, time(16)), local_at(day, time(17)))
        entries = [OwnerEntry(f"e{i + 1}", f"Synthetic {i + 1}", EventTiming(event, event), "sample")
                   for i in range(count)]
        service.events_for_day = lambda chosen: (service.revision, entries if chosen == day else [])
        if count == 1:
            await feed(bot, dispatcher, callback_query=callback("menu:delete"))
        else:
            await feed(bot, dispatcher, message=message("/delete"))
        assert "На какую дату" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("12 дек."))
        if not count:
            assert "событий нет" in sent(session)[-1].text and not service.applied
            return
        options = [button for answer in sent(session)[1:] for row in answer.reply_markup.inline_keyboard for button in row]
        assert [button.text for button in options] == [f"16:00–17:00 · Synthetic {i + 1}" for i in range(count)]
        assert all(answer.protect_content for answer in sent(session)[1:])
        chosen = options[-1].callback_data
        await feed(bot, dispatcher, callback_query=callback(chosen))
        assert service.applied == [Cancel(entries[-1].ref)]
        undo = labeled(session, "Отменить изменение")
        await feed(bot, dispatcher, callback_query=callback(chosen))
        assert service.applied == [Cancel(entries[-1].ref)]
        await feed(bot, dispatcher, callback_query=callback(undo))
        assert ("undo", 12) in service.calls
    asyncio.run(scenario())


def test_delete_buttons_do_not_apply_to_a_changed_calendar():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        span = Span(NOW, NOW + timedelta(hours=1))
        service.events_for_day = lambda _: (service.revision, [OwnerEntry("e1", "Synthetic", EventTiming(span, span), "sample")])
        await feed(bot, dispatcher, message=message("/delete"))
        await feed(bot, dispatcher, message=message("сегодня"))
        chosen, = buttons(session)
        service.revision += 1
        await feed(bot, dispatcher, callback_query=callback(chosen))
        assert not service.applied
        assert "Откройте /delete заново" in sent(session)[-1].text
    asyncio.run(scenario())


@pytest.mark.parametrize(("count", "change", "expected_start", "expected_end", "title"), [
    (1, "перенеси на 18:00", (12, 18), (12, 19), None),
    (2, "на 14 декабря с 15 до 17\nНазвание: Демонстрация", (14, 15), (14, 17), "Демонстрация"),
    (1, "закончится в 19:00", (12, 16), (12, 19), None),
    (1, "переименуй в Семинар", (12, 16), (12, 17), "Семинар"),
    (1, "на 14 декабря", (14, 16), (14, 17), None),
])
def test_change_preserves_unmentioned_fields_and_applies_one_text(count, change, expected_start, expected_end, title):
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        day = date(2026, 12, 12)
        span = Span(local_at(day, time(16)), local_at(day, time(17)))
        entries = [OwnerEntry(f"e{i}", f"Synthetic {i}", EventTiming(span, span), "sample") for i in range(count)]
        service.events_for_day = lambda chosen: (service.revision, entries if chosen == day else [])
        await feed(bot, dispatcher, message=message("/change"))
        assert "На какую дату" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("11 декабря"))
        assert "событий нет" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("12 декабря"))
        if count > 1:
            assert "Какое событие изменить?" in sent(session)[-1].text
            first, second = buttons(session)
            assert first != second
            await feed(bot, dispatcher, callback_query=callback(second))
        assert sent(session)[-1].reply_markup is None and f"Synthetic {count - 1}" in sent(session)[-1].text
        assert not service.applied
        await feed(bot, dispatcher, message=message(change))
        start = local_at(day.replace(day=expected_start[0]), time(expected_start[1]))
        end = local_at(day.replace(day=expected_end[0]), time(expected_end[1]))
        assert service.applied == [Move(entries[-1].ref, Times(start, end), title)]
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Отменить изменение")))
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


def test_duplicate_receipt_does_not_offer_undo_for_an_unrelated_change():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        service.apply = lambda *args, **kwargs: Receipt(0, "Уже есть.")
        await feed(bot, dispatcher, message=message("Семинар завтра 14:00–15:00"))
        result, = sent(session)
        assert result.text == "Уже есть." and result.reply_markup is None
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
        assert "Напишите другое время" in sent(session)[-1].text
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


def test_request_counter_accepts_plain_text_without_another_prompt():
    async def scenario():
        requests = Requests()
        _, session, _, bot, dispatcher = harness(meeting_requests=requests)
        await feed(bot, dispatcher, message=message("/requests 7"))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Предложить другое время")))
        await feed(bot, dispatcher, message=message("10 декабря с 16:00 по 17:00"))
        decision, = requests.decisions
        assert decision[:3] == (7, "counter", 3)
        assert decision[3].start.isoformat() == "2026-12-10T13:00:00+00:00"
        assert decision[3].end.isoformat() == "2026-12-10T14:00:00+00:00"
        assert "Бот ничего не отправил гостю" in sent(session)[-1].text
        assert sent(session)[-1].reply_markup is None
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
        return self.item if item == self.item.id and not (self.decisions or self.corrections) else None

    def browse(self, section, current=None, direction=1, *, now=None):
        self.browsed.append((section, current, direction))
        return self.card(self.item.id) if section == self.item.section else None

    def decide(self, item, key, decision):
        if item != self.item.id or key != self.item.key or self.decisions:
            raise OwnerError("Карточка изменилась.")
        self.decisions.append((item, key, decision))
        return "Решение принято"

    def apply_correction(self, item, key, text):
        if self.card(item) is None or key != self.item.key:
            raise OwnerError("Карточка изменилась.")
        self.corrections.append((item, key, text))
        return "Исправление принято"


def labeled(session, label):
    return next(item.callback_data for row in sent(session)[-1].reply_markup.inline_keyboard
                for item in row if item.text == label)


def test_pending_sends_one_protected_photo_with_date_reason_and_two_buttons():
    async def scenario():
        reviews, crops, shown = Reviews(), [], []
        _, session, _, bot, dispatcher = harness(
            planner_reviews=reviews, activate_review=shown.append,
            review_preview=lambda *args: crops.append(args) or b"synthetic-image")
        for data in ({"message": message("/pending", sender=OWNER + 1)},
                     {"callback_query": callback("menu:pending", kind="group")}):
            await feed(bot, dispatcher, **data)
        assert not session.calls and not crops
        await feed(bot, dispatcher, message=message("/pending"))
        image, = [call for call in session.calls if isinstance(call, SendPhoto)]
        assert not sent(session) and image.protect_content
        assert image.caption == "Четверг, 03.12.2026 13:00–14:00\nПочему ожидает: Нужно решение владельца"
        assert [item.text for row in image.reply_markup.inline_keyboard for item in row] == ["Уточнить", "Отклонить"]
        assert crops == [(reviews.item.id, reviews.item.key)]
        assert shown == [reviews.item.id]
    asyncio.run(scenario())


def test_pending_without_a_verified_crop_has_the_same_text_and_buttons():
    async def scenario():
        reviews = Reviews()
        reviews.item.end = reviews.item.title = None
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews, review_preview=lambda *_: None)
        await feed(bot, dispatcher, message=message("/pending"))
        card, = sent(session)
        assert card.protect_content
        assert card.text == "Четверг, 03.12.2026 13:00\nПочему ожидает: Нужно решение владельца"
        assert [item.text for row in card.reply_markup.inline_keyboard for item in row] == ["Уточнить", "Отклонить"]
        assert not any(isinstance(call, SendPhoto) for call in session.calls)
    asyncio.run(scenario())


def test_undated_import_diagnostic_has_no_unusable_clarify_button():
    reviews = Reviews()
    reviews.item.date, reviews.item.start, reviews.item.end = "2026-12", None, None
    reviews.item.action, reviews.item.can_edit = None, False
    text, markup = review_notification(reviews.item)
    assert text.startswith("2026-12\nПочему ожидает:")
    assert [button.text for row in markup.inline_keyboard for button in row] == ["Отклонить"]


def test_no_time_shows_weekday_without_guessing_a_time():
    reviews = Reviews()
    reviews.item.date, reviews.item.start, reviews.item.end = "2026-12-05", None, None
    text, _ = review_notification(reviews.item)
    assert text.splitlines()[0] == "Суббота, 05.12.2026"


def test_dismiss_is_one_press_requires_owner_and_rejects_stale_card():
    async def scenario():
        reviews = Reviews()
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        dismiss = labeled(session, "Отклонить")
        await feed(bot, dispatcher, callback_query=callback(dismiss, sender=OWNER + 1))
        reviews.item.key += "changed"
        await feed(bot, dispatcher, callback_query=callback(dismiss))
        assert not reviews.decisions and "изменилась" in sent(session)[-1].text
        await feed(bot, dispatcher, message=message("/pending"))
        dismiss = labeled(session, "Отклонить")
        await feed(bot, dispatcher, callback_query=callback(dismiss))
        await feed(bot, dispatcher, callback_query=callback(dismiss))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, "dismiss")]
    asyncio.run(scenario())


def test_free_text_clarification_applies_without_second_confirmation():
    class NeedsTime(Reviews):
        def apply_correction(self, item, key, text):
            if text == "Встреча в субботу":
                raise OwnerError("Во сколько встреча?")
            return super().apply_correction(item, key, text)

    async def scenario():
        reviews = NeedsTime()
        service, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Уточнить")))
        await feed(bot, dispatcher, message=message("Встреча в субботу"))
        assert "Во сколько" in sent(session)[-1].text
        proposal = "Встреча в субботу 17:30–21:30"
        await feed(bot, dispatcher, message=message(proposal, sender=OWNER + 1))
        assert not reviews.corrections
        await feed(bot, dispatcher, message=message(proposal))
        assert reviews.corrections == [(reviews.item.id, reviews.item.key, proposal)]
        assert sent(session)[-1].text == "Исправление принято" and sent(session)[-1].reply_markup is None
        assert not service.calls
    asyncio.run(scenario())


def test_end_only_reply_asks_for_missing_start_once_and_clears_used_buttons():
    class NeedsStart(Reviews):
        def apply_correction(self, item, key, text):
            if text == "встреча закончится в 21:30":
                raise MissingReviewTime("встреча", date(2026, 12, 5), None, time(21, 30))
            return super().apply_correction(item, key, text)

    async def scenario():
        reviews = NeedsStart()
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        query = callback(labeled(session, "Уточнить"))
        query["message"]["from"] = {"id": bot.id, "first_name": "Synthetic", "is_bot": True}
        query["message"]["reply_markup"] = sent(session)[-1].reply_markup.model_dump()
        await feed(bot, dispatcher, callback_query=query)
        await feed(bot, dispatcher, message=message("встреча закончится в 21:30"))
        assert sent(session)[-1].text == "Во сколько начинается событие?"
        count = len(sent(session))
        await feed(bot, dispatcher, message=message("без дополнительных вопросов"))
        assert len(sent(session)) == count and not reviews.corrections
        await feed(bot, dispatcher, message=message("в 17:30"))
        assert reviews.corrections == [(reviews.item.id, reviews.item.key, "встреча 2026-12-05 17:30–21:30")]
        edit, = [method for method in session.calls if isinstance(method, EditMessageReplyMarkup)]
        assert edit.message_id == query["message"]["message_id"] and edit.reply_markup is None
    asyncio.run(scenario())


@pytest.mark.parametrize("reply", ["начало 17:30, окончание 21:30", "17:30–21:30", "17:00",
                                  "закончится в 16\nкатегория - семинар", "закончится в 16"])
@pytest.mark.parametrize("clarify", [False, True])
def test_time_reply_applies_to_the_shown_card_without_category(reply, clarify):
    async def scenario():
        reviews = Reviews()
        service, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        if clarify:
            await feed(bot, dispatcher, callback_query=callback(labeled(session, "Уточнить")))
        await feed(bot, dispatcher, message=message(reply))
        assert reviews.corrections == [(reviews.item.id, reviews.item.key, reply)]
        assert not service.applied
        assert [x.text for x in sent(session)][-1] == "Исправление принято"
    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["approve", "dismiss", "clarify"])
def test_next_card_opens_after_a_decision_without_pending_command(decision):
    class TwoReviews(Reviews):
        def __init__(self):
            super().__init__()
            self.next = SimpleNamespace(**(vars(self.item) | {
                "id": 32, "key": "other-synthetic-key", "section": "clarify", "action": None,
                "reason": "Вторая запись в очереди",
            }))

        def browse(self, section, current=None, direction=1, *, now=None):
            if self.decisions or self.corrections:
                return self.next if section == self.next.section else None
            return super().browse(section, current, direction, now=now)

    async def scenario():
        reviews, active = TwoReviews(), []
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews, activate_review=active.append)
        await feed(bot, dispatcher, message=message("/pending"))
        if decision == "dismiss":
            await feed(bot, dispatcher, callback_query=callback(labeled(session, "Отклонить")))
        elif decision == "approve":
            await feed(bot, dispatcher, message=message("подтверждаю"))
        else:
            await feed(bot, dispatcher, callback_query=callback(labeled(session, "Уточнить")))
            await feed(bot, dispatcher, message=message("17:30–21:30"))
        assert active == [31, 32]
        assert "Вторая запись в очереди" in sent(session)[-1].text
        assert sum("Вторая запись в очереди" in item.text for item in sent(session)) == 1
        assert labeled(session, "Уточнить").startswith("review:clarify:32:")
    asyncio.run(scenario())


@pytest.mark.parametrize("escape", ["command", "expired", "stale"])
def test_clarification_does_not_apply_to_an_abandoned_or_stale_card(monkeypatch, escape):
    tick = [1.0]
    monkeypatch.setattr("app.owner_bot.monotonic", lambda: tick[0])

    async def scenario():
        reviews = Reviews()
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message("/pending"))
        await feed(bot, dispatcher, callback_query=callback(labeled(session, "Уточнить")))
        if escape == "command":
            await feed(bot, dispatcher, message=message("/menu"))
        elif escape == "expired":
            tick[0] += 301
        else:
            reviews.item.key += "changed"
        await feed(bot, dispatcher, message=message("Встреча в субботу 17:30–21:30"))
        assert not reviews.corrections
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


@pytest.mark.parametrize("decision,reply", [("approve", "подтверждаю"), ("delete", "удали событие")])
def test_durable_clarify_button_accepts_an_explicit_text_decision(decision, reply):
    async def scenario():
        reviews = Reviews()
        reviews.item.action = decision
        _, keyboard = review_notification(reviews.item)
        clarify = keyboard.inline_keyboard[0][0].callback_data
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, callback_query=callback(clarify))
        assert not reviews.decisions
        await feed(bot, dispatcher, message=message(reply))
        assert reviews.decisions == [(reviews.item.id, reviews.item.key, decision)]
        assert sent(session)[-1].reply_markup is None
    asyncio.run(scenario())


@pytest.mark.parametrize("section", ["ready", "clarify", "import", None])
@pytest.mark.parametrize("entry", ["command", "menu"])
def test_pending_falls_back_to_unresolved_entries_or_reports_empty(section, entry):
    async def scenario():
        reviews = Reviews()
        reviews.item.section = section
        reviews.item.action = "approve" if section == "ready" else None
        reviews.item.can_edit = section in {"ready", "clarify"}
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        if entry == "command":
            await feed(bot, dispatcher, message=message("/pending"))
        else:
            await feed(bot, dispatcher, callback_query=callback("menu:pending"))
        selected = ["ready", "clarify"]
        expected = selected[:selected.index(section) + 1] if section in selected else selected
        assert reviews.browsed == [(value, None, 1) for value in expected]
        if section in selected:
            assert "Почему ожидает:" in sent(session)[-1].text
            assert sent(session)[-1].protect_content is True
        else:
            assert sent(session)[-1].text == "Нет ожидающих предложений."
            assert sent(session)[-1].reply_markup is None
    asyncio.run(scenario())


def test_direct_pending_command_cannot_reopen_blank_card():
    async def scenario():
        reviews = Reviews()
        reviews.item.action = None
        reviews.item.start = reviews.item.end = reviews.item.title = None
        reviews.item.has_visible_note = False
        _, session, _, bot, dispatcher = harness(planner_reviews=reviews)
        await feed(bot, dispatcher, message=message(f"/pending {reviews.item.id}"))
        assert sent(session)[-1].text == "Карточка уже обработана или не найдена."
        assert sent(session)[-1].reply_markup is None
    asyncio.run(scenario())


def test_free_text_meeting_is_saved_on_the_stated_weekday_without_confirmation():
    async def scenario():
        service, session, _, bot, dispatcher = harness()
        await feed(bot, dispatcher, message=message("встреча в субботу 17:30-21:30"))
        event, = service.applied
        assert event.title.casefold() == "встреча" and event.category is None
        assert event.times.start.isoformat() == "2026-12-05T17:30:00+03:00"
        assert event.times.end.isoformat() == "2026-12-05T21:30:00+03:00"
        assert labeled(session, "Отменить изменение")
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
