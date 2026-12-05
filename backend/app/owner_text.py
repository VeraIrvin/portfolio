"""Deterministic, Moscow-local owner input. No external recognition or inference."""
from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.calendar_domain import MOSCOW, Span, local_at
from app.owner_types import (
    Action,
    AddEvent,
    Cancel,
    CancelRoutine,
    CategoryDraft,
    Move,
    OwnerCategory,
    OwnerEntry,
    OwnerError,
    OwnerRule,
    SaveTrip,
    SetCategory,
    SetRoutine,
    Times,
    Vacation,
)

HELP = """Время — московское. Изменения сначала показываются с точными датами.
/today /week /month — расписание с ID
/free [YYYY-MM-DD YYYY-MM-DD] [минуты] — свободное время
/add "Название" YYYY-MM-DD HH:MM HH:MM CATEGORY
/add "Название" YYYY-MM-DD HH:MM HH:MM before=0 after=0 — новая категория; затем выберите, запомнить ли правило
/edit ID YYYY-MM-DD HH:MM HH:MM CATEGORY [title="Новое название"]
Через полночь: /add "Название" YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM CATEGORY (или before=МИН after=МИН). /edit поддерживает те же полные даты.
/cancel ID — одно событие или вхождение r:ключ:YYYY-MM-DD
/routine — список; /routine set KEY CATEGORY 0,2,4 HH:MM HH:MM regular|work|transfer yes|no keep|overlap|day [YYYY-MM-DD YYYY-MM-DD]
Дни недели: 0=пн, 6=вс, для transfer укажите «-»; yes = пропускать отпуск.
/routine cancel KEY YYYY-MM-DD — отменить серию с даты (подтверждение)
/rules — категории; /rules set KEY "Название" МИНУТЫ ДО ПОСЛЕ new|future [#RRGGBB] [yes|no] [aliases="вариант|вариант"]
new — только новые события; future — также существующие будущие (подтверждение). Последний yes/no — блокирует ли время.
/trip — список поездок; /trip YYYY-MM-DD HH:MM YYYY-MM-DD HH:MM [ID] — создать/изменить; /cancel tID — удалить
/vacation YYYY-MM-DD YYYY-MM-DD — отпуск включительно; /vacation remove YYYY-MM-DD YYYY-MM-DD — убрать
/undo [ID изменения] — отменить изменение с проверкой версии
/menu — быстрые действия; /link — публичная ссылка; /mini — открыть закрытый календарь; /help — справка.
/sync — состояние импорта Goodnotes; /sync reprocess — повторить разбор. /pending — карточки проверки.
/requests [page N] — открытые заявки; /requests ID — подробности и действия.
/requests ID counter YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM — другое время (Москва), без брони и автоматической отправки гостю.
Можно написать: «сегодня не иду в …», «в субботу с 14 до 17 …», «перенеси … на субботу в 12», «с 21 по 24 декабря отпуск», «когда я свободна на этой неделе вечером?». Неоднозначные даты требуют выбора. Для неизвестных длительности и дороги укажите точные данные через /add или /edit. Голосовые не скачиваются."""

MONTHS = {name: n for n, name in enumerate(("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"), 1)}
WEEKDAYS = {"понедельник": 0, "вторник": 1, "среду": 2, "четверг": 3, "пятницу": 4, "субботу": 5, "воскресенье": 6}


@dataclass(frozen=True, slots=True)
class Parsed:
    action: Action | None = None
    question: str | None = None
    choices: tuple[tuple[str, str], ...] = ()
    query: tuple[str, ...] | None = None
    new_rule: CategoryDraft | None = None


def pages(text: str, size: int = 3500) -> list[str]:
    """Bound UTF-16 units too, including astral Unicode characters."""
    result, current, units = [], [], 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > size:
            result.append("".join(current))
            current, units = [], 0
        current.append(char)
        units += width
    if current:
        result.append("".join(current))
    return result or [""]


def _clock(value: str) -> time:
    if re.match(r"^\d:", value):
        value = "0" + value
    clock = time.fromisoformat(value if ":" in value else value.zfill(2) + ":00")
    if clock.tzinfo is not None:
        raise ValueError("ожидается московское время без смещения")
    return clock


def _category(name: str, categories: tuple[OwnerCategory, ...]) -> OwnerCategory | None:
    normalized = " ".join(name.casefold().split())
    matches = [
        category for category in categories
        if any(normalized == " ".join(value.casefold().split())
               for value in (category.key, category.name, *category.aliases))
    ]
    return matches[0] if len(matches) == 1 else None


def _matches(term: str, entry: OwnerEntry, categories: tuple[OwnerCategory, ...]) -> bool:
    category = _category(term, categories)
    return term in entry.title.casefold() or (category is not None and category.key == entry.category)


