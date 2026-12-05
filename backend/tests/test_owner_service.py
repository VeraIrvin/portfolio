from datetime import date, datetime, time

import pytest
from alembic import command
from sqlalchemy import insert, select

from app.calendar_admin import InitialCalendar, initialize
from app.calendar_domain import Span
from app.calendar_store import events, exceptions, timing_values
from app.db import create_db_engine
from app.migration import migration_config, upgrade_database
from app.owner_service import OwnerService
from app.owner_types import (
    AddEvent,
    AddEvents,
    Cancel,
    CancelRoutine,
    CategoryDraft,
    Move,
    OwnerError,
    OwnerRule,
    SaveTrip,
    SetCategory,
    SetRoutine,
    Times,
    Vacation,
)
from app.work_calendar import load_work_calendar


def instant(value):
    return datetime.fromisoformat(value + "+03:00")


def window(start="2026-02-02T00:00", end="2026-02-09T00:00"):
    return Span(instant(start), instant(end))


def times(start="2026-02-02T12:00", end="2026-02-02T13:00"):
    return Times(instant(start), instant(end))


@pytest.fixture
def owner(tmp_path):
    database = tmp_path / "synthetic.sqlite3"
    upgrade_database(database)
    engine = create_db_engine(database)
    with engine.connect() as connection:
        initialize(connection, InitialCalendar.model_validate({
            "categories": [{"key": "sample", "name": "Synthetic", "color": "#ABCDEF",
                            "duration": 60, "before": 10, "after": 15}],
            "routines": [{"key": "weekly", "category": "sample", "weekdays": [0],
                          "start": "10:00", "end": "11:00", "trip_policy": "overlap"}],
        }))
    engine.dispose()
    service = OwnerService(database, load_work_calendar(), clock=lambda: instant("2026-02-01T10:00"))
    try:
        yield service
    finally:
        service.close()


def apply(owner, action, confirmed=False):
    preview = owner.preview(action)
    return owner.apply(action, expected=preview.revision, confirmed=confirmed)


def test_original_occurrence_identity_survives_move_and_cancel(owner):
    ref = "r:weekly:2026-02-02"
    moved = times("2026-02-04T15:00", "2026-02-04T16:00")
    apply(owner, Move(ref, moved, "Synthetic moved"))
    entries = owner.snapshot(window())
    assert [(entry.ref, entry.title, entry.timing.event.start) for entry in entries] == [
        (ref, "Synthetic moved", moved.start),
    ]
    apply(owner, Cancel(ref))
    assert owner.snapshot(window()) == []
    with owner.engine.connect() as connection:
        row = connection.execute(select(exceptions)).one()
        assert row.original_day == date(2026, 2, 2)
        assert row.manual and row.event_start is None
    assert owner.snapshot(window("2026-02-09T00:00", "2026-02-10T00:00"))[0].ref == "r:weekly:2026-02-09"


def test_overlap_is_allowed_and_preview_never_writes(owner):
    action = AddEvent("Synthetic conflict", times("2026-02-02T10:30", "2026-02-02T12:00"), "sample")
    preview = owner.preview(action)
    assert not preview.requires_confirmation
    assert [entry.ref for entry in owner.snapshot(window())] == ["r:weekly:2026-02-02"]
    receipt = owner.apply(action, expected=preview.revision)
    assert receipt.change_id > 0
    assert {entry.title for entry in owner.snapshot(window())} == {"Synthetic", "Synthetic conflict"}


def test_revision_notices_other_service_and_independent_sql_changes(owner):
    action = AddEvent("Synthetic first", times(), "sample")
    preview = owner.preview(action)
    # A writer not going through OwnerService must still invalidate the preview.
    with owner.engine.begin() as connection:
        connection.execute(insert(events).values(
            category_id=1, title="Synthetic independent", cancelled=False,
            **timing_values(owner.snapshot(window())[0].timing),
        ))
    with pytest.raises(OwnerError, match="Календарь изменился"):
        owner.apply(action, expected=preview.revision, confirmed=True)
    assert "Synthetic independent" in {entry.title for entry in owner.snapshot(window())}


