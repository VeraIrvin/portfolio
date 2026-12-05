from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.calendar_domain import EventTiming, Span, local_at
from app.owner_text import event_text, pages, parse
from app.owner_types import (
    AddEvent,
    AddEvents,
    Cancel,
    Move,
    OwnerCategory,
    OwnerEntry,
    OwnerError,
    SetCategory,
    Vacation,
)

NOW = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
CATEGORY = OwnerCategory("lab", "Лаборатория", aliases=("лабораторию",), duration=75, before=10, after=15)
EVENT = Span(local_at(date(2026, 12, 3), time(14)), local_at(date(2026, 12, 3), time(15, 15)))
ENTRY = OwnerEntry("r:lab:2026-12-03", "Лаборатория", EventTiming(EVENT, EVENT), "lab")


def parsed(text, **kwargs):
    return parse(text, now=NOW, categories=(CATEGORY,), entries=(ENTRY,), **kwargs)


def test_today_cancellation_targets_original_occurrence():
    value = parsed("Сегодня не иду в лабораторию")
    assert value.action == Cancel("r:lab:2026-12-03")


def test_weekday_add_uses_nearest_date_without_reentry():
    value = parsed("В субботу с 14 до 17 лаборатория")
    assert value.question is None and not value.choices
    action = value.action
    assert isinstance(action, AddEvent)
    assert action.times.start == local_at(date(2026, 12, 5), time(14))
    assert action.times.end == local_at(date(2026, 12, 5), time(17))
    assert action.times.busy_start is None


def test_weekday_move_uses_known_duration_without_reentry():
    value = parsed("Перенеси лабораторию на субботу в 11")
    assert value.question is None
    action = value.action
    assert isinstance(action, Move)
    assert action.ref == ENTRY.ref
    assert action.times.end == local_at(date(2026, 12, 5), time(12, 15))


def test_vacation_infers_current_year_and_honors_explicit_year():
    assert parsed("С 21 по 24 декабря отпуск").action == Vacation(date(2026, 12, 21), date(2026, 12, 24))
    assert parsed("С 21 по 24 декабря 2028 отпуск").action == Vacation(date(2028, 12, 21), date(2028, 12, 24))


def test_natural_evening_free_query_is_this_moscow_week():
    assert parsed("Когда я свободна на этой неделе вечером?").query == ("free", "2026-11-30", "2026-12-06", "evening")


def test_full_natural_date_needs_no_weekday_guess():
    action = parsed("2026-12-09 с 13:15 до 15:45 лаборатория").action
    assert action.times.start == local_at(date(2026, 12, 9), time(13, 15))
    assert action.times.end == local_at(date(2026, 12, 9), time(15, 45))


@pytest.mark.parametrize("interval", ["с 10 утра до 19 часов", "с 10 часов утра до 7 вечера",
                                      "с 10:00 утра по 19:00", "10 утра–7 часов вечера"])
def test_spoken_hours_preserve_date_and_title(interval):
    value = parsed(f"14 декабря Синтетический семинар\n{interval}")
    assert value.question is None
    assert value.action.title == "Синтетический семинар"
    assert value.action.times.start == local_at(date(2026, 12, 14), time(10))
    assert value.action.times.end == local_at(date(2026, 12, 14), time(19))


@pytest.mark.parametrize(("expression", "hour", "minute"), [
    ("6 дек в 15:00 на один час", 16, 0),
    ("6 дек. 2026 в 15:00 на 1 час 30 минут", 16, 30),
    ("6 ДЕК в 15 на полчаса", 15, 30),
    ("6 декабря в 15:00 на 45 минут", 15, 45),
    ("6 дек в 15:00 на полтора часа", 16, 30),
])
def test_short_month_and_explicit_duration_save_complete_interval(expression, hour, minute):
    value = parsed(f"Синтетический семинар {expression}")
    assert value.question is None
    assert value.action.title == "Синтетический семинар"
    assert value.action.times.start == local_at(date(2026, 12, 6), time(15))
    assert value.action.times.end == local_at(date(2026, 12, 6), time(hour, minute))


@pytest.mark.parametrize(("expression", "reason"), [
    ("6 дек в 15:00 на 0 минут", "больше нуля"),
    ("6 дек в 23:30 на один час", "после полуночи"),
])
def test_invalid_duration_does_not_save(expression, reason):
    with pytest.raises(OwnerError, match=reason):
        parsed(f"Синтетический семинар {expression}")


@pytest.mark.parametrize("text", [
    'В субботу синтетическая встреча',
    'Добавь лабораторию завтра',
    '/add "Лаборатория" 2026-12-09 13:00',
])
def test_missing_fields_never_create_event(text):
    try:
        value = parsed(text)
    except OwnerError:
        return
    assert value.action is None
    assert value.question


