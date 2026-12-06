"""Private Telegram UI; transport lifecycle belongs to the owner worker."""
from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING, Any

from aiogram import BaseMiddleware, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)
from sqlalchemy.exc import SQLAlchemyError

from app.calendar_domain import MOSCOW, Span, local_at
from app.meeting_requests import MeetingError
from app.owner_service import TELEGRAM_EVENT_CATEGORIES
from app.owner_text import (
    HELP,
    TIME_INTERVAL_PATTERN,
    EventText,
    Parsed,
    event_change,
    event_text,
    pages,
    parse,
)
from app.owner_types import AddEvent, AddEvents, Cancel, OwnerError
from app.planner_review import (
    MissingReviewTime,
    labeled_review_text,
    review_needs_decision,
)

if TYPE_CHECKING:
    from app.meeting_requests import MeetingRequest, MeetingRequests
    from app.owner_service import OwnerService
    from app.owner_types import OwnerEntry
    from app.planner_review import PlannerReviews, ReviewCard


@dataclass(frozen=True, slots=True)
class _Pending:
    expires: float
    kind: str
    value: Any
    group: str = ""


@dataclass(frozen=True, slots=True)
class _ReviewEdit:
    expires: float
    item: int
    key: str
    message: Message | None
    missing: MissingReviewTime | None = None
    question: str | None = None


@dataclass(frozen=True, slots=True)
class _CounterDraft:
    expires: float
    item: int
    version: int
    day: date


@dataclass(frozen=True, slots=True)
class _EventSelection:
    expires: float
    token: str
    revision: int
    operation: str
    entries: tuple[OwnerEntry, ...]


@dataclass(frozen=True, slots=True)
class _EventEdit:
    expires: float
    revision: int
    entry: OwnerEntry


class _PrivateOwner(BaseMiddleware):
    """Guard the Update root, including unregistered and forged update types."""

    def __init__(self, owner_id: int, lock: asyncio.Lock | None = None):
        self.owner_id = owner_id
        self.lock = lock if lock is not None else asyncio.Lock()

    async def __call__(self, handler, event: Update, data: dict):
        if event.message is not None:
            message = event.message
            sender = message.from_user
            if message.forward_origin is not None or message.sender_chat is not None:
                return None
        elif event.callback_query is not None:
            callback = event.callback_query
            sender = callback.from_user
            if not isinstance(callback.message, Message) or callback.message.date.timestamp() == 0:
                return None
            message = callback.message
        else:
            return None
        if sender is None or sender.id != self.owner_id or message.chat.type != "private" or message.chat.id != self.owner_id:
            return None
        async with self.lock:
            return await handler(event, data)


def _review_key(key: str) -> str:
    return sha256(key.encode()).hexdigest()[:16]


_WEEKDAY = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def review_notification(card: ReviewCard) -> tuple[str, InlineKeyboardMarkup]:
    start = card.start.astimezone(MOSCOW) if card.start else None
    end = card.end.astimezone(MOSCOW) if card.end else None
    day = start.date() if start else date.fromisoformat(card.date) if len(card.date) == 10 else None
    timing = f"{_WEEKDAY[day.weekday()].capitalize()}, {day:%d.%m.%Y}" if day else card.date
    if start:
        timing += f" {start:%H:%M}"
    if end:
        timing += f"–{end:%H:%M}" if day == end.date() else (
            f" — {_WEEKDAY[end.weekday()]}, {end:%d.%m.%Y %H:%M}")
    suffix = f"{card.id}:{_review_key(card.key)}"
    controls = []
    if card.action or card.can_edit:
        controls.append(InlineKeyboardButton(text="Уточнить", callback_data=f"review:clarify:{suffix}"))
    controls.append(InlineKeyboardButton(text="Отклонить", callback_data=f"review:dismiss:{suffix}"))
    return f"{timing}\nПочему ожидает: {card.reason}", InlineKeyboardMarkup(inline_keyboard=[controls])