def test_undo_restores_exact_rows_and_preserves_prior_independent_event(owner):
    independent = apply(owner, AddEvent("Synthetic independent", times(), "sample"))
    entries = owner.snapshot(window())
    target = next(entry for entry in entries if entry.title == "Synthetic independent")
    receipt = apply(owner, Move(target.ref, times("2026-02-05T14:00", "2026-02-05T15:00")))
    owner.undo(receipt.change_id)
    restored = next(entry for entry in owner.snapshot(window()) if entry.ref == target.ref)
    assert restored == target
    assert next(entry for entry in owner.snapshot(window()) if entry.ref.startswith("r:")).title == "Synthetic"
    with pytest.raises(OwnerError):
        owner.undo(independent.change_id)


def test_undo_refuses_new_interval_conflicts_from_external_writer(owner):
    receipt = apply(owner, Cancel("r:weekly:2026-02-02"))
    with owner.engine.begin() as connection:
        connection.execute(insert(events).values(
            category_id=1, title="Synthetic new", cancelled=False,
            event_start=datetime(2026, 2, 2, 7), event_end=datetime(2026, 2, 2, 8),
            busy_start=datetime(2026, 2, 2, 7), busy_end=datetime(2026, 2, 2, 8),
        ))
    with pytest.raises(OwnerError, match="календарь уже изменился"):
        owner.undo(receipt.change_id)
    assert [entry.title for entry in owner.snapshot(window())] == ["Synthetic new"]


def test_category_aliases_defaults_and_explicit_apply_existing(owner):
    apply(owner, SetCategory(CategoryDraft(
        "sample", "Synthetic", aliases=(" Example ",), duration=90, before=30, after=40,
    )))
    original = owner.snapshot(window())[0]
    assert original.timing.busy.start == instant("2026-02-02T10:00")
    apply(owner, AddEvent("Synthetic alias", Times(instant("2026-02-03T12:00")), "EXAMPLE"))
    added = next(entry for entry in owner.snapshot(window()) if entry.title == "Synthetic alias")
    assert added.timing.event.end == instant("2026-02-03T13:30")
    assert added.timing.busy.start == instant("2026-02-03T12:00")
    action = SetCategory(CategoryDraft("sample", "Synthetic", duration=60, before=5, after=5), True)
    assert owner.preview(action).requires_confirmation
    apply(owner, action, confirmed=True)
    entries = owner.snapshot(window())
    assert entries[0].timing.busy.start == instant("2026-02-02T10:00")
    assert next(entry for entry in entries if entry.ref == added.ref).timing.event.end == instant("2026-02-03T13:00")


def test_future_category_defaults_preserve_past_and_explicit_boundaries(owner):
    explicit = Times(
        instant("2026-02-04T10:00"), instant("2026-02-04T11:00"),
        instant("2026-02-04T09:30"), instant("2026-02-04T11:45"),
    )
    apply(owner, AddEvent("Synthetic explicit timing", explicit, "sample"))
    owner.clock = lambda: instant("2026-02-03T11:00")
    apply(owner, SetCategory(CategoryDraft(
        "sample", "Synthetic", duration=90, before=5, after=5,
    ), True), confirmed=True)
    entries = owner.snapshot(window(end="2026-02-10T00:00"))
    assert entries[0].timing.busy.start == instant("2026-02-02T10:00")
    assert entries[1].timing.event.end == explicit.end
    assert entries[1].timing.busy == Span(explicit.start, explicit.end)
    assert entries[2].timing.busy.start == instant("2026-02-09T10:00")


