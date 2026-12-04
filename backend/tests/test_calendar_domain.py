from datetime import date, datetime, time, timedelta
from itertools import permutations

import pytest

from app.calendar_domain import (
    CalendarInputs,
    CategorySpec,
    Event,
    OccurrenceOverride,
    Routine,
    Span,
    Trip,
    busy_segments,
    event_timing,
    free_spans,
    local_at,
    private_events,
    publication_window,
    visible_windows,
)
from app.work_calendar import load_work_calendar

A = CategorySpec("#AABBCC")
B = CategorySpec("#DDEEFF")


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value + "+03:00")


def samples(window, *, routines=(), overrides=(), events=(), trips=(), vacations=(), work=None):
    return tuple(private_events(CalendarInputs(
        routines, overrides, events, trips, frozenset(vacations), work or {},
    ), window, load_work_calendar()))


def test_overlap_is_visible_in_both_colors_but_not_free() -> None:
    window = Span(instant("2027-01-11T09:00"), instant("2027-01-12T01:00"))
    routines = (
        Routine("first", A, frozenset({0}), time(10, 15), time(18, 30), mode="work"),
        Routine("second", B, frozenset({0}), time(18, 15), time(21, 45)),
        Routine("thursday", A, frozenset({3}), time(9, 15), time(17, 15), mode="work"),
        Routine("sunday", B, frozenset({6}), time(12, 45), time(13, 30)),
    )
    events = samples(window, routines=routines)
    assert [color for _, color in busy_segments(events, window)] == [A.color, B.color]
    assert list(free_spans(events, window)) == [
        Span(window.start, instant("2027-01-11T10:15")),
        Span(instant("2027-01-11T21:45"), window.end),
    ]
    rest = Span(instant("2027-01-14T09:00"), instant("2027-01-18T00:00"))
    assert [item.timing.event.start for item in samples(rest, routines=routines)] == [
        instant("2027-01-14T09:15"), instant("2027-01-17T12:45"),
    ]


def test_one_occurrence_cancellation_wins_after_import_and_move_is_not_a_duplicate() -> None:
    friday, sunday = date(2027, 1, 15), date(2027, 1, 17)
    window = Span(instant("2027-01-15T00:00"), instant("2027-01-25T00:00"))
    routines = (
        Routine("exercise", A, frozenset({4}), time(16), time(17)),
        Routine("lesson", B, frozenset({6}), time(12), time(13)),
    )
    moved = event_timing(B, instant("2027-01-16T15:00"), end=instant("2027-01-16T16:00"))
    alternatives = (
        OccurrenceOverride("exercise", friday, False, moved),
        OccurrenceOverride("exercise", friday, True, None),
        OccurrenceOverride("lesson", sunday, False, moved),
    )
    for overrides in permutations(alternatives):
        assert sorted(event.timing.event.start for event in samples(
            window, routines=routines, overrides=overrides,
        )) == [moved.event.start, instant("2027-01-22T16:00"), instant("2027-01-24T12:00")]


def test_official_calendar_vacation_and_manual_override() -> None:
    window = Span(instant("2027-02-19T00:00"), instant("2027-02-25T00:00"))
    rules = (
        Routine("work", A, frozenset(range(5)), time(11), time(18), mode="work"),
        Routine("transfer", A, frozenset(), time(11), time(18), mode="transfer"),
        Routine("activity", B, frozenset({0, 4}), time(15), time(16)),
    )
    calendar = samples(window, routines=rules, vacations=(date(2027, 2, 19),))
    assert [(item.category, item.timing.event.start) for item in calendar] == [
        (B, instant("2027-02-19T15:00")), (A, instant("2027-02-20T11:00")),
        (B, instant("2027-02-22T15:00")), (A, instant("2027-02-24T11:00")),
    ]
    assert calendar[1].timing.event.end == instant("2027-02-20T18:00")
    monday = date(2027, 2, 22)
    assert instant("2027-02-22T11:00") in [item.timing.event.start for item in samples(
        window, routines=rules, work={monday: "working"},
    )]
    short = Span(instant("2027-04-30T09:00"), instant("2027-05-01T00:00"))
    assert samples(short, routines=rules)[0].timing.event.end == instant("2027-04-30T18:00")


def test_vacation_range_suppresses_work_including_saturday_but_keeps_personal_time() -> None:
    friday, saturday = date(2027, 2, 19), date(2027, 2, 20)
    window = Span(local_at(friday), local_at(date(2027, 2, 21)))
    routines = (
        Routine("work", A, frozenset(range(5)), time(11), time(18), mode="work"),
        Routine("transfer", A, frozenset(), time(11), time(18), mode="transfer"),
        Routine("personal", B, frozenset({4, 5}), time(18), time(19)),
        Routine("optional", B, frozenset({4, 5}), time(9), time(10), skip_vacation=True),
    )
    appointment_category = CategorySpec("#FFFFFF", duration=60, before=30, after=45)
    appointment = Event(
        appointment_category,
        event_timing(
            appointment_category,
            instant("2027-02-19T13:00"),
        ),
        "appointment",
    )
    result = samples(
        window, routines=routines, events=(appointment,), vacations=(friday, saturday),
        work={friday: "working", saturday: "transferred"},
    )
    assert [(event.ref, event.timing.event.start) for event in result] == [
        ("appointment", instant("2027-02-19T13:00")),
        ("r:personal:2027-02-19", instant("2027-02-19T18:00")),
        ("r:personal:2027-02-20", instant("2027-02-20T18:00")),
    ]
    assert result[0].timing.busy == Span(
        instant("2027-02-19T12:30"), instant("2027-02-19T14:45"),
    )