def test_move_uses_exact_timing_of_matching_week_even_without_category_duration():
    category = OwnerCategory("lab", "Лаборатория", duration=None)
    next_span = Span(local_at(date(2026, 12, 10), time(14)), local_at(date(2026, 12, 10), time(15)))
    next_entry = OwnerEntry("r:lab:2026-12-10", "Лаборатория", EventTiming(next_span, next_span), "lab")
    entries = (ENTRY, next_entry)
    value = parse("Перенеси лаборатория на субботу в 11", now=NOW, categories=(category,), entries=entries)
    assert value.action is None and len(value.choices) == 2
    action = parse(value.choices[0][1], now=NOW, categories=(category,), entries=entries).action
    assert action.ref == ENTRY.ref
    assert action.times.end == local_at(date(2026, 12, 5), time(12, 15))


def test_legacy_category_margins_do_not_affect_exact_event():
    category = OwnerCategory("lab", "Лаборатория", duration=60, before=None)
    action = parse('/add "Лаборатория" 2026-12-09 13:00 14:00 lab', now=NOW, categories=(category,)).action
    assert action.times == parsed('/add "Лаборатория" 2026-12-09 13:00 14:00 lab').action.times


def test_exact_legacy_arguments_are_inert_without_category_prompt():
    value = parsed('/add "Синтетический семинар" 2026-12-09 13:00 14:00 before=5 after=10')
    assert value.action.remember is None and value.new_rule is None
    assert value.action.times.start == local_at(date(2026, 12, 9), time(13))
    assert value.action.times.end == local_at(date(2026, 12, 9), time(14))
    assert value.action.times.busy_start is None and value.action.times.busy_end is None


@pytest.mark.parametrize("scope, apply", [("new", False), ("future", True)])
def test_category_changes_have_explicit_existing_scope(scope, apply):
    value = parsed(f'/rules set lab "Лаборатория" 75 10 15 {scope}')
    assert isinstance(value.action, SetCategory)
    assert value.action.apply_existing is apply


def test_category_duration_edit_keeps_other_settings_and_can_replace_aliases():
    category = OwnerCategory("sample", "Тест", color="#252525", aliases=("пример",), blocking=False)
    change = parse('/rules set sample "Тест" 30 new', now=NOW, categories=(category,)).action
    assert (change.draft.color, change.draft.blocking, change.draft.aliases) == (
        "#252525", False, ("пример",),
    )
    change = parse('/rules set sample "Тест" 30 0 0 future aliases="один|два"', now=NOW, categories=(category,)).action
    assert change.draft.aliases == ("один", "два")
    transfer = parsed("/routine set transfer lab - 11:15 18:00 transfer no keep").action
    assert transfer.rule.weekdays == frozenset()


def test_category_missing_scope_is_rejected():
    with pytest.raises(OwnerError):
        parsed('/rules set lab "Лаборатория" 75 10 15')


def test_moscow_midnight_controls_today():
    after_midnight = datetime(2026, 12, 2, 22, 30, tzinfo=timezone.utc)
    assert parse("Сегодня не иду в лабораторию", now=after_midnight, categories=(CATEGORY,), entries=(ENTRY,)).action == Cancel(ENTRY.ref)


def test_ambiguous_matching_events_are_never_cancelled():
    value = parse("Сегодня не иду в лабораторию", now=NOW, categories=(CATEGORY,), entries=(ENTRY, ENTRY))
    assert value.action is None
    assert "ID" in value.question


def test_pages_preserve_text_and_telegram_utf16_limit():
    original = "Синтетический текст 🗓️\n" * 1000
    chunks = pages(original)
    assert "".join(chunks) == original
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 3500 for chunk in chunks)


def test_overnight_requires_explicit_end_date():
    with pytest.raises(OwnerError, match="полные даты"):
        parsed('/add "Лаборатория" 2026-12-09 23:00 00:30 lab')
    action = parsed('/add "Лаборатория" 2026-12-09T23:00 2026-12-10T00:30 lab').action
    assert action.times.start == local_at(date(2026, 12, 9), time(23))
    assert action.times.end == local_at(date(2026, 12, 10), time(0, 30))


def test_edit_title_with_explicit_overnight_dates():
    action = parsed('/edit e42 2026-12-09T23:00 2026-12-10T00:30 lab title="Синтетическое занятие"').action
    assert action.title == "Синтетическое занятие"
    assert action.category == "lab"
    assert action.times.end == local_at(date(2026, 12, 10), time(0, 30))


def test_unknown_natural_title_needs_no_category_or_date_prompt():
    value = parse("встреча в субботу 17:30-21:30", now=datetime(2098, 6, 12, tzinfo=timezone.utc))
    assert value.question is None and not value.choices
    action = value.action
    assert isinstance(action, AddEvent)
    assert action.title == "встреча" and action.category is None
    assert action.times.start.weekday() == 5
    assert action.times.start.time() == time(17, 30)
    assert action.times.end.time() == time(21, 30)
    assert action.times.busy_start is None
    assert action.times.busy_end is None
    assert action.remember is None


def test_natural_exact_date_preserves_title_without_added_time():
    value = parsed("Синтетический семинар 2098-06-11 9:00–10:00")
    assert value.action.title == "Синтетический семинар"
    assert value.action.times.start == local_at(date(2098, 6, 11), time(9))
    assert value.action.times.end == local_at(date(2098, 6, 11), time(10))