def _times(day: str, start: str, end: str, category: CategoryDraft, end_day: str | None = None) -> Times:
    if category.before is None or category.after is None:
        raise OwnerError("Уточните дорогу до и после в /rules; неизвестные буферы не считаются нулевыми.")
    begin, finish = local_at(date.fromisoformat(day), _clock(start)), local_at(date.fromisoformat(end_day or day), _clock(end))
    if finish <= begin:
        raise OwnerError("Конец должен быть позже начала. Через полночь укажите обе полные даты: YYYY-MM-DDTHH:MM.")
    if isinstance(category, OwnerCategory):
        return Times(begin, finish)
    return Times(begin, finish, begin - timedelta(minutes=category.before), finish + timedelta(minutes=category.after))


@dataclass(frozen=True, slots=True)
class EventText:
    title: str
    day: date | None
    weekday: int | None
    start: time | None
    end: time | None
    before: int | None = None
    after: int | None = None


def event_text(text: str, *, reference: date) -> EventText:
    """Extract explicit local event fields without inventing category or duration."""
    remaining = text.strip().rstrip(".!?")
    before = after = None
    buffers = re.search(r"(?:^|\s+)(?:before=(\d{1,4})\s+after=(\d{1,4})|дорога\s+(\d{1,4})\s*[/,]\s*(\d{1,4})(?:\s+мин(?:ут)?)?)$", remaining, re.I)
    if buffers:
        before, after = map(int, buffers.groups()[:2] if buffers[1] is not None else buffers.groups()[2:])
        remaining = remaining[:buffers.start()]
    clock = r"(\d{1,2}(?::\d{2})?)"
    interval = re.search(rf"(?<![\d:–—-])(?:с\s+)?{clock}\s*(?:[-–—]|до)\s*{clock}(?![\d:–—-])", remaining, re.I)
    start = end = None
    if interval:
        start, end = _clock(interval[1]), _clock(interval[2])
        remaining = remaining[:interval.start()] + " " + remaining[interval.end():]
    if re.search(r"\d{1,2}:\d", remaining) or re.search(r"\b(?:before|after)=", remaining):
        raise OwnerError("Укажите время начала и окончания, например 09:00–10:00; дорогу — «дорога 5/10».")
    days = []
    weekday = None
    pattern = r"(?<!\w)(?:в\s+|на\s+)?(\d{4}-\d{2}-\d{2}|сегодня|завтра|послезавтра|" + "|".join(WEEKDAYS) + r")(?!\w)"
    for match in re.finditer(pattern, remaining, re.I):
        value = match[1].casefold()
        if value in WEEKDAYS:
            if weekday is not None:
                raise OwnerError("Укажите одну точную дату события.")
            weekday = WEEKDAYS[value]
        else:
            days.append(reference + timedelta(days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[value])
                        if value in {"сегодня", "завтра", "послезавтра"} else date.fromisoformat(value))
    if len(days) > 1 or (days and weekday is not None and days[0].weekday() != weekday):
        raise OwnerError("Дата и день недели расходятся. Укажите точную дату YYYY-MM-DD.")
    remaining = re.sub(pattern, " ", remaining, flags=re.I)
    title = re.sub(r"^(?:добавь(?:те)?|запиши(?:те)?)\s+", "", remaining.strip(), flags=re.I)
    return EventText(" ".join(title.split()), days[0] if days else None, weekday, start, end, before, after)


def parse(text: str, *, now: datetime, categories: tuple[OwnerCategory, ...] = (), entries: tuple[OwnerEntry, ...] = ()) -> Parsed:
    try:
        return _parse(text.strip(), now.astimezone(MOSCOW), categories, entries)
    except (ValueError, IndexError) as exc:
        if isinstance(exc, OwnerError):
            raise
        raise OwnerError("Не удалось разобрать формат. Укажите полную дату YYYY-MM-DD и время HH:MM; /help — примеры.") from None


