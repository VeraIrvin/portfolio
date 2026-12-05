from datetime import date, datetime, time, timezone

import pytest

from app.calendar_domain import EventTiming, Span, local_at
from app.owner_text import pages, parse
from app.owner_types import (
    AddEvent,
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


def test_weekday_add_requires_exact_date_selection():
    value = parsed("В субботу с 14 до 17 лаборатория")
    assert value.action is None
    assert [label for label, _ in value.choices] == ["2026-12-05", "2026-12-12"]
    action = parsed(value.choices[0][1]).action
    assert isinstance(action, AddEvent)
    assert action.times.start == local_at(date(2026, 12, 5), time(14))
    assert action.times.end == local_at(date(2026, 12, 5), time(17))
    assert action.times.busy_start is None  # resolved atomically from the selected category


def test_weekday_move_uses_known_duration_and_exact_date_selection():
    value = parsed("Перенеси лабораторию на субботу в 11")
    assert value.action is None
    # Alias forms resolve event/category names rather than requiring exact spelling.
    assert value.choices
    action = parsed(value.choices[0][1]).action
    assert isinstance(action, Move)
    assert action.ref == ENTRY.ref
    assert action.times.end == local_at(date(2026, 12, 5), time(12, 15))


def test_vacation_without_year_asks_and_full_year_is_exact():
    assert parsed("С 21 по 24 декабря отпуск").action is None
    assert "год" in parsed("С 21 по 24 декабря отпуск").question
    assert parsed("С 21 по 24 декабря 2026 отпуск").action == Vacation(date(2026, 12, 21), date(2026, 12, 24))


def test_natural_evening_free_query_is_this_moscow_week():
    assert parsed("Когда я свободна на этой неделе вечером?").query == ("free", "2026-11-30", "2026-12-06", "evening")


def test_full_natural_date_needs_no_weekday_guess():
    action = parsed("2026-12-09 с 13:15 до 15:45 лаборатория").action
    assert action.times.start == local_at(date(2026, 12, 9), time(13, 15))
    assert action.times.end == local_at(date(2026, 12, 9), time(15, 45))


@pytest.mark.parametrize("text", [
    'В субботу с 14 до 17 синтетическая встреча',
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
    assert [day for day, _ in value.choices] == ["2026-12-05", "2026-12-12"]
    action = parse(value.choices[0][1], now=NOW, categories=(category,), entries=entries).action
    assert action.ref == ENTRY.ref
    assert action.times.end == local_at(date(2026, 12, 5), time(12, 15))


def test_unknown_buffer_does_not_become_zero():
    category = OwnerCategory("lab", "Лаборатория", duration=60, before=None)
    with pytest.raises(OwnerError, match="дорогу"):
        parse('/add "Лаборатория" 2026-12-09 13:00 14:00 lab', now=NOW, categories=(category,))


def test_explicit_new_category_does_not_implicitly_remember():
    value = parsed('/add "Синтетический семинар" 2026-12-09 13:00 14:00 before=5 after=10')
    assert value.action.remember is None
    assert value.new_rule.duration == 60
    assert value.new_rule.before == 5
    assert value.action.times.busy_end == local_at(date(2026, 12, 9), time(14, 10))


@pytest.mark.parametrize("scope, apply", [("new", False), ("future", True)])
def test_category_changes_have_explicit_existing_scope(scope, apply):
    value = parsed(f'/rules set lab "Лаборатория" 75 10 15 {scope}')
    assert isinstance(value.action, SetCategory)
    assert value.action.apply_existing is apply


def test_category_duration_edit_keeps_other_settings_and_can_replace_aliases():
    category = OwnerCategory("sample", "Тест", color="#252525", aliases=("пример",), blocking=False)
    change = parse('/rules set sample "Тест" 30 0 - new', now=NOW, categories=(category,)).action
    assert (change.draft.color, change.draft.blocking, change.draft.aliases, change.draft.after) == (
        "#252525", False, ("пример",), None,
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


def test_unknown_natural_title_has_exact_date_choices_and_neutral_buffers():
    value = parse("встреча в субботу 17:30-21:30", now=datetime(2098, 6, 12, tzinfo=timezone.utc))
    assert value.action is None
    assert value.choices
    action = parse(value.choices[0][1], now=datetime(2098, 6, 12, tzinfo=timezone.utc)).action
    assert isinstance(action, AddEvent)
    assert action.title == "встреча" and action.category is None
    assert action.times.start.weekday() == 5
    assert action.times.start.time() == time(17, 30)
    assert action.times.end.time() == time(21, 30)
    assert action.times.busy_start == action.times.start
    assert action.times.busy_end == action.times.end
    assert action.remember is None


def test_natural_exact_date_preserves_title_and_explicit_buffers():
    value = parsed("Синтетический семинар 2098-06-11 9:00–10:00 дорога 5/7")
    assert value.action.title == "Синтетический семинар"
    assert value.action.times.start == local_at(date(2098, 6, 11), time(9))
    assert value.action.times.busy_start == local_at(date(2098, 6, 11), time(8, 55))


def test_natural_known_category_unknown_buffers_asks_only_for_buffers():
    category = OwnerCategory("sample", "Synthetic", before=None, after=None)
    value = parse("Synthetic 2098-06-11 09:00-10:00", now=NOW, categories=(category,))
    assert value.action is None
    assert "дороги" in value.question


def test_natural_conflicting_explicit_date_and_weekday_is_not_applied():
    with pytest.raises(OwnerError, match="расходятся"):
        parsed("Synthetic 2098-06-11 в понедельник 09:00-10:00")


def test_natural_date_and_title_request_only_missing_time():
    value = parsed("Синтетический семинар в субботу")
    assert value.action is None
    assert value.question == "Укажите время начала и окончания, например 09:00–10:00."


def test_known_category_explicit_natural_buffers_stay_categorized():
    value = parsed("Лаборатория 2098-06-11 09:00-10:00 дорога 5/7")
    assert value.action.category == "lab"
    assert value.action.times.busy_start == local_at(date(2098, 6, 11), time(8, 55))
    assert value.new_rule is None
