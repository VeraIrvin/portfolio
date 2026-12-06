"""Deterministic, Moscow-local owner input. No external recognition or inference."""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.calendar_domain import MOSCOW, Span, local_at
from app.owner_types import (
    Action,
    AddEvent,
    AddEvents,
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

HELP = """Время — московское. Новые события с точными датами и временем добавляются сразу; переносы и удаления требуют подтверждения.
/today /month — расписание с ID
/free [YYYY-MM-DD YYYY-MM-DD] [минуты] — свободное время
/add "Название" YYYY-MM-DD HH:MM HH:MM [CATEGORY]
/edit ID YYYY-MM-DD HH:MM HH:MM [CATEGORY] [title="Новое название"]
Через полночь: /add "Название" YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM [CATEGORY]. /edit поддерживает те же полные даты.
/cancel ID — одно событие или вхождение r:ключ:YYYY-MM-DD
/delete — выбрать дату и удалить событие кнопкой
/change — выбрать событие по дате и написать, что изменить
/routine — список; /routine set KEY CATEGORY 0,2,4 HH:MM HH:MM regular|work|transfer yes|no keep|overlap|day [YYYY-MM-DD YYYY-MM-DD]
Дни недели: 0=пн, 6=вс, для transfer укажите «-»; yes = пропускать отпуск.
/routine cancel KEY YYYY-MM-DD — отменить серию с даты (подтверждение)
/rules — категории; /rules set KEY "Название" МИНУТЫ new|future [#RRGGBB] [yes|no] [aliases="вариант|вариант"]
new — только новые события; future — также существующие будущие (подтверждение). Последний yes/no — блокирует ли время.
/trip — список поездок; /trip YYYY-MM-DD HH:MM YYYY-MM-DD HH:MM [ID] — создать/изменить; /cancel tID — удалить
/vacation YYYY-MM-DD YYYY-MM-DD — отпуск включительно; /vacation remove YYYY-MM-DD YYYY-MM-DD — убрать
/undo [ID изменения] — отменить изменение с проверкой версии
/menu — быстрые действия; /link — публичная ссылка; /help — справка.
/sync — состояние импорта Goodnotes; /sync reprocess — повторить разбор. /pending — карточки проверки.
/requests [page N] — открытые заявки; /requests ID — подробности и действия.
/requests ID counter YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM — другое время (Москва), без брони и автоматической отправки гостю.
Можно написать: «сегодня не иду в …», «в эту субботу с 14 до 17 …», «Семинар с 10:00 по 19:00 14 и 15 декабря», «перенеси … на 14 декабря в 12», «с 21 по 24 декабря отпуск», «когда я свободна на этой неделе вечером?». Для неоднозначных дат и событий предложим выбор; для нового события нужны название, дата и время начала и окончания. Голосовые не скачиваются."""

MONTHS = {name: n for n, name in enumerate(("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"), 1)}
MONTHS.update({name: n for n, name in enumerate(
    ("янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"), 1)})
MONTHS["сент"] = 9
WEEKDAYS = {"понедельник": 0, "вторник": 1, "среду": 2, "четверг": 3, "пятницу": 4, "субботу": 5, "воскресенье": 6}
_INTERVAL_CLOCK = r"\d{1,2}(?::\d{2})?(?:\s+(?:утра|дня|вечера|ночи|час(?:а|ов)?)(?!\w))*"
TIME_INTERVAL_PATTERN = rf"(?<![\d:])(?:с\s*|в\s+)?({_INTERVAL_CLOCK})\s*(?:[-–—]|до|по)\s*({_INTERVAL_CLOCK})(?![\d:])"
_DURATION_WORDS = {"один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5}
_DURATION_AMOUNT = rf"(?:\d{{1,4}}|{'|'.join(_DURATION_WORDS)})"
_TIMED_DURATION = re.compile(
    rf"(?<![\w:])(?:в\s+|с\s+)?(?P<start>{_INTERVAL_CLOCK})\s+на\s+"
    rf"(?:(?P<fixed>полчаса|полтора\s+часа|час)|"
    rf"(?:(?P<hours>{_DURATION_AMOUNT})\s+час(?:а|ов)?"
    rf"(?:\s+(?:и\s+)?(?P<extra>{_DURATION_AMOUNT})\s+мин(?:ут(?:а|ы)?)?)?|"
    rf"(?P<minutes>{_DURATION_AMOUNT})\s+мин(?:ут(?:а|ы)?)?))(?![\w:])",
    re.I,
)


@dataclass(frozen=True, slots=True)
class Parsed:
    action: Action | None = None
    question: str | None = None
    choices: tuple[tuple[str, str], ...] = ()
    query: tuple[str, ...] | None = None
    new_rule: CategoryDraft | None = None
    event_draft: EventText | None = None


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


def _spoken_clock(value: str) -> time:
    number, *words = value.casefold().split()
    clock = _clock(number)
    periods = [word for word in words if word in ("утра", "дня", "вечера", "ночи")]
    if len(periods) > 1:
        raise OwnerError("У времени указано несколько частей суток.")
    if not periods:
        return clock
    hour = clock.hour
    period = periods[0]
    if period == "дня" and 1 <= hour <= 6 or period == "вечера" and 5 <= hour < 12:
        hour += 12
    elif period == "ночи" and (hour == 12 or 10 <= hour < 12):
        hour = hour % 12 if hour == 12 else hour + 12
    limits = {"утра": range(1, 13), "дня": range(12, 19), "вечера": range(17, 24),
              "ночи": (*range(6), 22, 23)}
    if hour not in limits[period]:
        raise OwnerError("Указанный час не совпадает с частью суток.")
    return clock.replace(hour=hour)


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


def _times(day: str, start: str, end: str, end_day: str | None = None) -> Times:
    begin = local_at(date.fromisoformat(day), _clock(start))
    finish = local_at(date.fromisoformat(end_day or day), _clock(end))
    if finish <= begin:
        raise OwnerError("Конец должен быть позже начала. Через полночь укажите обе полные даты: YYYY-MM-DDTHH:MM.")
    return Times(begin, finish)


@dataclass(frozen=True, slots=True)
class EventText:
    title: str
    day: date | None
    weekday: int | None
    start: time | None
    end: time | None
    days: tuple[date, ...] = ()


def _date_fields(text: str, reference: date) -> tuple[str, tuple[date, ...], int | None]:
    days: list[date] = []
    weekday = None

    def month_dates(match: re.Match[str]) -> str:
        numbers, month, year = match.groups()
        month_number = MONTHS[month.casefold()]
        selected_year = int(year) if year else reference.year
        # Only the nearby New Year boundary implies a different year.
        if not year and reference.month >= 11 and month_number <= 2:
            selected_year += 1
        pieces = re.split(r"\s*(?:,|и)\s*", numbers)
        for piece in pieces:
            bounds = re.split(r"\s*(?:[-–—]|по)\s*", piece)
            first, last = int(bounds[0]), int(bounds[-1])
            if first > last:
                raise OwnerError("Конец диапазона дат должен быть не раньше начала.")
            days.extend(date(selected_year, month_number, number) for number in range(first, last + 1))
        return "\x00"

    months = "|".join(MONTHS)
    numbers = r"\d{1,2}(?:(?:\s*(?:[-–—]|по)\s*\d{1,2})|(?:\s*(?:,|и)\s*\d{1,2})*)"
    text = re.sub(rf"(?<![\w:–—-])(?<![-–—]\s)(?:с\s+|на\s+|в\s+)?({numbers})\s+({months})(?!\w)\.?(?:\s+(\d{{4}})(?!\d))?", month_dates, text, flags=re.I)

    def iso_day(match: re.Match[str]) -> str:
        days.append(date.fromisoformat(match[1]))
        return "\x00"

    text = re.sub(r"(?<![\w:])(?:на\s+|в\s+)?(\d{4}-\d{2}-\d{2})(?![\w-])", iso_day, text)

    def relative_day(match: re.Match[str]) -> str:
        nonlocal weekday
        modifier, value = match.groups()
        value = value.casefold()
        if value in {"сегодня", "завтра", "послезавтра"}:
            days.append(reference + timedelta(days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[value]))
        else:
            target = WEEKDAYS[value]
            if modifier:
                monday = reference - timedelta(days=reference.weekday())
                candidate = monday + timedelta(days=target + (7 if modifier.casefold().startswith("след") else 0))
                days.append(candidate)
            elif weekday is not None and weekday != target:
                raise OwnerError("Уточните даты для дней недели.")
            else:
                weekday = target
        return "\x00"

    pattern = r"(?<!\w)(?:(?:в|на)\s+)?(?:(эту|этот|этой|следующую|следующий|следующей)\s+)?(сегодня|завтра|послезавтра|" + "|".join(WEEKDAYS) + r")(?!\w)"
    text = re.sub(pattern, relative_day, text, flags=re.I)
    unique = tuple(dict.fromkeys(days))
    if unique and weekday is not None and any(day.weekday() != weekday for day in unique):
        raise OwnerError("Дата и день недели расходятся. Выберите точную дату.")
    text = re.sub(r"\x00(?:\s*(?:и|,|[-–—]|по|до|с)\s*\x00)*", " ", text)
    return text, unique, weekday


def _duration_minutes(match: re.Match[str]) -> int:
    def amount(group: str) -> int:
        word = match[group]
        if word is None:
            return 0
        return int(word) if word.isdecimal() else _DURATION_WORDS[word.casefold()]

    if match["fixed"]:
        part = match["fixed"].casefold()
        return 30 if part == "полчаса" else 60 if part == "час" else 90
    return amount("hours") * 60 + amount("extra") + amount("minutes")


def event_text(text: str, *, reference: date) -> EventText:
    """Extract explicit local event fields without inventing category or duration."""
    remaining, days, weekday = _date_fields(text.strip().rstrip(".!?"), reference)
    interval = re.search(TIME_INTERVAL_PATTERN, remaining, re.I)
    start = end = None
    if interval:
        start, end = _spoken_clock(interval[1]), _spoken_clock(interval[2])
        remaining = remaining[:interval.start()] + " " + remaining[interval.end():]
    elif timed := _TIMED_DURATION.search(remaining):
        start = _spoken_clock(timed["start"])
        minutes = _duration_minutes(timed)
        if not minutes:
            raise OwnerError("Длительность должна быть больше нуля.")
        finish = datetime.combine(reference, start) + timedelta(minutes=minutes)
        if finish.date() != reference:
            raise OwnerError("Событие заканчивается после полуночи. Укажите даты и время начала и окончания.")
        end = finish.time()
        remaining = remaining[:timed.start()] + " " + remaining[timed.end():]
    if start is not None and (re.search(TIME_INTERVAL_PATTERN, remaining, re.I) or _TIMED_DURATION.search(remaining)):
        raise OwnerError("Укажите один общий интервал времени для перечисленных дат.")
    if re.search(r"\d{1,2}:\d", remaining):
        raise OwnerError("Укажите один интервал времени, например 09:00–10:00.")
    title = re.sub(r"^(?:добавь(?:те)?|запиши(?:те)?)\s+", "", remaining.strip(), flags=re.I)
    title = " ".join(title.strip(" ,;").split())
    return EventText(title, days[0] if days else None, weekday, start, end, days)


_CHANGE_CLOCK = re.compile(rf"(?:(на|в|до)\s+)?({_INTERVAL_CLOCK})", re.I)
_END_CLOCK = re.compile(rf"(?:закончится|заканчивается|окончание)\s+(?:в\s+)?({_INTERVAL_CLOCK})", re.I)


def event_change(text: str, entry: OwnerEntry, *, reference: date) -> Move:
    original = entry.timing.event
    old_start = original.start.astimezone(MOSCOW)
    title = category = None
    details = []
    for line in text.splitlines():
        if match := re.fullmatch(r"\s*(название|категория)\s*[:–—-]\s*(.+)", line, re.I):
            if match[1].casefold() == "название":
                title = match[2].strip()
            else:
                category = match[2].strip()
        else:
            details.append(line)
    value = " ".join(" ".join(details).strip().rstrip(".!?").split())
    if rename := re.fullmatch(r"переименуй(?:те)?\s+в\s+(.+)", value, re.I):
        title, value = rename[1], ""
    else:
        value = re.sub(r"^(?:перенеси(?:те)?|передвинь(?:те)?)\s+", "", value, flags=re.I)
    remaining, days, weekday = _date_fields(value, reference)
    start_clock = end_clock = None
    if ending := _END_CLOCK.fullmatch(remaining.strip()):
        end_clock = _spoken_clock(ending[1])
    elif single := _CHANGE_CLOCK.fullmatch(remaining.strip()):
        if (single[1] or "").casefold() == "до":
            end_clock = _spoken_clock(single[2])
        else:
            start_clock = _spoken_clock(single[2])
    else:
        fields = event_text(value, reference=reference)
        if fields.title:
            raise OwnerError("Напишите новую дату или время. Для названия: «переименуй в …».")
        start_clock, end_clock = fields.start, fields.end
    if len(days) > 1:
        raise OwnerError("Укажите одну новую дату.")
    day = days[0] if days else old_start.date()
    if weekday is not None and not days:
        day = reference + timedelta(days=(weekday - reference.weekday()) % 7)
    begin = local_at(day, start_clock or old_start.time())
    finish = local_at(day, end_clock) if end_clock is not None else begin + (original.end - original.start)
    if finish <= begin:
        raise OwnerError("Окончание должно быть позже начала.")
    title = None if title == entry.title else title
    category = None if category == entry.category else category
    if begin == original.start and finish == original.end and title is None and category is None:
        raise OwnerError("Ничего не изменилось. Напишите новую дату, время или название.")
    return Move(entry.ref, Times(begin, finish), title, category)


def _named_events(fields: EventText, title: str, today: date,
                  categories: tuple[OwnerCategory, ...]) -> tuple[AddEvent, ...]:
    category = _category(title, categories)
    days = fields.days or (today + timedelta(days=(fields.weekday - today.weekday()) % 7),)
    start, end = fields.start.strftime("%H:%M"), fields.end.strftime("%H:%M")
    return tuple(AddEvent(title, _times(day.isoformat(), start, end), category.key if category else None)
                 for day in days)


def _separate_slots(text: str, today: date, categories: tuple[OwnerCategory, ...]) -> AddEvents | None:
    parts = re.split(r"\s+(?:и|а)\s+|;\s*", text, flags=re.I)
    if len(parts) < 2:
        return None
    title = ""
    events = []
    for part in parts:
        fields = event_text(part, reference=today)
        if fields.start is None or (fields.day is None and fields.weekday is None):
            return None
        title = fields.title or title
        if not title:
            return None
        events.extend(_named_events(fields, title, today, categories))
    return AddEvents(tuple(events))


def parse(text: str, *, now: datetime, categories: tuple[OwnerCategory, ...] = (),
          entries: tuple[OwnerEntry, ...] = (), event_draft: EventText | None = None) -> Parsed:
    try:
        return _parse(text.strip(), now.astimezone(MOSCOW), categories, entries, event_draft)
    except (ValueError, IndexError) as exc:
        if isinstance(exc, OwnerError):
            raise
        raise OwnerError("Не удалось разобрать формат. Укажите полную дату YYYY-MM-DD и время HH:MM; /help — примеры.") from None


def _parse(text: str, now: datetime, categories: tuple[OwnerCategory, ...], entries: tuple[OwnerEntry, ...],
           event_draft: EventText | None = None) -> Parsed:
    args = shlex.split(text)
    if not args:
        return Parsed(question="Пришлите текст или /help.")
    command = args[0].split("@")[0].lower()
    if command == "/add" and not (len(args) >= 4 and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2})?", args[2])):
        return _parse(text.partition(" ")[2], now, categories, entries)
    if command.startswith("/"):
        if command in {"/start", "/help", "/today", "/month", "/link", "/delete", "/change"}:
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
        if command in {"/add", "/edit"}:
            # Old exact commands may carry inert compatibility arguments.
            if len(args) >= 3 and re.fullmatch(r"before=\d+", args[-2]) and re.fullmatch(r"after=\d+", args[-1]):
                args = args[:-2]
        new_title = None
        if command == "/edit" and len(args) in {5, 6, 7} and args[-1].startswith("title="):
            new_title = args.pop()[6:]
            if not new_title:
                raise OwnerError("Новое название не может быть пустым.")
        if command in {"/add", "/edit"} and len(args) in {4, 5} and "T" in args[2] and "T" in args[3]:
            if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", v) for v in args[2:4]):
                raise OwnerError("Полные даты: YYYY-MM-DDTHH:MM, московское время без смещения.")
            start_day, start_clock = args[2].split("T")
            end_day, end_clock = args[3].split("T")
            args = [args[0], args[1], start_day, start_clock, end_clock, *args[4:]]
        if command in {"/add", "/edit"} and len(args) in {5, 6}:
            title, day, begin, end = args[1:5]
            category = _category(args[5], categories) if len(args) == 6 else None
            if len(args) == 6 and category is None:
                raise OwnerError("Категория не найдена. /rules — список категорий.")
            times = _times(day, begin, end, end_day)
            if command == "/edit":
                return Parsed(action=Move(title, times, new_title, category.key if category else None))
            return Parsed(action=AddEvent(title, times, category.key if category else None))
        if command == "/rules":
            if len(args) == 1:
                return Parsed(query=("rules",))
            explicit_aliases = None
            if args[-1].startswith("aliases="):
                raw = args.pop().partition("=")[2].strip()
                explicit_aliases = tuple(part.strip() for part in raw.split("|")) if raw else ()
            if len(args) >= 6 and args[1] == "set" and args[5] in {"new", "future"}:
                args[5:5] = ["0", "0"]
            if len(args) in {8, 9, 10} and args[1] == "set" and args[7] in {"new", "future"}:
                if len(args) == 10 and args[9] not in {"yes", "no"}:
                    raise OwnerError("Блокировка: yes или no.")
                old = next((category for category in categories if category.key == args[2]), None)
                duration = None if args[4] == "-" else int(args[4])
                draft = CategoryDraft(
                    args[2], args[3],
                    color=args[8] if len(args) >= 9 else old.color if old else "#C6CBD3",
                    aliases=explicit_aliases if explicit_aliases is not None else old.aliases if old else (),
                    duration=duration,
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
    if "отпуск" in lower:
        remaining, days, weekday = _date_fields(lower, today)
        if weekday is None and days and not re.sub(r"\b(?:отпуск|с|по|до|в|на)\b|[\s,–—-]", "", remaining):
            consecutive = days == tuple(days[0] + timedelta(days=n) for n in range(len(days)))
            explicit_range = len(days) == 2 and re.search(r"\s(?:по|до)\s", lower) and days[0] <= days[1]
            if consecutive or explicit_range:
                return Parsed(action=Vacation(days[0], days[-1]))
        return Parsed(question="На какие даты нужен отпуск? Например: «отпуск с 21 по 24 декабря».")

    cancel = re.match(r"^(?:отмени(?:те)?|удали(?:те)?|(?:сегодня\s+)?не иду(?:\s+в|\s+на)?)\s+(.+)$", lower)
    if cancel:
        source = ("сегодня " if lower.startswith("сегодня ") else "") + cancel[1]
        term, days, weekday = _date_fields(source, today)
        term = " ".join(term.strip(" ,").split())
        term = re.sub(r"^(?:в|на)\s+", "", term)
        if len(days) > 1:
            return Parsed(question="Какое одно событие отменить? Выберите дату и название.")
        found = [entry for entry in entries if term and (entry.ref.casefold() == term or _matches(term, entry, categories))
                 and (not days or entry.timing.event.start.astimezone(MOSCOW).date() == days[0])
                 and (weekday is None or entry.timing.event.start.astimezone(MOSCOW).weekday() == weekday)]
        if len(found) == 1:
            return Parsed(action=Cancel(found[0].ref))
        return _entry_choices(found, "Какое событие отменить? Выберите ID и дату.", lambda entry: shlex.join(("/cancel", entry.ref)))

    move = re.fullmatch(r"перенеси(?:те)?\s+(.+?)\s+на\s+(.+?)\s+в\s+(\d{1,2}(?::\d{2})?)", lower)
    if move:
        source, source_days, source_weekday = _date_fields(move[1], today)
        source = " ".join(source.strip().split())
        remaining, days, weekday = _date_fields(move[2], today)
        if remaining.strip() or len(days) > 1 or (not days and weekday is None):
            return Parsed(question="На какую дату перенести? Например: «перенеси Синтетический семинар на 14 декабря в 12».")
        candidates = days or (today + timedelta(days=(weekday - today.weekday()) % 7),)
        found = [entry for entry in entries if source and (entry.ref.casefold() == source or _matches(source, entry, categories))
                 and (not source_days or entry.timing.event.start.astimezone(MOSCOW).date() in source_days)
                 and (source_weekday is None or entry.timing.event.start.astimezone(MOSCOW).weekday() == source_weekday)]
        choices = []
        actions = []
        for candidate in candidates:
            matching = found
            for entry in matching:
                start = local_at(candidate, _clock(move[3]))
                finish = start + (entry.timing.event.end - entry.timing.event.start)
                action = Move(entry.ref, Times(start, finish))
                actions.append(action)
                command = shlex.join(("/edit", entry.ref, start.strftime("%Y-%m-%dT%H:%M"), finish.strftime("%Y-%m-%dT%H:%M")))
                label = candidate.isoformat() if len(matching) == 1 else f"{entry.ref} · {entry.title} → {candidate.isoformat()}"
                choices.append((label, command))
        if len(actions) == 1:
            return Parsed(action=actions[0])
        if choices:
            return Parsed(question="Какое событие и дату вы имеете в виду?", choices=tuple(choices))
        return _entry_choices(found, "Не найдено однозначного события. Выберите ID и исходную дату из /month.", lambda entry: f"перенеси {entry.ref} на {candidates[0].isoformat()} в {move[3]}")
    if lower.startswith(("перенеси", "отмени", "удали", "не иду")):
        return Parsed(question="Уточните название или ID события и дату. Например: «отмени Семинар 14 декабря» или «перенеси Семинар на 15 декабря в 12».")
    if batch := _separate_slots(text, today, categories):
        return Parsed(action=batch)

    fields = event_text(text, reference=today)
    if event_draft is not None:
        has_date = fields.day is not None or fields.weekday is not None
        title = fields.title if has_date or fields.start is not None else event_draft.title
        fields = EventText(
            title or fields.title or event_draft.title,
            fields.day if has_date else event_draft.day,
            fields.weekday if has_date else event_draft.weekday,
            fields.start if fields.start is not None else event_draft.start,
            fields.end if fields.end is not None else event_draft.end,
            fields.days if has_date else event_draft.days,
        )
    missing = []
    if not fields.title:
        missing.append("название события")
    if fields.day is None and fields.weekday is None:
        missing.append("дату или день недели")
    if fields.start is None:
        missing.append("время начала и окончания")
    if missing:
        return Parsed(question=f"Укажите {', '.join(missing[:-1]) + ' и ' if len(missing) > 1 else ''}{missing[-1]}.",
                      event_draft=fields)
    events = _named_events(fields, fields.title, today, categories)
    return Parsed(action=events[0] if len(events) == 1 else AddEvents(events))


def _entry_choices(entries: list[OwnerEntry], question: str, command) -> Parsed:
    choices = tuple((f"{entry.ref} · {entry.title} · {entry.timing.event.start.astimezone(MOSCOW):%Y-%m-%d %H:%M}", command(entry)) for entry in entries)
    return Parsed(question=question, choices=choices)