def test_missing_duration_is_atomic_and_legacy_margins_are_ignored(owner):
    with pytest.raises(OwnerError, match="Уточните длительность"):
        owner.preview(AddEvent("Synthetic private title", Times(instant("2026-02-03T12:00"))))
    assert all(category.key != "owner-event" for category in owner.catalog())
    action = AddEvent("Synthetic one-off", times(), remember=CategoryDraft(
        "new", "Synthetic new", duration=None, before=None, after=None,
    ))
    apply(owner, action)
    assert any(category.key == "new" for category in owner.catalog())
    added = next(entry for entry in owner.snapshot(window()) if entry.title == "Synthetic one-off")
    assert added.timing.busy == added.timing.event


def test_remember_alias_collision_rolls_back_event(owner):
    with pytest.raises(OwnerError, match="другой категории"):
        owner.preview(AddEvent("Synthetic", times(), remember=CategoryDraft(
            "duplicate", "Other", aliases=("SYNTHETIC",), duration=60,
        )))
    assert len(owner.catalog()) == 1
    assert [entry.ref for entry in owner.snapshot(window())] == ["r:weekly:2026-02-02"]


def test_trip_real_spans_cancel_and_undo_restore_suppressed_routine(owner):
    action = SaveTrip(window("2026-02-02T09:00", "2026-02-02T12:00"))
    assert owner.preview(action).requires_confirmation
    receipt = apply(owner, action, confirmed=True)
    trip = owner.trips()[0]
    assert trip.timing.event == action.away
    assert trip.timing.busy == action.away
    assert [entry.ref for entry in owner.snapshot(window())] == [trip.ref]
    apply(owner, SaveTrip(window("2026-02-04T09:00", "2026-02-04T12:00"), trip.ref), confirmed=True)
    assert {entry.ref for entry in owner.snapshot(window())} == {trip.ref, "r:weekly:2026-02-02"}
    cancelled = apply(owner, Cancel(trip.ref), confirmed=True)
    assert owner.trips() == []
    owner.undo(cancelled.change_id)
    assert owner.trips()[0].timing.event.start == instant("2026-02-04T09:00")
    assert receipt.change_id < cancelled.change_id


def test_trip_preview_flags_independent_event_and_requires_blocking_category(owner):
    apply(owner, AddEvent("Synthetic appointment", times(), "sample"))
    action = SaveTrip(window("2026-02-03T09:00", "2026-02-03T12:00"))
    preview = owner.preview(action)
    assert preview.requires_confirmation and "пересечение" not in preview.text
    apply(owner, action, confirmed=True)
    assert any(entry.title == "Synthetic appointment" for entry in owner.snapshot(window()))
    apply(owner, SetCategory(CategoryDraft("informational", "Synthetic marker", blocking=False)))
    with pytest.raises(OwnerError, match="блокировать"):
        owner.preview(SaveTrip(action.away, category="informational"))


def test_vacation_exact_days_and_series_cancellation_preserve_manual_events(owner):
    apply(owner, SetRoutine(OwnerRule(
        "weekly", "sample", frozenset({0}), time(10), time(11), skip_vacation=True,
    )), confirmed=True)
    manual = AddEvent("Synthetic independent", times("2026-02-02T15:00", "2026-02-02T16:00"), "sample")
    apply(owner, manual)
    vacation = apply(owner, Vacation(date(2026, 2, 2), date(2026, 2, 2)), confirmed=True)
    assert [entry.title for entry in owner.snapshot(window())] == ["Synthetic independent"]
    owner.undo(vacation.change_id)
    assert {entry.title for entry in owner.snapshot(window())} == {"Synthetic", "Synthetic independent"}
    apply(owner, Move("r:weekly:2026-02-09", times("2026-02-10T10:00", "2026-02-10T11:00")))
    apply(owner, CancelRoutine("weekly", date(2026, 2, 9)), confirmed=True)
    assert owner.snapshot(window("2026-02-09T00:00", "2026-02-12T00:00")) == []
    assert any(entry.title == "Synthetic independent" for entry in owner.snapshot(window()))


def test_free_uses_actual_intervals_and_minimum_duration(owner):
    spans = owner.free(window("2026-02-02T09:00", "2026-02-02T13:00"), 60)
    assert spans == [
        window("2026-02-02T09:00", "2026-02-02T10:00"),
        window("2026-02-02T11:00", "2026-02-02T13:00"),
    ]
    with pytest.raises(OwnerError):
        owner.free(window(), 0)


