"""Private Telegram UI; transport lifecycle belongs to the owner worker."""
from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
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
    WebAppInfo,
)
from sqlalchemy.exc import SQLAlchemyError

from app.calendar_domain import MOSCOW, Span, local_at
from app.meeting_requests import MeetingError
from app.owner_text import HELP, Parsed, pages, parse
from app.owner_types import AddEvent, OwnerError

if TYPE_CHECKING:
    from app.meeting_requests import MeetingRequest, MeetingRequests
    from app.owner_service import OwnerService
    from app.planner_review import PlannerReviews, ReviewCard


@dataclass(frozen=True, slots=True)
class _Pending:
    expires: float
    kind: str
    value: Any
    group: str = ""


class _PrivateOwner(BaseMiddleware):
    """Guard the Update root, including unregistered and forged update types."""

    def __init__(self, owner_id: int):
        self.owner_id = owner_id
        self.lock = asyncio.Lock()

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


def _review_details(card: ReviewCard) -> str:
    sections = {"ready": "Готово к решению", "clarify": "Нужно уточнить", "import": "Проверка импорта"}
    start = card.start.astimezone(MOSCOW) if card.start else None
    end = card.end.astimezone(MOSCOW) if card.end else None
    timing = f"{start:%d.%m.%Y %H:%M}" if start else f"{card.date} · начало неизвестно"
    timing += f" — {end:%d.%m.%Y %H:%M}" if end else " — окончание неизвестно"
    duration = f"{int((end - start).total_seconds() // 60)} мин" if start and end else "неизвестна"
    before = f"{card.before} мин" if card.before is not None else "неизвестно"
    after = f"{card.after} мин" if card.after is not None else "неизвестно"
    time_origin = {"native": "Время прочитано из текста PDF.", "ocr": "Время распознано на изображении."}.get(card.time_source, "")
    duration_origin = {"pdf": "Длительность следует из времени в PDF.",
                       "category": "Длительность взята из настроек категории."}.get(card.duration_source, "")
    provenance = " ".join(filter(None, (time_origin, duration_origin,
                         "Дорога — из настроек категории." if card.before is not None or card.after is not None else "")))
    return (
        f"Проверка №{card.id} · {sections[card.section]}\n"
        f"{card.title or 'Категория не определена'}\n{timing} (Москва)\n"
        f"Длительность: {duration}\nДорога до: {before}; после: {after}\n"
        + (provenance + "\n" if provenance else "") +
        f"Почему ожидает: {card.reason}\n\nТолько для владельца. Фото — только по запросу."
    )