def _parse(text: str, now: datetime, categories: tuple[OwnerCategory, ...], entries: tuple[OwnerEntry, ...]) -> Parsed:
    args = shlex.split(text)
    if not args:
        return Parsed(question="Пришлите текст или /help.")
    command = args[0].split("@")[0].lower()
    if command.startswith("/"):
        if command in {"/start", "/help", "/today", "/week", "/month", "/link", "/mini"}:
            return Parsed(query=(command[1:],))
        if command in {"/pending", "/sync", "/requests"}:
            return Parsed(query=(command[1:], *args[1:]))
        if command in {"/free", "/undo"}:
            return Parsed(query=(command[1:], *args[1:]))
        if command == "/trip" and len(args) == 1:
            return Parsed(query=("trips",))
        if command == "/cancel" and len(args) == 2:
            return Parsed(action=Cancel(args[1]))
        if command == "/trip" and len(args) in {5, 6}:
            return Parsed(action=SaveTrip(Span(local_at(date.fromisoformat(args[1]), _clock(args[2])), local_at(date.fromisoformat(args[3]), _clock(args[4]))), ref=args[5] if len(args) == 6 else None))
        if command == "/vacation":
            remove = len(args) > 1 and args[1] == "remove"
            values = args[2:] if remove else args[1:]
            if len(values) == 2:
                return Parsed(action=Vacation(date.fromisoformat(values[0]), date.fromisoformat(values[1]), remove))
        end_day = None
        new_title = None
        if command == "/edit" and len(args) in {6, 7} and args[-1].startswith("title="):
            new_title = args.pop()[6:]
            if not new_title:
                raise OwnerError("Новое название не может быть пустым.")
        if command in {"/add", "/edit"} and len(args) in {5, 6} and "T" in args[2] and "T" in args[3]:
            if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", v) for v in args[2:4]):
                raise OwnerError("Полные даты: YYYY-MM-DDTHH:MM, московское время без смещения.")
            start_day, start_clock = args[2].split("T")
            end_day, end_clock = args[3].split("T")
            args = [args[0], args[1], start_day, start_clock, end_clock, *args[4:]]
        if command in {"/add", "/edit"} and len(args) in {6, 7}:
            title, day, begin, end = args[1:5]
            draft = None
            if len(args) == 7:
                if command == "/edit" or not args[5].startswith("before=") or not args[6].startswith("after="):
                    raise OwnerError("Для /edit укажите существующую CATEGORY; для новой категории — before=МИН after=МИН.")
                before, after = int(args[5][7:]), int(args[6][6:])
                key = "manual-" + hashlib.sha256(title.casefold().encode()).hexdigest()[:16]
                duration = int((local_at(date.fromisoformat(end_day or day), _clock(end)) - local_at(date.fromisoformat(day), _clock(begin))).total_seconds() // 60)
                draft = CategoryDraft(key, title, duration=duration, before=before, after=after)
                category = draft
            else:
                category = _category(args[5], categories)
                if category is None:
                    raise OwnerError("Категория не найдена. /rules — список; для нового события укажите before=МИН after=МИН.")
            times = _times(day, begin, end, category, end_day)
            if command == "/edit":
                return Parsed(action=Move(title, times, new_title, category.key))
            return Parsed(action=AddEvent(title, times, category.key if draft is None else None), new_rule=draft)
        if command == "/rules":
            if len(args) == 1:
                return Parsed(query=("rules",))
            explicit_aliases = None
            if len(args) > 8 and args[-1].startswith("aliases="):
                raw = args.pop().partition("=")[2].strip()
                explicit_aliases = tuple(part.strip() for part in raw.split("|")) if raw else ()
            if len(args) in {8, 9, 10} and args[1] == "set" and args[7] in {"new", "future"}:
                if len(args) == 10 and args[9] not in {"yes", "no"}:
                    raise OwnerError("Блокировка: yes или no.")
                old = next((category for category in categories if category.key == args[2]), None)
                duration, before, after = (None if item == "-" else int(item) for item in args[4:7])
                draft = CategoryDraft(
                    args[2], args[3],
                    color=args[8] if len(args) >= 9 else old.color if old else "#C6CBD3",
                    aliases=explicit_aliases if explicit_aliases is not None else old.aliases if old else (),
                    duration=duration, before=before, after=after,
                    blocking=args[9] == "yes" if len(args) == 10 else old.blocking if old else True,
                )
                return Parsed(action=SetCategory(draft, apply_existing=args[7] == "future"))
        if command == "/routine":
            if len(args) == 1:
                return Parsed(query=("routine",))
            if len(args) == 4 and args[1] == "cancel":
                return Parsed(action=CancelRoutine(args[2], date.fromisoformat(args[3])))
            if len(args) in {10, 12} and args[1] == "set":
                if args[7] not in {"regular", "work", "transfer"} or args[8] not in {"yes", "no"} or args[9] not in {"keep", "overlap", "day"}:
                    raise OwnerError("Проверьте режим, отпуск и политику поездок: /help.")
                days = frozenset() if args[4] == "-" else frozenset(int(x) for x in args[4].split(","))
                return Parsed(action=SetRoutine(OwnerRule(args[2], args[3], days, _clock(args[5]), _clock(args[6]), args[7], args[8] == "yes", args[9], date.fromisoformat(args[10]) if len(args) == 12 else None, date.fromisoformat(args[11]) if len(args) == 12 else None)))
        raise OwnerError("Неверный формат команды. /help — точный синтаксис.")

    lower = text.casefold().rstrip("?.!")
    today = now.date()
    if re.fullmatch(r"когда я свобод(?:на|ен) на этой неделе вечером", lower):
        monday = today - timedelta(days=today.weekday())
        return Parsed(query=("free", monday.isoformat(), (monday + timedelta(days=6)).isoformat(), "evening"))
    match = re.fullmatch(r"с (\d{1,2}) по (\d{1,2}) ([а-я]+)(?: (\d{4}))? отпуск", lower)
    if match:
        first, last, month, year = match.groups()
        if month not in MONTHS:
            raise OwnerError("Уточните месяц и год отпуска.")
        if year is None:
            return Parsed(question="Уточните год отпуска: /vacation YYYY-MM-DD YYYY-MM-DD. Год не выбирается автоматически.")
        return Parsed(action=Vacation(date(int(year), MONTHS[month], int(first)), date(int(year), MONTHS[month], int(last))))
    match = re.fullmatch(r"сегодня не иду (?:в|на) (.+)", lower)
    if match:
        term = match[1]
        found = [e for e in entries if e.timing.event.start.astimezone(MOSCOW).date() == today and _matches(term, e, categories)]
        if len(found) == 1:
            return Parsed(action=Cancel(found[0].ref))
        return Parsed(question="Уточните ID вхождения из /today и отправьте /cancel ID. Совпадений: " + str(len(found)))
    fields = None if lower.startswith("перенеси ") else event_text(text, reference=today)
    if fields is not None and fields.start is not None:
        if not fields.title:
            return Parsed(question="Как назвать событие?")
        if fields.day is None and fields.weekday is None:
            return Parsed(question="На какую дату? Укажите YYYY-MM-DD или день недели.")
        category = _category(fields.title, categories)
        if category is not None and fields.before is None and (category.before is None or category.after is None):
            return Parsed(question="Сколько минут дороги до и после? Допишите «дорога 5/10».")
        day = fields.day or today + timedelta(days=(fields.weekday - today.weekday()) % 7)
        if fields.day is not None:
            buffers = CategoryDraft("", fields.title, before=fields.before or 0, after=fields.after or 0)
            timing_category = category if category is not None and fields.before is None else buffers
            times = _times(day.isoformat(), fields.start.strftime("%H:%M"), fields.end.strftime("%H:%M"), timing_category)
            return Parsed(action=AddEvent(fields.title, times, category.key if category else None))
        choices = []
        for candidate in (day, day + timedelta(days=7)):
            value = f"{fields.title} {candidate.isoformat()} {fields.start:%H:%M}-{fields.end:%H:%M}"
            if fields.before is not None:
                value += f" дорога {fields.before}/{fields.after}"
            choices.append((candidate.isoformat(), value))
        return Parsed(question="Какую точную дату вы имеете в виду?", choices=tuple(choices))
    if fields is not None and (fields.day is not None or fields.weekday is not None):
        return Parsed(question=("Укажите время начала и окончания, например 09:00–10:00."
                                if fields.title else "Укажите название и время начала и окончания."))
    # Moving an existing entry still needs an exact date choice.
    move = re.fullmatch(r"перенеси (.+) на ([а-я]+|\d{4}-\d{2}-\d{2}) в (\d{1,2}(?::\d{2})?)", lower)
    if move:
        weekday = move[2]
        exact = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", weekday))
        if not exact and weekday not in WEEKDAYS:
            raise OwnerError("Укажите точную дату YYYY-MM-DD.")
        day = date.fromisoformat(weekday) if exact else today + timedelta(days=(WEEKDAYS[weekday] - today.weekday()) % 7)
        choices = []
        for candidate in ((day,) if exact else (day, day + timedelta(days=7))):
            monday = candidate - timedelta(days=candidate.weekday())
            found = []
            for entry in entries:
                original = (date.fromisoformat(entry.ref.rsplit(":", 1)[1]) if entry.ref.startswith("r:")
                            else entry.timing.event.start.astimezone(MOSCOW).date())
                if monday <= original < monday + timedelta(days=7) and _matches(move[1], entry, categories):
                    found.append(entry)
            if len(found) != 1:
                continue
            entry = found[0]
            category = _category(entry.category, categories)
            if category is None:
                continue
            start = local_at(candidate, _clock(move[3]))
            finish = start + (entry.timing.event.end - entry.timing.event.start)
            value = shlex.join(("/edit", entry.ref, start.strftime("%Y-%m-%dT%H:%M"),
                                finish.strftime("%Y-%m-%dT%H:%M"), category.key))
            choices.append((candidate.isoformat(), value))
        if not choices:
            return Parsed(question="Уточните ID события через /week или /month, затем /edit ID YYYY-MM-DD HH:MM HH:MM CATEGORY.")
        if exact:
            return _parse(choices[0][1], now, categories, entries)
        return Parsed(question="Какую точную дату вы имеете в виду?", choices=tuple(choices))
    return Parsed(question="Нужны точные дата, время, длительность и дорога. /help — поддерживаемые форматы; ничего не изменено.")