def test_undo_remember_removes_only_created_category_and_event(owner):
    baseline = owner.snapshot(window())
    receipt = apply(owner, AddEvent(
        "Synthetic remembered", times(),
        remember=CategoryDraft("remembered", "Synthetic remembered", aliases=("New alias",), duration=60),
    ))
    assert any(category.key == "remembered" for category in owner.catalog())
    owner.undo(receipt.change_id)
    assert owner.snapshot(window()) == baseline
    assert all(category.key != "remembered" for category in owner.catalog())


def test_blocking_category_change_is_confirmed_and_undo_restores_rules(owner):
    change = SetCategory(CategoryDraft("sample", "Synthetic", duration=60, blocking=False))
    preview = owner.preview(change)
    assert preview.requires_confirmation
    with pytest.raises(OwnerError, match="подтверждение"):
        owner.apply(change, expected=preview.revision)
    apply(owner, change, confirmed=True)
    assert owner.free(window("2026-02-02T09:00", "2026-02-02T13:00"), 60) == [
        window("2026-02-02T09:00", "2026-02-02T13:00"),
    ]
    original = owner.rules()
    receipt = apply(owner, SetRoutine(OwnerRule(
        "weekly", "sample", frozenset({1}), time(14), time(16),
    )), confirmed=True)
    owner.undo(receipt.change_id)
    assert owner.rules() == original


def test_upgrade_from_calendar_migration_preserves_existing_occurrences(tmp_path):
    database = tmp_path / "synthetic-upgrade.sqlite3"
    config = migration_config()
    config.attributes["database"] = database
    command.upgrade(config, "0002_calendar")
    engine = create_db_engine(database)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO categories (id,slug,name,public_color,blocking,duration,before,after) "
            "VALUES (1,'sample','Synthetic','#ABCDEF',1,60,10,15)"
        )
        connection.exec_driver_sql(
            "INSERT INTO recurrence_rules "
            "(key,category_id,weekday_mask,start,end,mode,skip_vacation,trip_policy) "
            "VALUES ('weekly',1,1,'10:00:00','11:00:00','regular',0,'keep')"
        )
    engine.dispose()
    upgrade_database(database)
    service = OwnerService(database, load_work_calendar())
    try:
        assert service.snapshot(window())[0].ref == "r:weekly:2026-02-02"
        apply(service, SetCategory(CategoryDraft("sample", "Synthetic", duration=90, before=60, after=60)))
        assert service.snapshot(window())[0].timing.busy.start == instant("2026-02-02T10:00")
    finally:
        service.close()


def test_multiple_dates_are_atomic_idempotent_and_undo_together(owner):
    baseline = owner.snapshot(window())
    action = AddEvents((
        AddEvent("Synthetic first", times(), "sample"),
        AddEvent("Synthetic second", times("2026-02-03T12:00", "2026-02-03T13:00"), "sample"),
        AddEvent("Synthetic first", times(), "sample"),
        AddEvent("Synthetic routine", times("2026-02-02T10:00", "2026-02-02T11:00"), "sample"),
    ))
    preview = owner.preview(action)
    assert not preview.requires_confirmation
    assert owner.snapshot(window()) == baseline
    receipt = owner.apply(action, expected=preview.revision)
    assert "пн 02.02.2026 12:00" in receipt.text
    assert "вт 03.02.2026 12:00" in receipt.text
    assert [(entry.title, entry.timing.event.start) for entry in owner.snapshot(window())] == [
        ("Synthetic", instant("2026-02-02T10:00")),
        ("Synthetic first", instant("2026-02-02T12:00")),
        ("Synthetic second", instant("2026-02-03T12:00")),
    ]
    assert apply(owner, action).change_id == 0
    owner.undo(receipt.change_id)
    assert owner.snapshot(window()) == baseline