def review_notification(card: ReviewCard) -> tuple[str, InlineKeyboardMarkup]:
    """Durable, version-bound owner actions; only additive approval is one tap."""
    suffix = f"{card.id}:{_review_key(card.key)}"
    controls = [InlineKeyboardButton(
        text="Подтвердить" if card.action == "approve" else "Проверить и подтвердить" if card.action else "Открыть карточку",
        callback_data=f"review:{'approve' if card.action == 'approve' else 'view'}:{suffix}",
    )]
    if card.can_preview:
        controls.append(InlineKeyboardButton(text="Фото фрагмента", callback_data=f"review:photo:{suffix}"))
    controls.append(InlineKeyboardButton(text="Следующая", callback_data=f"review:next:{suffix}"))
    controls.append(InlineKeyboardButton(text="Отложить", callback_data=f"review:defer:{suffix}"))
    return _review_details(card), InlineKeyboardMarkup(inline_keyboard=[[item] for item in controls])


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
    mini_url: str | None = None,
    planner_reviews: PlannerReviews | None = None,
    review_preview: Callable[[int, str], bytes | None] | None = None,
    defer_review: Callable[[int], None] | None = None,
    activate_review: Callable[[int], None] | None = None,
) -> Dispatcher:
    """Build an owner-only dispatcher with durable additive review approvals.

    Other mutations use ephemeral, single-use 5-minute buttons. `clock` returns an
    aware instant; monotonic time bounds those buttons independently of wall clock
    corrections. Services atomically revalidate every mutation against current state.
    """
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(_PrivateOwner(owner_id))
    pending: dict[str, _Pending] = {}
    editing: _Pending | None = None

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
                   *, protect: bool = False, replace_card: bool = False):
        if buttons:
            group = secrets.token_urlsafe(16)
            for item in buttons:
                if item.callback_data and item.callback_data.startswith("owner:"):
                    token = item.callback_data[6:]
                    pending[token] = replace(pending[token], group=group)
        chunks = pages(text)
        if (replace_card and len(chunks) == 1 and message.from_user is not None
                and message.from_user.id == message.bot.id):
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons]) if buttons else None
            if message.text == text and message.reply_markup == keyboard:
                return
            try:
                await message.edit_text(chunks[0], parse_mode=None, reply_markup=keyboard,
                                        link_preview_options=LinkPreviewOptions(is_disabled=True))
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in exc.message:
                    return
                if "message can't be edited" not in exc.message and "message to edit not found" not in exc.message:
                    raise
        for index, chunk in enumerate(chunks):
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons]) if buttons and index == len(chunks) - 1 else None
            await message.answer(chunk, parse_mode=None, reply_markup=keyboard,
                                 protect_content=protect,
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))

    def menu_buttons() -> list[InlineKeyboardButton]:
        controls = [
            InlineKeyboardButton(text=label, callback_data="menu:" + command)
            for label, command in (
                ("Сегодня", "today"), ("Неделя", "week"), ("Добавить", "add"),
                ("Проверить расписание", "pending"), ("Заявки", "requests"),
                ("Синхронизация и помощь", "more"),
            )
        ]
        controls.extend(mini_buttons() or [InlineKeyboardButton(text="Mini App", callback_data="menu:mini")])
        return controls

    async def show_review(message: Message, section: str | None = None, current: int | None = None,
                          direction: int = 1, *, replace_card: bool = False):
        if planner_reviews is None:
            await send(message, "Проверка расписания временно недоступна.")
            return
        card = None
        for selected in (section,) if section is not None else ("ready", "clarify", "import"):
            card = await asyncio.to_thread(planner_reviews.browse, selected, current, direction, now=clock())
            if card is not None:
                break
        if card is None:
            await send(message, "В этом разделе нет записей." if section is not None else
                       "Нет ожидающих предложений.", review_sections(), replace_card=replace_card)
        else:
            await review_card(message, card, replace_card=replace_card)

    def review_sections() -> list[InlineKeyboardButton]:
        return [button(label, "review-browse", (section, None, 1)) for label, section in (
            ("Готово к решению", "ready"), ("Нужно уточнить", "clarify"), ("Импорт", "import"),
        )]

    async def review_card(message: Message, card: ReviewCard, *, replace_card: bool = False):
        if activate_review is not None and (card.action is not None or card.can_edit):
            await asyncio.to_thread(activate_review, card.id)
        controls = []
        if card.action == "approve":
            controls.append(InlineKeyboardButton(
                text="Подтвердить", callback_data=f"review:approve:{card.id}:{_review_key(card.key)}"))
        elif card.action:
            controls.append(button("Отменить событие", "review-confirm", (card.id, card.key, card.action)))
        if card.can_edit:
            controls.append(button("Уточнить / Исправить", "review-edit", (card.id, card.key)))
        if card.can_preview and review_preview is not None:
            controls.append(InlineKeyboardButton(
                text="Фото фрагмента", callback_data=f"review:photo:{card.id}:{_review_key(card.key)}"))
        controls.append(button("Отклонить", "review-confirm", (card.id, card.key, "dismiss")))
        controls.extend([
            button("Предыдущая", "review-browse", (card.section, card.id, -1)),
            button("Следующая", "review-browse", (card.section, card.id, 1)),
            InlineKeyboardButton(text="Отложить", callback_data=f"review:defer:{card.id}:{_review_key(card.key)}"),
        ])
        await send(message, _review_details(card), controls + review_sections(), protect=True, replace_card=replace_card)

    async def photo(message: Message, item: int, key: str):
        if review_preview is None:
            await send(message, "Фото фрагмента недоступно.")
            return
        image = await asyncio.to_thread(review_preview, item, key)
        if image is None:
            await send(message, "Фото фрагмента недоступно. Откройте актуальную карточку.")
            return
        await message.answer_photo(BufferedInputFile(image, filename="fragment.png"), protect_content=True,
                                   caption="Приватный фрагмент для проверки. Не пересылайте.")

    async def receipt(message: Message, value):
        await send(message, value.text, [button("Отменить изменение", "undo", value.change_id)])

    def mini_buttons() -> list[InlineKeyboardButton] | None:
        return [InlineKeyboardButton(text="Открыть Mini App", web_app=WebAppInfo(url=mini_url))] if mini_url else None

    def window(kind: str) -> Span:
        now = clock().astimezone(MOSCOW)
        first = now.date()
        if kind == "week":
            first -= timedelta(days=first.weekday())
            last = first + timedelta(days=7)
        elif kind == "month":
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
            button("Предложить другое время", "request-counter", item.id),
        ] if item.status in {"pending", "counterproposed"} else None
        await send(message, request_details(item), controls)

    async def query(message: Message, values: tuple[str, ...]):
        kind = values[0]
        if kind == "start":
            await asyncio.to_thread(started)
            await send(message, "Подписка на сводки включена: 10:00 — сегодня, 22:00 — завтра (Москва). Напоминаний перед событиями нет.\n\nМеню владельца. /menu — открыть снова.", menu_buttons())
        elif kind == "menu":
            await send(message, "Меню владельца", menu_buttons())
        elif kind == "help":
            await send(message, HELP)
        elif kind == "link":
            await send(message, "Публичный календарь (без названий):\n" + public_url)
        elif kind == "requests":
            await requests(message, values)
        elif kind == "mini":
            await send(message, "Откройте закрытый календарь." if mini_url else "Mini App не включено.", mini_buttons())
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
                if card is None:
                    raise OwnerError("Карточка уже обработана или не найдена.")
                if len(values) == 2:
                    await review_card(message, card)
                elif values[2] == "dismiss" or values[2] == card.action:
                    await send(message, _review_details(card) + "\n\nПодтвердите изменение.",
                               [button("Подтвердить", "review-decide", (card.id, card.key, values[2])),
                                button("Не применять", "dismiss", None)], protect=True)
                else:
                    raise OwnerError("Это действие недоступно для карточки.")
            else:
                raise OwnerError("Откройте /pending и выберите действие в карточке.")
        elif kind in {"pending", "sync"}:
            await send(message, "Эта функция ещё не подключена на текущем этапе. /help — доступные команды.")
        elif kind in {"today", "week", "month"}:
            chosen = window(kind)
            entries = await asyncio.to_thread(service.snapshot, chosen)
            lines = ["Расписание, Москва:"]
            if unverified_years:
                years = unverified_years(chosen)
                if years:
                    lines.append("Внимание: производственный календарь не подтверждён для лет: " + ", ".join(map(str, years)))
            for entry in entries:
                event, busy = entry.timing.event, entry.timing.busy
                lines.append(f"{entry.ref} · {entry.title}\n{stamp(event.start)} — {stamp(event.end)}\nС дорогой: {stamp(busy.start)} — {stamp(busy.end)}")
            if not entries:
                lines.append("В этом диапазоне событий нет.")
            await send(message, "\n\n".join(lines))
        elif kind == "free":
            chosen, minutes, evening = window("week"), 30, False
            if len(values) == 2:
                minutes = int(values[1])
            elif len(values) in {3, 4}:
                from datetime import date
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
            await send(message, "Поездки, Москва:\n" + ("\n\n".join(f"{e.ref} · {e.title}\n{stamp(e.timing.event.start)} — {stamp(e.timing.event.end)}\nС буфером: {stamp(e.timing.busy.start)} — {stamp(e.timing.busy.end)}" for e in entries) or "Нет поездок."))
        elif kind == "rules":
            categories = await asyncio.to_thread(service.catalog)
            await send(message, "Категории:\n" + ("\n".join(f"{c.key} · {c.name}: длительность {c.duration}, до {c.before}, после {c.after} мин; блокирует: {'да' if c.blocking else 'нет'}" for c in categories) or "Нет категорий.") + "\n/rules set — формат в /help.")
        elif kind == "routine":
            rules = await asyncio.to_thread(service.rules)
            await send(message, "Повторения:\n" + ("\n".join(f"{r.key} · {r.category} · дни {','.join(str(d) for d in sorted(r.weekdays))} · {r.start:%H:%M}—{r.end:%H:%M} · {r.mode}; отпуск: {'пропуск' if r.skip_vacation else 'сохранить'}; поездки: {r.trip_policy}; {r.valid_from or 'без начала'} — {r.valid_through or 'без конца'}" for r in rules) or "Нет повторений.") + "\n/routine set — формат в /help. /routine cancel KEY YYYY-MM-DD — отменить серию с даты.")
        elif kind == "undo":
            if len(values) > 2:
                raise OwnerError("Формат: /undo [ID изменения].")
            await receipt(message, await asyncio.to_thread(service.undo, int(values[1]) if len(values) == 2 else None))

    async def action(message: Message, value, *, confirm: bool = False):
        preview = await asyncio.to_thread(service.preview, value)
        if preview.requires_confirmation or confirm:
            title = f"{value.title}\n" if isinstance(value, AddEvent) else ""
            await send(message, title + preview.text + "\nПодтвердите в течение 5 минут. Если расписание изменится, нужен новый просмотр.",
                       [button("Подтвердить", "apply", (value, preview.revision)), button("Не применять", "dismiss", None)],
                       protect=confirm)
        else:
            result = await asyncio.to_thread(service.apply, value, expected=preview.revision)
            await receipt(message, result)

    async def parsed(message: Message, value: Parsed, *, confirm: bool = False):
        if value.query is not None:
            await query(message, value.query)
        elif value.question is not None:
            await send(message, value.question,
                       [button(label, "text", (text, confirm)) for label, text in value.choices])
        elif value.new_rule is not None:
            await send(message, "Для нового события: сохранить длительность и дорогу как правило категории? Уже существующие события не изменятся.", [button("Запомнить правило", "rule", (value.action, value.new_rule)), button("Только в этот раз", "action", value.action)])
        elif value.action is not None:
            await action(message, value.action, confirm=confirm)

    async def text(message: Message, value: str, *, confirm: bool = False):
        nonlocal editing
        value = value.strip()
        if value.startswith("/"):
            editing = None
            for token in tuple(pending):
                if pending[token].kind in {"review-edit", "review-correct"}:
                    del pending[token]
        elif editing is not None:
            draft = editing
            if draft.expires <= monotonic() or planner_reviews is None:
                editing = None
                await send(message, "Уточнение устарело. Откройте /pending заново.")
                return
            item, key = draft.value
            proposal = await asyncio.to_thread(planner_reviews.prepare_correction, item, key, value)
            editing = None
            await send(message,
                       f"Проверьте исправление:\n{proposal.title}\n"
                       f"{stamp(proposal.start)} — {stamp(proposal.end)} (Москва)\n"
                       f"Длительность: {int((proposal.end - proposal.start).total_seconds() // 60)} мин\n"
                       f"Дорога до: {proposal.before} мин; после: {proposal.after} мин\n"
                       "Ничего не изменено. Подтвердите в течение 5 минут.",
                       [button("Подтвердить исправление", "review-correct", (item, key, value, proposal.token)),
                        button("Не применять", "dismiss", None)], protect=True)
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
        await parsed(message, parse(value, now=clock(), categories=tuple(categories), entries=tuple(entries)),
                     confirm=confirm or not value.startswith("/"))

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
        nonlocal editing
        # Authentication is already done at the Update middleware, never by payload.
        await callback.answer()
        message = callback.message
        if not isinstance(message, Message):
            return
        payload = callback.data or ""
        if payload.startswith("menu:"):
            editing = None
            for token in tuple(pending):
                if pending[token].kind in {"review-edit", "review-correct"}:
                    del pending[token]
            command = payload[5:]
            if command == "add":
                await send(message, "Напишите событие обычным текстом: например, «встреча в субботу 17:30–21:30».")
            elif command == "more":
                await send(message, "Синхронизация и помощь", [
                    InlineKeyboardButton(text=label, callback_data="menu:" + value)
                    for label, value in (("Состояние синхронизации", "sync"), ("Помощь", "help"), ("Главное меню", "menu"))
                ])
            elif command in {"today", "week", "pending", "requests", "mini", "sync", "help", "menu"}:
                await handle_message(message.model_copy(update={"text": "/" + command}))
            return
        if match := re.fullmatch(r"review:(approve|view|photo|next|defer):([1-9][0-9]*):([0-9a-f]{16})", payload):
            if planner_reviews is None:
                await send(message, "Проверка расписания временно недоступна.")
                return
            try:
                card = await asyncio.to_thread(planner_reviews.card, int(match[2]))
                if card is None or _review_key(card.key) != match[3]:
                    await send(message, "Карточка изменилась. Откройте /pending заново.")
                elif match[1] == "approve":
                    if card.action != "approve":
                        await send(message, "Это действие недоступно для карточки. Откройте /pending заново.")
                    else:
                        result = await asyncio.to_thread(planner_reviews.decide, card.id, card.key, "approve")
                        await send(message, result, replace_card=True)
                elif match[1] == "photo" and card.can_preview:
                    await photo(message, card.id, card.key)
                elif match[1] == "next":
                    await show_review(message, card.section, card.id, replace_card=True)
                elif match[1] == "defer":
                    editing = None
                    if defer_review is not None:
                        await asyncio.to_thread(defer_review, card.id)
                    await send(message, "Оставлено на проверке. Запись можно открыть через /pending.",
                               review_sections(), replace_card=True)
                else:
                    await review_card(message, card, replace_card=True)
            except (OwnerError, ValueError):
                await send(message, "Карточка недоступна. Откройте /pending заново.")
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
            if value.kind == "review-browse":
                await show_review(message, *value.value, replace_card=True)
            elif value.kind in {"review-confirm", "review-edit"} and planner_reviews is not None:
                item, key, *decision = value.value
                card = await asyncio.to_thread(planner_reviews.card, item)
                if card is None or card.key != key:
                    await send(message, "Карточка изменилась. Откройте /pending заново.")
                    return
                if value.kind == "review-confirm" and decision[0] in (card.action, "dismiss"):
                    await send(message, _review_details(card) + "\n\nПодтвердите изменение.",
                               [button("Подтвердить", "review-decide", (item, key, decision[0])),
                                button("Не применять", "dismiss", None)], protect=True)
                elif value.kind == "review-edit" and card.can_edit:
                    editing = _Pending(monotonic() + 300, "review-edit", (item, key))
                    await send(message, "Напишите, что исправить, обычным текстом. "
                               "Например: «встреча в субботу 17:30–21:30» или «перенеси на 18:00». "
                               "Если данных не хватит, уточню. /menu — вернуться без изменений.",
                               protect=True, replace_card=True)
            elif value.kind == "review-decide" and planner_reviews is not None:
                await send(message, await asyncio.to_thread(planner_reviews.decide, *value.value))
            elif value.kind == "review-correct" and planner_reviews is not None:
                await send(message, await asyncio.to_thread(planner_reviews.apply_correction, *value.value))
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
            elif value.kind == "request-counter":
                await send(message, f"Укажите обе полные даты и время (Москва):\n/requests {value.value} counter YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM\nДля окончания после полуночи явно укажите следующий день во второй дате.\nНичего не забронировано и не отправлено гостю.")
            elif value.kind == "request-decide" and meeting_requests is not None:
                item_id, decision, version, span = value.value
                item = await asyncio.to_thread(meeting_requests.decide, item_id, decision, expected=version, counter=span)
                details = request_details(item)
                if decision == "counter":
                    details += f"\n\nТекст для копирования в личный чат:\nПредлагаю встретиться {stamp(item.start)} — {stamp(item.end)} (Москва). Встреча пока не подтверждена.\n\nВремя не забронировано. Отправьте текст самостоятельно."
                await send(message, details)
            elif value.kind == "apply":
                mutation, revision = value.value
                await receipt(message, await asyncio.to_thread(service.apply, mutation, expected=revision, confirmed=True))
            elif value.kind == "undo":
                await receipt(message, await asyncio.to_thread(service.undo, value.value))
            elif value.kind == "text":
                value_text, confirm = value.value
                await text(message, value_text, confirm=confirm)
            elif value.kind == "action":
                await action(message, value.value)
            elif value.kind == "rule":
                mutation, draft = value.value
                if isinstance(mutation, AddEvent):
                    times = replace(mutation.times, busy_start=None, busy_end=None)
                    await action(message, replace(mutation, times=times, remember=draft))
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
