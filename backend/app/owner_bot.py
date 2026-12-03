"""Private Telegram UI; transport lifecycle belongs to the owner worker."""
from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from time import monotonic
from typing import TYPE_CHECKING, Any

from aiogram import BaseMiddleware, Dispatcher
from aiogram.types import (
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
    pending_page: Callable[[int], str] | None = None,
    pending_decision: Callable[[int, str], str] | None = None,
    meeting_requests: MeetingRequests | None = None,
    mini_url: str | None = None,
) -> Dispatcher:
    """Build an owner-only dispatcher with ephemeral, single-use 5-minute buttons.

    `clock` returns an aware instant; monotonic time bounds button lifetime independently
    of wall clock corrections. Restart invalidates all pending buttons. No mutation
    lives here: the service previews and atomically checks its global revision.
    """
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(_PrivateOwner(owner_id))
    pending: dict[str, _Pending] = {}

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

    async def send(message: Message, text: str, buttons: list[InlineKeyboardButton] | None = None):
        if buttons:
            group = secrets.token_urlsafe(16)
            for item in buttons:
                if item.callback_data:
                    token = item.callback_data[6:]
                    pending[token] = replace(pending[token], group=group)
        chunks = pages(text)
        for index, chunk in enumerate(chunks):
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons]) if buttons and index == len(chunks) - 1 else None
            await message.answer(chunk, parse_mode=None, reply_markup=keyboard,
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))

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
            await send(message, "Подписка на сводки включена: 10:00 — сегодня, 22:00 — завтра (Москва). Напоминаний перед событиями нет.\n\n" + HELP, mini_buttons())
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
        elif kind == "pending" and pending_page is not None and pending_decision is not None:
            if len(values) <= 2:
                page = int(values[1]) if len(values) == 2 else 1
                if page < 1:
                    raise OwnerError("Номер страницы начинается с 1.")
                await send(message, await asyncio.to_thread(pending_page, page - 1))
            elif len(values) == 3 and values[2] in {"approve", "dismiss", "delete"} and int(values[1]) > 0:
                label = {"approve": "принять", "dismiss": "отклонить", "delete": "отменить событие"}[values[2]]
                await send(message, f"Подтвердите: {label}, запись №{values[1]}.", [
                    button("Подтвердить", "planner", (int(values[1]), values[2])),
                    button("Не применять", "dismiss", None),
                ])
            else:
                raise OwnerError("Формат: /pending [страница] или /pending ID approve|dismiss|delete.")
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

    async def action(message: Message, value):
        preview = await asyncio.to_thread(service.preview, value)
        if preview.requires_confirmation:
            await send(message, preview.text + "\nПодтвердите в течение 5 минут. Если расписание изменится, нужен новый просмотр.", [button("Подтвердить", "apply", (value, preview.revision)), button("Не применять", "dismiss", None)])
        else:
            result = await asyncio.to_thread(service.apply, value, expected=preview.revision)
            await receipt(message, result)

    async def parsed(message: Message, value: Parsed):
        if value.query is not None:
            await query(message, value.query)
        elif value.question is not None:
            await send(message, value.question, [button(label, "text", text) for label, text in value.choices])
        elif value.new_rule is not None:
            await send(message, "Для нового события: сохранить длительность и дорогу как правило категории? Уже существующие события не изменятся.", [button("Запомнить правило", "rule", (value.action, value.new_rule)), button("Только в этот раз", "action", value.action)])
        elif value.action is not None:
            await action(message, value.action)

    async def text(message: Message, value: str):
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
        await parsed(message, parse(value, now=clock(), categories=tuple(categories), entries=tuple(entries)))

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
        # Authentication is already done at the Update middleware, never by payload.
        await callback.answer()
        message = callback.message
        if not isinstance(message, Message):
            return
        payload = callback.data or ""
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
            if value.kind == "request-confirm" and meeting_requests is not None:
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
                text = request_details(item)
                if decision == "counter":
                    text += f"\n\nТекст для копирования в личный чат:\nПредлагаю встретиться {stamp(item.start)} — {stamp(item.end)} (Москва). Встреча пока не подтверждена.\n\nВремя не забронировано. Отправьте текст самостоятельно."
                await send(message, text)
            elif value.kind == "apply":
                mutation, revision = value.value
                await receipt(message, await asyncio.to_thread(service.apply, mutation, expected=revision, confirmed=True))
            elif value.kind == "undo":
                await receipt(message, await asyncio.to_thread(service.undo, value.value))
            elif value.kind == "planner" and pending_decision is not None:
                await send(message, await asyncio.to_thread(pending_decision, *value.value))
            elif value.kind == "text":
                await text(message, value.value)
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