def test_natural_known_category_never_requires_legacy_margins():
    category = OwnerCategory("sample", "Synthetic", before=None, after=None)
    value = parse("Synthetic 2098-06-11 09:00-10:00", now=NOW, categories=(category,))
    assert isinstance(value.action, AddEvent)
    assert value.question is None and value.new_rule is None


def test_natural_conflicting_explicit_date_and_weekday_is_not_applied():
    with pytest.raises(OwnerError, match="расходятся"):
        parsed("Synthetic 2098-06-11 в понедельник 09:00-10:00")


def test_natural_date_and_title_request_only_missing_time():
    value = parsed("Синтетический семинар в субботу")
    assert value.action is None
    assert value.question == "Укажите время начала и окончания."


@pytest.mark.parametrize("dates", [
    "14 декабря и 15 декабря",
    "14 и 15 декабря",
    "14–15 декабря",
    "14, 15 декабря",
    "2026-12-14 и 2026-12-15",
])
def test_multiple_explicit_dates_share_exact_time_without_reentry(dates):
    value = parsed(f"Семинар с 10:00 по 19:00 {dates}")
    assert value.question is None and not value.choices and value.new_rule is None
    assert isinstance(value.action, AddEvents)
    assert tuple(event.times.start.date() for event in value.action.events) == (date(2026, 12, 14), date(2026, 12, 15))
    for event in value.action.events:
        assert event.title == "Семинар"
        assert event.times.start.time() == time(10)
        assert event.times.end.time() == time(19)
        assert event.times.end - event.times.start == timedelta(hours=9)
        assert event.remember is None


@pytest.mark.parametrize("interval", ["10–19", "с10до19", "10:15-19:45", "с 10:15 по 19:45"])
def test_compact_intervals_and_russian_dates(interval):
    fields = event_text(f"Семинар 14 декабря {interval}", reference=NOW.date())
    assert fields.title == "Семинар" and fields.day == date(2026, 12, 14)
    assert fields.start == (time(10, 15) if ":" in interval else time(10))
    assert fields.end == (time(19, 45) if ":" in interval else time(19))


@pytest.mark.parametrize("description, expected", [
    ("2 января", date(2027, 1, 2)),
    ("2 января 2029", date(2029, 1, 2)),
    ("2 июля", date(2026, 7, 2)),
    ("в эту субботу", date(2026, 12, 5)),
    ("в следующую субботу", date(2026, 12, 12)),
    ("завтра", date(2026, 12, 4)),
])
def test_limited_rollovers_and_relative_weekdays(description, expected):
    value = parsed(f"Семинар {description} 10:00–11:00")
    assert value.action.times.start.date() == expected


def test_slash_add_accepts_complete_natural_text():
    value = parsed("/add Семинар с 10:00 по 19:00 14 и 15 декабря")
    assert isinstance(value.action, AddEvents)


def test_title_conjunction_is_not_removed_with_dates():
    value = parsed("Искусство и дизайн 14 декабря и 15 декабря 10–19")
    assert tuple(event.title for event in value.action.events) == ("Искусство и дизайн",) * 2


def test_cancellation_by_russian_date_and_title_and_reference_choices():
    assert parsed("Отмени лабораторию 3 декабря").action == Cancel(ENTRY.ref)
    extra = OwnerEntry("e2", ENTRY.title, ENTRY.timing, ENTRY.category)
    value = parse("Отмени лабораторию 3 декабря", now=NOW, categories=(CATEGORY,), entries=(ENTRY, extra))
    assert value.action is None and len(value.choices) == 2
    assert parsed(value.choices[0][1]).action == Cancel(ENTRY.ref)


def test_move_with_explicit_source_and_target_dates_keeps_actual_duration():
    value = parsed("Перенеси лабораторию 3 декабря на 14 декабря в 11:30")
    assert value.action.ref == ENTRY.ref
    assert value.action.times.start == local_at(date(2026, 12, 14), time(11, 30))
    assert value.action.times.end - value.action.times.start == EVENT.end - EVENT.start


def test_unsupported_destructive_text_never_becomes_new_event():
    value = parsed("Перенеси Семинар 14 декабря 10–19")
    assert value.action is None and value.question


def test_vacation_iso_range_uses_inclusive_endpoints_without_year_prompt():
    assert parsed("Отпуск с 2026-12-21 по 2026-12-24").action == Vacation(date(2026, 12, 21), date(2026, 12, 24))


def test_multiple_explicitly_dated_time_intervals_are_kept_separate():
    action = parsed("Семинар 14 декабря 10–12 и 15 декабря 14–16").action
    assert isinstance(action, AddEvents)
    assert [(event.times.start, event.times.end) for event in action.events] == [
        (local_at(date(2026, 12, 14), time(10)), local_at(date(2026, 12, 14), time(12))),
        (local_at(date(2026, 12, 15), time(14)), local_at(date(2026, 12, 15), time(16))),
    ]