def build_dispatcher(
    service: OwnerService,
    *,
    owner_id: int,
    public_url: str,
    started: Callable[[], None],
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    unverified_years: Callable[[Span], tuple[int, ...]] | None = None,
    sync_status: Callable[[], str] | None = None,
    sync_reprocess: Callable[[], str] | None = None,
    meeting_requests: MeetingRequests | None = None,
    planner_reviews: PlannerReviews | None = None,
    review_preview: Callable[[int, str], bytes | None] | None = None,
    activate_review: Callable[[int], None] | None = None,
    review_lock: asyncio.Lock | None = None,
) -> Dispatcher:
    """Build an owner-only dispatcher with version-bound review actions.

    Other mutations use ephemeral, single-use 5-minute buttons. `clock` returns an
    aware instant; monotonic time bounds those buttons independently of wall clock
    corrections. Services atomically revalidate every mutation against current state.
    """
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(_PrivateOwner(owner_id, review_lock))
    pending: dict[str, _Pending] = {}
    editing: _ReviewEdit | None = None
    offered: _ReviewEdit | None = None
    counter: _CounterDraft | None = None
    event_draft: tuple[float, EventText] | None = None
    event_date_request: tuple[str, float] | None = None
    event_selection: _EventSelection | None = None
    event_edit: _EventEdit | None = None

    def button(label: str, kind: str, value: Any) -> InlineKeyboardButton:
        now = monotonic()
        for key in tuple(pending):
            if pending[key].expires <= now:
                del pending[key]
        # Bound abandoned keyboards without retaining any durable private text.
        if len(pending) >= 128:
            del pending[next(iter(pending))]
        token = secrets.token_urlsafe(16)
        pending[token] = _Pending(now + 300, kind, value)
        return InlineKeyboardButton(text=label, callback_data="owner:" + token)

    async def send(message: Message, text: str, buttons: list[InlineKeyboardButton] | None = None,
                   *, protect: bool = False, columns: int = 1):
        if buttons:
            group = secrets.token_urlsafe(16)
            for item in buttons:
                if item.callback_data and item.callback_data.startswith("owner:"):
                    token = item.callback_data[6:]
                    pending[token] = replace(pending[token], group=group)
        chunks = pages(text)
        for index, chunk in enumerate(chunks):
            keyboard = (InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + columns]
                                                               for i in range(0, len(buttons), columns)])
                        if buttons and index == len(chunks) - 1 else None)
            await message.answer(chunk, parse_mode=None, reply_markup=keyboard,
                                 protect_content=protect,
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))

    def menu_buttons() -> list[InlineKeyboardButton]:
        return [
            InlineKeyboardButton(text=label, callback_data="menu:" + command)
            for label, command in (
                ("Проверить расписание", "pending"), ("Добавить", "add"),
                ("Изменить", "change"), ("Удалить", "delete"),
                ("Сегодня", "today"), ("Заявки", "requests"),
                ("Синхронизация и помощь", "more"),
            )
        ]

    async def show_review(message: Message, *, report_empty: bool = True):
        if planner_reviews is None:
            await send(message, "Проверка расписания временно недоступна.")
            return
        for section in ("ready", "clarify"):
            card = await asyncio.to_thread(planner_reviews.browse, section, now=clock())
            if card is not None:
                await review_card(message, card)
                return
        if report_empty:
            await send(message, "Нет ожидающих предложений.")

    async def review_result(message: Message, result: str):
        await send(message, result, protect=True)
        await show_review(message, report_empty=False)

    async def review_card(message: Message, card: ReviewCard):
        nonlocal offered, counter
        counter = None
        caption, keyboard = review_notification(card)
        image = (await asyncio.to_thread(review_preview, card.id, card.key)
                 if card.can_preview and review_preview is not None else None)
        if image is not None:
            shown = await message.answer_photo(BufferedInputFile(image, filename="fragment.png"), caption=caption,
                                               parse_mode=None, reply_markup=keyboard, protect_content=True)
        else:
            shown = await message.answer(caption, parse_mode=None, reply_markup=keyboard, protect_content=True)
        offered = (_ReviewEdit(monotonic() + 300, card.id, card.key, shown if isinstance(shown, Message) else None)
                   if card.can_edit or card.action else None)
        if activate_review is not None and offered is not None:
            await asyncio.to_thread(activate_review, card.id)

    async def close_buttons(message: Message | None):
        if (message is not None and message.reply_markup is not None and message.from_user is not None
                and message.from_user.id == message.bot.id):
            try:
                await message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                # The original card may have been deleted. Its decision is still final.
                pass

    async def receipt(message: Message, value, *, choose_category: bool = False):
        controls = []
        if value.change_id:
            if choose_category:
                controls.append(button("Выбрать категорию", "category-menu", value.change_id))
            controls.append(button("Отменить изменение", "undo", value.change_id))
        await send(message, value.text, controls, protect=True)

    def window(kind: str) -> Span:
        now = clock().astimezone(MOSCOW)
        first = now.date()
        if kind == "month":
            first = first.replace(day=1)
            last = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            last = first + timedelta(days=1)
        return Span(local_at(first), local_at(last))

    def stamp(value: datetime) -> str:
        return value.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M")

    def request_details(item: MeetingRequest) -> str:
        username = item.telegram_username
        # Never construct a contact URL from arbitrary guest-supplied text.
        contact = f"https://t.me/{username}" if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username) else "некорректный username"
        return (
            f"Заявка №{item.id} · {item.status} · версия {item.version}\n"
            f"{stamp(item.start)} — {stamp(item.end)} (Москва)\n"
            f"Имя: {item.name}\nTelegram: @{username} (личность не проверена)\n"
            f"Комментарий:\n{item.comment or '—'}\n\n"
            + ("Внимание: интервал конфликтует с текущим расписанием. Выберите другое время.\n" if item.conflict else "")
            + f"Связаться с человеком: {contact}\nБот не отправляет сообщения гостю."
        )

    async def counter_result(message: Message, item: int, version: int, span: Span):
        updated = await asyncio.to_thread(meeting_requests.decide, item, "counter", expected=version, counter=span)
        await send(message, request_details(updated) +
                   f"\n\nТекст для копирования:\nПредлагаю встретиться {stamp(updated.start)} — {stamp(updated.end)} "
                   "(Москва).\nВремя не забронировано. Бот ничего не отправил гостю.", protect=True)


    async def requests(message: Message, values: tuple[str, ...]):
        if meeting_requests is None:
            await send(message, "Заявки временно недоступны.")
            return
        usage = "Формат: /requests [page N], /requests ID или /requests ID counter YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM (Москва)."
        if len(values) == 1 or (len(values) == 3 and values[1] == "page"):
            page = int(values[2]) if len(values) == 3 else 1
            if page < 1:
                raise OwnerError("Номер страницы начинается с 1.")
            items = await asyncio.to_thread(meeting_requests.list_open, page - 1)
            lines = [f"Открытые заявки · страница {page} (Москва). /requests page N — другая страница."]
            lines.extend(
                f"/requests {item.id} · {item.status}\n{stamp(item.start)} — {stamp(item.end)}\n"
                f"{item.name} · @{item.telegram_username}" + ("\nВнимание: конфликт." if item.conflict else "")
                for item in items
            )
            if not items:
                lines.append("Открытых заявок на этой странице нет.")
            await send(message, "\n\n".join(lines))
            return
        if len(values) not in {2, 5} or not values[1].isascii() or not values[1].isdigit() or int(values[1]) < 1:
            raise OwnerError(usage)
        item = await asyncio.to_thread(meeting_requests.get, int(values[1]))
        if len(values) == 5:
            if values[2] != "counter" or any(not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", v) for v in values[3:]):
                raise OwnerError(usage)
            span = Span(*(datetime.fromisoformat(v).replace(tzinfo=MOSCOW) for v in values[3:]))
            await send(message, request_details(item) + f"\n\nПодтвердите другое время:\n{stamp(span.start)} — {stamp(span.end)} (Москва).\nВремя не резервируется; текст для гостя появится после подтверждения.", [
                button("Подтвердить другое время", "request-decide", (item.id, "counter", item.version, span)),
                button("Не применять", "dismiss", None),
            ])
            return
        controls = [
            button("Принять", "request-confirm", (item.id, "accept", item.version)),
            button("Отклонить", "request-confirm", (item.id, "decline", item.version)),
            button("Предложить другое время", "request-counter", (item.id, item.version, item.start.astimezone(MOSCOW).date())),
        ] if item.status in {"pending", "counterproposed"} else None
        await send(message, request_details(item), controls)

    def event_label(entry: OwnerEntry, *, compact: bool = False) -> str:
        start = entry.timing.event.start.astimezone(MOSCOW)
        end = entry.timing.event.end.astimezone(MOSCOW)
        stamps = (f"{start:%H:%M}–{end:%H:%M}" if compact and start.date() == end.date()
                  else f"{start:%d.%m %H:%M}–{end:%d.%m %H:%M}")
        title = " ".join(entry.title.split())
        if compact and len(title) > 48:
            title = title[:47].rstrip() + "…"
        return f"{stamps} · {title}"

    async def open_event_edit(message: Message, entry: OwnerEntry, revision: int):
        nonlocal event_edit
        event_edit = _EventEdit(monotonic() + 300, revision, entry)
        await send(message, event_label(entry) + "\nЧто изменить? Например: «на 18:00», «на 14 декабря» или «переименуй в Семинар».",
                   protect=True)

    async def choose_event(message: Message, operation: str, value: str):
        nonlocal event_date_request, event_selection
        today = clock().astimezone(MOSCOW).date()
        fields = event_text(value, reference=today)
        if fields.title or fields.start is not None or len(fields.days) > 1 or (
                fields.day is None and fields.weekday is None):
            await send(message, "Укажите один день, например «12 декабря».")
            return
        day = fields.day or (today + timedelta(days=(fields.weekday - today.weekday()) % 7))
        revision, entries = await asyncio.to_thread(service.events_for_day, day)
        label = f"{_WEEKDAY[day.weekday()].capitalize()}, {day:%d.%m.%Y}"
        if not entries:
            await send(message, f"{label}: событий нет. Можно указать другую дату.", protect=True)
            return
        event_date_request = None
        if operation == "change" and len(entries) == 1:
            await open_event_edit(message, entries[0], revision)
            return
        token = secrets.token_urlsafe(12)
        event_selection = _EventSelection(monotonic() + 300, token, revision, operation, tuple(entries))
        prompt = ("Какое событие изменить?" if operation == "change" else
                  "Удалить это событие?" if len(entries) == 1 else "Нажмите на событие, которое нужно удалить.")
        for offset in range(0, len(entries), 25):
            buttons = []
            for index in range(offset, min(offset + 25, len(entries))):
                buttons.append([InlineKeyboardButton(text=event_label(entries[index], compact=True),
                                                     callback_data=f"event:{token}:{index}")])
            await message.answer(f"{label}. {prompt}", parse_mode=None, protect_content=True,
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    async def query(message: Message, values: tuple[str, ...]):
        nonlocal event_date_request
        kind = values[0]
        if kind == "start":
            await asyncio.to_thread(started)
            await send(message, "Подписка на сводки включена: 10:00 — сегодня, 22:00 — завтра (Москва). Напоминаний перед событиями нет.\n\nМеню владельца. /menu — открыть снова.", menu_buttons())
        elif kind == "menu":
            await send(message, "Меню владельца", menu_buttons())
        elif kind == "help":
            await send(message, HELP)
        elif kind in {"delete", "change"}:
            event_date_request = (kind, monotonic() + 300)
            prompt = ("На какую дату удалить событие?" if kind == "delete" else
                      "На какую дату изменить событие?")
            await send(message, prompt + " Например, «12 декабря».")
        elif kind == "link":
            await send(message, "Публичный календарь (без названий):\n" + public_url)
        elif kind == "requests":
            await requests(message, values)
        elif kind == "sync" and len(values) == 1 and sync_status is not None:
            await send(message, await asyncio.to_thread(sync_status))
        elif values == ("sync", "reprocess") and sync_reprocess is not None:
            await send(message, await asyncio.to_thread(sync_reprocess))
        elif kind == "sync" and len(values) > 1:
            raise OwnerError("Формат: /sync или /sync reprocess.")
        elif kind == "pending" and planner_reviews is not None:
            if len(values) == 1:
                await show_review(message)
            elif len(values) in (2, 3) and re.fullmatch(r"[1-9][0-9]{0,17}", values[1]):
                card = await asyncio.to_thread(planner_reviews.card, int(values[1]))
                if card is None or not review_needs_decision(card):
                    raise OwnerError("Карточка уже обработана или не найдена.")
                if len(values) == 2:
                    await review_card(message, card)
                elif values[2] == "dismiss" or values[2] == card.action:
                    await send(message, review_notification(card)[0] + "\n\nПодтвердите изменение.",
                               [button("Подтвердить", "review-decide", (card.id, card.key, values[2])),
                                button("Не применять", "dismiss", None)], protect=True)
                else:
                    raise OwnerError("Это действие недоступно для карточки.")
            else:
                raise OwnerError("Откройте /pending и выберите действие в карточке.")
        elif kind in {"pending", "sync"}:
            await send(message, "Эта функция ещё не подключена на текущем этапе. /help — доступные команды.")
        elif kind in {"today", "month"}:
            chosen = window(kind)
            entries = await asyncio.to_thread(service.snapshot, chosen)
            lines = ["Расписание, Москва:"]
            if unverified_years:
                years = unverified_years(chosen)
                if years:
                    lines.append("Внимание: производственный календарь не подтверждён для лет: " + ", ".join(map(str, years)))
            for entry in entries:
                event = entry.timing.event
                day = event.start.astimezone(MOSCOW).date()
                lines.append(f"{entry.ref} · {entry.title}\n{_WEEKDAY[day.weekday()].capitalize()}, {stamp(event.start)} — {stamp(event.end)}")
            if not entries:
                lines.append("В этом диапазоне событий нет.")
            await send(message, "\n\n".join(lines))
        elif kind == "free":
            today = clock().astimezone(MOSCOW).date()
            monday = today - timedelta(days=today.weekday())
            chosen, minutes, evening = Span(local_at(monday), local_at(monday + timedelta(days=7))), 30, False
            if len(values) == 2:
                minutes = int(values[1])
            elif len(values) in {3, 4}:
                chosen = Span(local_at(date.fromisoformat(values[1])), local_at(date.fromisoformat(values[2]) + timedelta(days=1)))
                if len(values) == 4:
                    evening = values[3] == "evening"
                    minutes = 30 if evening else int(values[3])
            elif len(values) != 1:
                raise OwnerError("Формат: /free [YYYY-MM-DD YYYY-MM-DD] [минуты].")
            if minutes <= 0 or chosen.end - chosen.start > timedelta(days=100):
                raise OwnerError("Укажите положительную длительность и диапазон не длиннее 100 дней.")
            now = clock().astimezone(MOSCOW)
            if chosen.end <= now:
                await send(message, "В этом диапазоне будущего времени нет.")
                return
            chosen = Span(max(chosen.start, now), chosen.end)
            spans = await asyncio.to_thread(service.free, chosen, minutes)
            if evening:
                clipped = []
                for span in spans:
                    local = span.start.astimezone(MOSCOW)
                    evening_day = local.date() - (timedelta(days=1) if local.time() < time(1) else timedelta())
                    lower = max(span.start, local_at(evening_day, time(18)))
                    if span.end - lower >= timedelta(minutes=minutes):
                        clipped.append(Span(lower, span.end))
                spans = clipped
            await send(message, "Свободно, Москва" + (" (вечер — с 18:00)" if evening else "") + ":\n" + ("\n".join(f"{stamp(s.start)} — {stamp(s.end)}" for s in spans) or "Подходящих интервалов нет."))
        elif kind == "trips":
            entries = await asyncio.to_thread(service.trips)
            await send(message, "Поездки, Москва:\n" + ("\n\n".join(f"{e.ref} · {e.title}\n{stamp(e.timing.event.start)} — {stamp(e.timing.event.end)}" for e in entries) or "Нет поездок."))
        elif kind == "rules":
            categories = await asyncio.to_thread(service.catalog)
            lines = [f"{c.key} · {c.name}" + (f": {c.duration} мин" if c.duration else "") +
                     (" · не блокирует время" if not c.blocking else "") for c in categories]
            await send(message, "Категории:\n" + ("\n".join(lines) or "Нет категорий.") + "\n/rules set — формат в /help.")
        elif kind == "routine":
            rules = await asyncio.to_thread(service.rules)
            await send(message, "Повторения:\n" + ("\n".join(f"{r.key} · {r.category} · дни {','.join(str(d) for d in sorted(r.weekdays))} · {r.start:%H:%M}—{r.end:%H:%M} · {r.mode}; отпуск: {'пропуск' if r.skip_vacation else 'сохранить'}; поездки: {r.trip_policy}; {r.valid_from or 'без начала'} — {r.valid_through or 'без конца'}" for r in rules) or "Нет повторений.") + "\n/routine set — формат в /help. /routine cancel KEY YYYY-MM-DD — отменить серию с даты.")
        elif kind == "undo":
            if len(values) > 2:
                raise OwnerError("Формат: /undo [ID изменения].")
            await receipt(message, await asyncio.to_thread(service.undo, int(values[1]) if len(values) == 2 else None))

    async def action(message: Message, value):
        preview = await asyncio.to_thread(service.preview, value)
        addition = isinstance(value, (AddEvent, AddEvents))
        if preview.requires_confirmation and not addition:
            await send(message, preview.text + "\nПодтвердите изменение.",
                       [button("Подтвердить", "apply", (value, preview.revision)), button("Не применять", "dismiss", None)],
                       protect=True)
        else:
            result = await asyncio.to_thread(service.apply, value, expected=preview.revision, confirmed=addition)
            await receipt(message, result, choose_category=addition)

    async def parsed(message: Message, value: Parsed):
        nonlocal event_draft
        if value.event_draft is not None:
            event_draft = (monotonic() + 300, value.event_draft)
        else:
            event_draft = None
        if value.query is not None:
            await query(message, value.query)
        elif value.question is not None:
            await send(message, value.question, [button(label, "text", text) for label, text in value.choices])
        elif value.action is not None:
            await action(message, value.action)

    async def text(message: Message, value: str):
        nonlocal editing, offered, counter, event_draft, event_date_request, event_selection, event_edit
        value = value.strip()
        intent = value.casefold().rstrip(".!")
        decision = "approve" if intent in {"подтверждаю", "всё верно", "все верно"} else (
            "delete" if intent in {"удали событие", "удалить событие", "отмени событие"} else None)
        if value.startswith("/"):
            editing = offered = counter = None
            event_draft = None
            event_date_request = event_selection = event_edit = None
        elif event_date_request is not None:
            operation, deadline = event_date_request
            if deadline > monotonic():
                await choose_event(message, operation, value)
            else:
                event_date_request = None
                await send(message, f"Запрос устарел. Откройте /{operation} заново.")
            return
        elif event_edit is not None:
            if event_edit.expires <= monotonic():
                event_edit = None
                await send(message, "Редактирование устарело. Откройте /change заново.")
            else:
                mutation = event_change(value, event_edit.entry, reference=clock().astimezone(MOSCOW).date())
                result = await asyncio.to_thread(service.apply, mutation, expected=event_edit.revision, confirmed=True)
                event_edit = None
                await receipt(message, result)
            return
        elif editing is None and offered is not None and offered.expires > monotonic():
            reply = message.reply_to_message
            if (decision is not None or labeled_review_text(value) is not None
                    or re.fullmatch(TIME_INTERVAL_PATTERN, value, re.I)
                    or (reply is not None and offered.message is not None
                        and reply.message_id == offered.message.message_id)):
                editing = offered
        if editing is not None:
            draft = editing
            if draft.expires <= monotonic() or planner_reviews is None:
                editing = None
                await send(message, "Уточнение устарело. Откройте /pending заново.")
                return
            if draft.missing is not None:
                completed = draft.missing.complete(value)
                if completed is not None:
                    value = completed
                elif decision is None and labeled_review_text(value) is None and value.count(":") < 2:
                    return
            item, key = draft.item, draft.key
            try:
                if decision is not None:
                    card = await asyncio.to_thread(planner_reviews.card, item)
                    if card is None or card.key != key or card.action != decision:
                        raise OwnerError("Такое решение недоступно для этой записи.")
                    result = await asyncio.to_thread(planner_reviews.decide, item, key, decision)
                else:
                    result = await asyncio.to_thread(planner_reviews.apply_correction, item, key, value)
            except OwnerError as exc:
                question = str(exc)
                missing = exc.with_traceback(None) if isinstance(exc, MissingReviewTime) else draft.missing
                editing = replace(draft, question=question, missing=missing)
                if question != draft.question:
                    await send(message, question, protect=True)
                return
            editing = offered = None
            await close_buttons(draft.message)
            await review_result(message, result)
            return
        if counter is not None and meeting_requests is not None:
            draft = counter
            if draft.expires <= monotonic():
                counter = None
                await send(message, "Предложение устарело. Откройте заявку снова.")
                return
            fields = event_text(value, reference=clock().astimezone(MOSCOW).date())
            if fields.start is None or fields.end is None:
                await send(message, "Во сколько начать и закончить встречу?")
                return
            if len(fields.days) > 1:
                await send(message, "Для заявки нужен один день.")
                return
            day = fields.day or (draft.day if fields.weekday is None else (
                draft.day + timedelta(days=(fields.weekday - draft.day.weekday()) % 7)))
            start = local_at(day, fields.start)
            end = local_at(day + timedelta(days=fields.end < fields.start), fields.end)
            await counter_result(message, draft.item, draft.version, Span(start, end))
            counter = None
            return
        command = value.split(maxsplit=1)[0].split("@")[0] if value else ""
        if command == "/menu":
            await query(message, ("menu",))
            return
        if command == "/add" and len(value.split()) == 1:
            await send(message, "Напишите событие обычным текстом: например, «встреча в субботу 17:30–21:30».")
            return
        # Commands need no private calendar preload; natural text resolves references
        # over a bounded current-month + two-month range, or today's occurrences.
        categories = await asyncio.to_thread(service.catalog) if value.startswith(("/add", "/edit", "/rules ")) or not value.startswith("/") else ()
        entries = ()
        if not value.startswith("/"):
            current = window("month")
            last = current.end
            for _ in range(2):
                last = (last.replace(day=28) + timedelta(days=4)).replace(day=1)
            entries = await asyncio.to_thread(service.snapshot, Span(current.start, last))
        draft = event_draft[1] if event_draft is not None and event_draft[0] > monotonic() else None
        await parsed(message, parse(value, now=clock(), categories=tuple(categories), entries=tuple(entries), event_draft=draft))

    @dispatcher.message()
    async def handle_message(message: Message):
        try:
            if message.voice is not None or message.audio is not None:
                await send(message, "Аудио не скачивается и не распознаётся. Пришлите текст; /help — форматы.")
            elif message.text is not None:
                await text(message, message.text)
            else:
                await send(message, "Поддерживается только текст. /help — форматы.")
        except MeetingError as exc:
            await send(message, exc.message)
        except OwnerError as exc:
            await send(message, str(exc))
        except SQLAlchemyError:
            await send(message, "Календарь временно недоступен. Повторите команду позже.")
        except (ValueError, OverflowError):
            await send(message, "Проверьте даты, время и числовые поля. /help — форматы.")

    @dispatcher.callback_query()
    async def handle_callback(callback: CallbackQuery):
        nonlocal editing, offered, counter, event_draft, event_date_request, event_selection, event_edit
        # Authentication is already done at the Update middleware, never by payload.
        await callback.answer()
        message = callback.message
        if not isinstance(message, Message):
            return
        payload = callback.data or ""
        if payload.startswith("menu:"):
            editing = offered = counter = None
            event_draft = None
            event_date_request = event_selection = event_edit = None
            command = payload[5:]
            if command == "add":
                await send(message, "Напишите событие обычным текстом: например, «встреча в субботу 17:30–21:30».")
            elif command == "more":
                await send(message, "Синхронизация и помощь", [
                    InlineKeyboardButton(text=label, callback_data="menu:" + value)
                    for label, value in (("Состояние синхронизации", "sync"), ("Помощь", "help"), ("Главное меню", "menu"))
                ])
            elif command in {"today", "pending", "requests", "sync", "help", "menu", "delete", "change"}:
                await handle_message(message.model_copy(update={"text": "/" + command}))
            return
        if match := re.fullmatch(r"event:([A-Za-z0-9_-]{16}):([0-9]{1,9})", payload):
            draft = event_selection
            index = int(match[2])
            if draft is None or draft.token != match[1] or draft.expires <= monotonic() or index >= len(draft.entries):
                await close_buttons(message)
                await send(message, "Кнопка устарела. Начните заново из меню.")
                return
            event_selection = None
            await close_buttons(message)
            entry = draft.entries[index]
            if draft.operation == "change":
                await open_event_edit(message, entry, draft.revision)
                return
            try:
                result = await asyncio.to_thread(service.apply, Cancel(entry.ref),
                                                 expected=draft.revision, confirmed=True)
            except OwnerError:
                await send(message, "Событие больше не совпадает с показанным. Откройте /delete заново.", protect=True)
            except SQLAlchemyError:
                await send(message, "Календарь временно недоступен. Повторите /delete позже.", protect=True)
            else:
                await receipt(message, result)
            return
        if match := re.fullmatch(r"review:(clarify|dismiss|approve|view|photo|next|defer):([1-9][0-9]{0,18}):([0-9a-f]{16})", payload):
            if planner_reviews is None:
                await send(message, "Проверка расписания временно недоступна.")
                return
            try:
                card = await asyncio.to_thread(planner_reviews.card, int(match[2]))
                if card is None or not review_needs_decision(card) or _review_key(card.key) != match[3]:
                    await close_buttons(message)
                    await send(message, "Карточка изменилась. Откройте /pending заново.")
                elif match[1] == "dismiss":
                    result = await asyncio.to_thread(planner_reviews.decide, card.id, card.key, "dismiss")
                    if editing is not None and editing.item == card.id:
                        editing = None
                    if offered is not None and offered.item == card.id:
                        offered = None
                    await close_buttons(message)
                    await review_result(message, result)
                elif match[1] != "clarify":
                    await close_buttons(message)
                    await review_card(message, card)
                elif card.can_edit or card.action:
                    editing = _ReviewEdit(monotonic() + 300, card.id, card.key, message)
                    counter = event_draft = None
                    event_date_request = event_selection = event_edit = None
                    hint = (" Если всё верно, напишите «подтверждаю»." if card.action == "approve" else
                            " Для отмены события напишите «удали событие»." if card.action == "delete" else "")
                    await send(message, "Напишите уточнение своими словами." + hint, protect=True)
                else:
                    editing = None
                    await send(message, "Эту запись нельзя исправить текстом. Можно отклонить её.", protect=True)
            except OwnerError as exc:
                await send(message, str(exc), protect=True)
            except SQLAlchemyError:
                await send(message, "Календарь временно недоступен.")
            return
        # Durable notifications contain only an ID. Reading is authenticated above,
        # and always issues fresh version-bound action buttons from current state.
        if match := re.fullmatch(r"request-view:([1-9][0-9]*)", payload):
            try:
                await requests(message, ("requests", match[1]))
            except MeetingError as exc:
                await send(message, exc.message)
            except SQLAlchemyError:
                await send(message, "Календарь временно недоступен. Повторите команду позже.")
            except (ValueError, OverflowError):
                await send(message, "Проверьте номер заявки. /requests — список.")
            return
        value = pending.pop(payload[6:], None) if payload.startswith("owner:") else None
        if value is None or value.expires <= monotonic():
            await send(message, "Кнопка неизвестна, устарела или уже использована. Повторите команду.")
            return
        for token in tuple(pending):
            if pending[token].group == value.group:
                del pending[token]
        try:
            if value.kind == "review-decide" and planner_reviews is not None:
                await review_result(message, await asyncio.to_thread(planner_reviews.decide, *value.value))
            elif value.kind == "request-confirm" and meeting_requests is not None:
                item_id, decision, version = value.value
                item = await asyncio.to_thread(meeting_requests.get, item_id)
                if item.version != version:
                    await send(message, "Заявка изменилась. Откройте её заново: /requests " + str(item_id))
                    return
                label = "принять" if decision == "accept" else "отклонить"
                await send(message, request_details(item) + f"\n\nПодтвердите: {label} заявку №{item_id}.", [
                    button("Подтвердить", "request-decide", (item_id, decision, version, None)),
                    button("Не применять", "dismiss", None),
                ])
            elif value.kind == "request-counter" and meeting_requests is not None:
                event_date_request = event_selection = event_edit = None
                editing = offered = event_draft = None
                counter = _CounterDraft(monotonic() + 300, *value.value)
                await send(message, "Напишите другое время, например: «в пятницу с 16:00 до 17:00».")
            elif value.kind == "request-decide" and meeting_requests is not None:
                item_id, decision, version, span = value.value
                if decision == "counter":
                    await counter_result(message, item_id, version, span)
                else:
                    item = await asyncio.to_thread(meeting_requests.decide, item_id, decision, expected=version)
                    await send(message, request_details(item), protect=True)
            elif value.kind == "apply":
                mutation, revision = value.value
                await receipt(message, await asyncio.to_thread(service.apply, mutation, expected=revision, confirmed=True))
            elif value.kind == "category-menu":
                await close_buttons(message)
                await send(message, "Категория события. Можно оставить как есть.", [
                    *(button(label, "event-category", (value.value, key))
                      for key, (label, _) in TELEGRAM_EVENT_CATEGORIES.items()),
                    button("Отменить изменение", "undo", value.value),
                ], protect=True, columns=2)
            elif value.kind == "event-category":
                result = await asyncio.to_thread(service.categorize_created_events, *value.value)
                await close_buttons(message)
                await receipt(message, result)
            elif value.kind == "undo":
                await receipt(message, await asyncio.to_thread(service.undo, value.value))
            elif value.kind == "text":
                await text(message, value.value)
            elif value.kind == "dismiss":
                await send(message, "Изменение не применено.")
        except MeetingError as exc:
            await send(message, exc.message)
        except OwnerError as exc:
            await send(message, str(exc))
        except SQLAlchemyError:
            await send(message, "Календарь временно недоступен. Повторите команду позже.")
        except (ValueError, OverflowError):
            await send(message, "Проверьте данные и повторите команду. /help — форматы.")

    return dispatcher