@pytest.mark.parametrize("manual", (False, True))
def test_vacation_filters_imported_overrides_on_replacement_day_but_respects_owner(manual) -> None:
    friday, saturday = date(2027, 2, 19), date(2027, 2, 20)
    window = Span(local_at(friday), local_at(date(2027, 2, 23)))
    routines = (
        Routine("work", A, frozenset(range(5)), time(11), time(18), mode="work"),
        Routine("transfer", A, frozenset(), time(11), time(18), mode="transfer"),
        Routine("personal", B, frozenset({4, 5}), time(18), time(19)),
        Routine("optional", B, frozenset({4}), time(9), time(10), skip_vacation=True),
    )
    overrides = (
        OccurrenceOverride("work", date(2027, 2, 18), manual, event_timing(
            A, local_at(friday, time(11)), end=local_at(friday, time(18)),
        )),
        OccurrenceOverride("transfer", saturday, manual, event_timing(
            A, local_at(saturday, time(11)), end=local_at(saturday, time(18)),
        )),
        OccurrenceOverride("personal", friday, manual, event_timing(
            B, local_at(friday, time(19)), end=local_at(friday, time(20)),
        )),
        OccurrenceOverride("optional", friday, manual, event_timing(
            B, local_at(friday, time(9)), end=local_at(friday, time(10)),
        )),
        OccurrenceOverride("work", friday, manual, event_timing(
            A, instant("2027-02-21T11:00"), end=instant("2027-02-21T18:00"),
        )),
    )
    result = samples(
        window, routines=routines, overrides=overrides, vacations=(friday, saturday),
    )
    assert {event.ref for event in result} == {
        "r:personal:2027-02-19", "r:personal:2027-02-20", "r:work:2027-02-19",
    } | ({
        "r:work:2027-02-18", "r:transfer:2027-02-20", "r:optional:2027-02-19",
    } if manual else set())


def test_appointment_timing_defaults_and_explicit_values() -> None:
    category = CategorySpec("#FFFFFF", duration=75, before=35, after=45)
    start = instant("2027-01-11T16:20")
    timing = event_timing(category, start)
    assert timing.event == Span(start, instant("2027-01-11T17:35"))
    assert timing.busy == Span(instant("2027-01-11T15:45"), instant("2027-01-11T18:20"))
    explicit = event_timing(
        category, start, end=instant("2027-01-11T18:50"),
        busy_start=instant("2027-01-11T16:00"), busy_end=instant("2027-01-11T19:00"),
    )
    assert explicit.busy == Span(instant("2027-01-11T16:00"), instant("2027-01-11T19:00"))
    assert explicit.event.end == instant("2027-01-11T18:50")
    floating = CategorySpec("#FFFFFF", duration=45)
    for hour in (13, 17):
        actual = instant(f"2027-01-11T{hour:02}:20")
        assert event_timing(floating, actual).event == Span(actual, actual + timedelta(minutes=45))
    with pytest.raises(ValueError, match="duration"):
        event_timing(A, start)
    with pytest.raises(ValueError, match="Departure"):
        event_timing(CategorySpec("#FFFFFF", duration=30, before=None), start)


def test_trip_buffers_preserve_independent_events_and_buffer_day_routines() -> None:
    window = Span(instant("2027-01-14T09:00"), instant("2027-01-19T09:00"))
    depart, arrive = instant("2027-01-15T12:00"), instant("2027-01-17T15:00")
    trip = Trip(A, Span(depart, arrive))
    exercise = Routine("exercise", B, frozenset({3, 4, 6, 0}), time(16), time(17), trip_policy="overlap")
    lesson = Routine("lesson", B, frozenset({6}), time(17), time(18), trip_policy="day")
    work = Routine("work", B, frozenset({4}), time(13), time(14), mode="work")
    explicit = Event(B, event_timing(B, instant("2027-01-17T12:00"), end=instant("2027-01-17T13:00")))
    confirmed = samples(window, routines=(exercise, lesson, work), trips=(trip,), events=(explicit,))
    assert trip.timing.busy == Span(depart - timedelta(days=1), arrive + timedelta(days=1))
    assert explicit in confirmed
    assert [event.timing.event.start for event in confirmed if event.category == B] == [
        explicit.timing.event.start, instant("2027-01-14T16:00"), instant("2027-01-15T13:00"),
        instant("2027-01-17T16:00"), instant("2027-01-18T16:00"),
    ]


def test_midnight_and_half_open_boundaries() -> None:
    window = Span(instant("2028-02-29T00:30"), instant("2028-02-29T10:00"))
    awake = [Span(window.start, instant("2028-02-29T01:00")), Span(instant("2028-02-29T09:00"), window.end)]
    assert list(visible_windows(window)) == awake
    event = Event(A, event_timing(A, instant("2028-02-28T23:40"), end=instant("2028-02-29T00:50")))
    assert list(free_spans((event,), window)) == [
        Span(instant("2028-02-29T00:50"), awake[0].end), awake[1],
    ]
    assert not Span(event.timing.event.end, awake[0].end).overlaps(event.timing.event)
    assert publication_window(instant("2027-12-31T23:59")).end == local_at(date(2028, 3, 1))
    assert publication_window(instant("2028-01-01T00:00")).end == local_at(date(2028, 4, 1))