@pytest.mark.parametrize("existing", [False, True])
def test_choosing_category_preserves_intervals_and_single_batch_undo(owner, existing):
    if existing:
        apply(owner, SetCategory(CategoryDraft("synthetic-gym", "Тренировка", "#112233")))
    baseline = owner.snapshot(window())
    catalog = owner.catalog()
    action = AddEvents((
        AddEvent("Synthetic first", times()),
        AddEvent("Synthetic second", times("2026-02-03T12:00", "2026-02-03T13:00")),
    ))
    receipt = apply(owner, action)
    chosen = owner.categorize_created_events(receipt.change_id, "gym")
    assert chosen.change_id == receipt.change_id
    entries = [item for item in owner.snapshot(window()) if item.ref.startswith("e")]
    assert {item.category for item in entries} == {"synthetic-gym" if existing else "owner-choice-gym"}
    assert [item.timing.event.start for item in entries] == [event.times.start for event in action.events]
    assert [item.timing.event.end for item in entries] == [event.times.end for event in action.events]
    owner.undo(chosen.change_id)
    assert owner.snapshot(window()) == baseline
    assert owner.catalog() == catalog


def test_stale_category_button_does_not_change_other_events(owner):
    created = apply(owner, AddEvent("Synthetic first", times()))
    apply(owner, AddEvent("Synthetic second", times("2026-02-03T12:00", "2026-02-03T13:00")))
    baseline = owner.snapshot(window())
    with pytest.raises(OwnerError, match="Расписание изменилось"):
        owner.categorize_created_events(created.change_id, "meeting")
    assert owner.snapshot(window()) == baseline


def test_delete_day_includes_one_occurrence_and_undo_preserves_series(owner):
    day = date(2026, 2, 2)
    apply(owner, AddEvent("Synthetic appointment", times()))
    revision, entries = owner.deletion_options(day)
    routine, independent = entries
    assert routine.ref == "r:weekly:2026-02-02"
    deleted = owner.apply(Cancel(routine.ref), expected=revision, confirmed=True)
    assert owner.deletion_options(day)[1] == [independent]
    assert [entry.ref for entry in owner.deletion_options(date(2026, 2, 9))[1]] == ["r:weekly:2026-02-09"]
    owner.undo(deleted.change_id)
    assert owner.deletion_options(day)[1] == entries


def test_invalid_later_date_rolls_back_whole_batch(owner):
    action = AddEvents((
        AddEvent("Synthetic valid", times(), "sample"),
        AddEvent("", times("2026-02-03T12:00", "2026-02-03T13:00"), "sample"),
    ))
    revision = owner.preview(AddEvent("Synthetic probe", times(), "sample")).revision
    with pytest.raises(OwnerError, match="название"):
        owner.apply(action, expected=revision)
    assert [entry.ref for entry in owner.snapshot(window())] == ["r:weekly:2026-02-02"]


def test_legacy_persisted_intervals_do_not_extend_availability(owner):
    with owner.engine.begin() as connection:
        connection.execute(insert(events).values(
            category_id=1, title="Synthetic legacy", cancelled=False,
            event_start=datetime(2026, 2, 3, 9), event_end=datetime(2026, 2, 3, 10),
            busy_start=datetime(2026, 2, 3, 8), busy_end=datetime(2026, 2, 3, 11),
        ))
        connection.execute(insert(exceptions).values(
            rule_key="weekly", original_day=date(2026, 2, 2), manual=True,
            event_start=datetime(2026, 2, 2, 9), event_end=datetime(2026, 2, 2, 10),
            busy_start=datetime(2026, 2, 2, 8), busy_end=datetime(2026, 2, 2, 11),
        ))
    for day in ("2026-02-02", "2026-02-03"):
        before = window(f"{day}T11:00", f"{day}T12:00")
        after = window(f"{day}T13:00", f"{day}T14:00")
        assert owner.snapshot(before) == owner.snapshot(after) == []
        assert owner.free(before, 60) == [before]
        assert owner.free(after, 60) == [after]
