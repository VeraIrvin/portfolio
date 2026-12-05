"""Synthetic private planner facts only; no real planner text or fingerprints."""

import hashlib
import json
from datetime import UTC, date, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select, update

from app.calendar_admin import InitialCalendar, initialize
from app.calendar_api import calendar_router
from app.calendar_store import calendar_settings, events, exceptions, vacations
from app.config import Settings
from app.db import Category, create_db_engine
from app.migration import upgrade_database
from app.owner_service import OwnerService, aliases
from app.owner_types import Cancel, OwnerError
from app.planner_reconcile import (
    list_pending,
    objects,
    pending,
    reconcile,
    resolve_pending,
)
from app.work_calendar import load_work_calendar


def cell(day="2026-02-02", text="Synthetic 12:00", fingerprint=None):
    fingerprint = fingerprint or hashlib.sha256(text.encode()).hexdigest()
    return {"date": day, "bbox": [0, 0, 120, 100], "graphics": [],
            "text_fingerprint": fingerprint, "render_fingerprint": fingerprint,
            "spans": ([{"text": text, "bbox": [10, 20, 110, 30],
                        "visible": True, "struck": False}] if text else [])}


def payload(*cells):
    return {"cells": list(cells)}


@pytest.fixture
def planner(tmp_path):
    database = tmp_path / "synthetic.sqlite3"
    upgrade_database(database)
    engine = create_db_engine(database)
    with engine.connect() as connection:
        initialize(connection, InitialCalendar.model_validate({
            "categories": [{"key": "sample", "name": "Synthetic", "color": "#ABCDEF",
                            "duration": 60, "before": 10, "after": 15},
                           {"key": "lesson", "name": "Lesson", "color": "#ABCDEF",
                            "duration": 60, "before": 0, "after": 0}],
            "routines": [{"key": "weekly", "category": "lesson", "weekdays": [0],
                          "start": "10:00", "end": "11:00", "trip_policy": "keep"}],
        }))
    yield database, engine
    engine.dispose()


def run(engine, *cells, version="v1"):
    with engine.begin() as connection:
        return reconcile(connection, payload(*cells), "planner", version)


def test_semantic_identity_ignores_cell_hash_and_uses_moscow(planner):
    _, engine = planner
    assert run(engine, cell())["added"] == 1
    assert run(engine, cell(fingerprint="b"), version="v2") == dict(added=0, updated=0, pending=0, conflicts=0, new_pending=0)
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.event_start == datetime(2026, 2, 2, 9)
        assert event.busy_start == event.event_start
        assert event.busy_end == event.event_end


def test_legacy_margins_preserve_import_identity(planner):
    from app.planner_reconcile import _hash, _json

    _, engine = planner
    run(engine, cell())
    with engine.begin() as connection:
        obj = connection.execute(select(objects)).one()
        proposal = json.loads(obj.proposal)
        proposal.update(before=10, after=15)
        signature = _hash(proposal)
        connection.execute(update(objects).where(objects.c.id == obj.id).values(
            proposal=_json(proposal), signature=signature))
        connection.execute(update(Category).where(Category.slug == "sample").values(before=None, after=999))
    assert run(engine, cell(), version="policy-8") == dict(
        added=0, updated=0, pending=0, conflicts=0, new_pending=0)
    with engine.connect() as connection:
        assert connection.scalar(select(objects.c.signature)) == signature


def test_transaction_rollback_includes_identity_and_pending(planner):
    _, engine = planner
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        reconcile(connection, payload(cell(), cell("2026-02-03", "Unknown 12:00")), "planner", "v1")
        connection.rollback()
        assert connection.execute(select(events)).all() == []
        assert connection.execute(select(objects)).all() == []
        assert connection.execute(select(pending)).all() == []


def test_unique_transfer_retains_event_id(planner):
    _, engine = planner
    run(engine, cell())
    with engine.connect() as connection:
        original = connection.execute(select(events)).one().id
    assert run(engine, cell(text=""), cell("2026-02-03"), version="v2")["updated"] == 1
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.id == original
        assert event.event_start == datetime(2026, 2, 3, 9)


def test_missing_or_ambiguous_cells_do_not_delete_or_move(planner):
    _, engine = planner
    run(engine, cell())
    assert run(engine)["pending"] == 0
    assert run(engine, cell(text="Uncertain"))["pending"] == 1
    result = run(engine, cell("2026-02-03"))
    assert result["updated"] == result["added"] == 0
    with engine.connect() as connection:
        assert not connection.execute(select(events)).one().cancelled
        assert connection.execute(select(events)).one().event_start.day == 2


def test_blank_cell_proposes_only_explicit_owner_deletion(planner):
    database, engine = planner
    run(engine, cell())
    assert run(engine, cell(text=""), version="v2")["pending"] == 1
    with engine.connect() as connection:
        item = connection.execute(select(pending)).one()
        assert not connection.execute(select(events)).one().cancelled
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    resolve_pending(database, item.id, "delete")
    run(engine, cell(), version="v3")
    with engine.connect() as connection:
        assert connection.execute(select(events)).one().cancelled
        assert connection.execute(select(objects)).one().tombstone


def test_reappearance_supersedes_delete_callback(planner):
    database, engine = planner
    run(engine, cell())
    run(engine, cell(text=""), version="v2")
    with engine.connect() as connection:
        item = connection.execute(select(pending)).one()
    run(engine, cell(), version="v3")
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "delete")
    with engine.connect() as connection:
        assert not connection.execute(select(events)).one().cancelled


def test_manual_cancellation_and_undo_between_imports_still_tombstones(planner):
    database, engine = planner
    run(engine, cell())
    owner = OwnerService(database, load_work_calendar())
    try:
        with engine.connect() as connection:
            event_id = connection.execute(select(events)).one().id
        preview = owner.preview(Cancel(f"e{event_id}"))
        owner.apply(Cancel(f"e{event_id}"), expected=preview.revision, confirmed=True)
        owner.undo()
        result = run(engine, cell(text="Synthetic 13:00"), version="v2")
        assert result["conflicts"] == 1
        with engine.connect() as connection:
            assert connection.execute(select(events)).one().event_start.hour == 9
            assert connection.execute(select(objects)).one().tombstone
    finally:
        owner.close()


def test_direct_manual_edit_is_preserved_and_cannot_be_approved_over(planner):
    database, engine = planner
    run(engine, cell())
    with engine.begin() as connection:
        connection.execute(update(events).values(title="Owner title"))
    assert run(engine, cell(), version="v2")["conflicts"] == 1
    with engine.connect() as connection:
        item = connection.execute(select(pending)).one()
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    assert str(item.id) in list_pending(database)
    resolve_pending(database, item.id, "dismiss")
    with engine.connect() as connection:
        assert connection.execute(select(events)).one().title == "Owner title"


def test_recurring_lesson_dedup_and_provable_move_use_occurrence_exception(planner, monkeypatch):
    _, engine = planner
    monkeypatch.setenv("SCHEDULE_PLANNER_LESSON_CATEGORIES", "lesson")
    assert run(engine, cell(text="Lesson 10:00"))["added"] == 0
    assert run(engine, cell(text=""), cell("2026-02-03", "Lesson 14:00"), version="v2")["updated"] == 1
    with engine.connect() as connection:
        assert connection.execute(select(events)).all() == []
        exception = connection.execute(select(exceptions)).one()
        assert exception.rule_key == "weekly"
        assert exception.original_day.isoformat() == "2026-02-02"
        assert not exception.manual
        assert exception.event_start == datetime(2026, 2, 3, 11)


def test_complete_ambiguous_addition_requires_approval(planner):
    database, engine = planner
    run(engine, cell())
    run(engine, cell("2026-02-03"), version="v2")
    with engine.connect() as connection:
        item = connection.execute(select(pending).where(pending.c.kind == "add")).one()
    resolve_pending(database, item.id, "approve")
    with engine.connect() as connection:
        assert {row.event_start.day for row in connection.execute(select(events))} == {2, 3}
    assert run(engine, cell(), cell("2026-02-03"), version="v3")["added"] == 0


def test_private_sticker_config_rejects_bad_data_without_echo(planner, tmp_path, monkeypatch):
    _, engine = planner
    path = tmp_path / "stickers.json"
    path.write_text(json.dumps({"sample": ["not-a-private-fingerprint"]}))
    monkeypatch.setenv("SCHEDULE_PLANNER_STICKERS_FILE", str(path))
    with pytest.raises(OwnerError) as error:
        run(engine, cell())
    assert "not-a-private-fingerprint" not in str(error.value)


def test_distant_same_category_change_is_not_an_automatic_transfer(planner):
    _, engine = planner
    run(engine, cell())
    report = run(engine, cell(text=""), cell("2026-03-03"), version="v2")
    assert report["updated"] == report["added"] == 0
    with engine.connect() as connection:
        assert connection.execute(select(events)).one().event_start == datetime(2026, 2, 2, 9)


def test_missing_recurring_marker_never_proposes_cancellation(planner):
    _, engine = planner
    run(engine, cell(text="Lesson 10:00"))
    assert run(engine, cell(text=""), version="v2")["pending"] == 0
    with engine.connect() as connection:
        assert connection.execute(select(exceptions)).all() == []
        assert connection.execute(select(pending)).all() == []


@pytest.mark.parametrize("later", [[], [cell(text="Uncertain")]])
def test_missing_or_ambiguous_evidence_invalidates_delete_callback(planner, later):
    database, engine = planner
    run(engine, cell())
    run(engine, cell(text=""), version="v2")
    with engine.connect() as connection:
        item = connection.execute(select(pending).where(pending.c.kind == "delete")).one()
    run(engine, *later, version="v3")
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "delete")


def test_exact_manual_oneoff_is_not_duplicated_or_adopted(planner):
    _, engine = planner
    run(engine, cell())
    with engine.begin() as connection:
        # Leave the confirmed event as a manually owned, unlinked entry.
        connection.execute(delete(objects))
    result = run(engine, cell(), version="v2")
    assert result["added"] == 0
    assert result["pending"] == 0
    with engine.connect() as connection:
        assert connection.execute(select(objects)).all() == []
        assert connection.execute(select(events)).one().event_start == datetime(2026, 2, 2, 9)


def test_alias_change_reprocesses_same_payload_without_duplicate_or_stale_review(planner):
    _, engine = planner
    unknown = cell(text="Alias 12:00")
    assert run(engine, unknown)["pending"] == 1
    with engine.begin() as connection:
        category_id = connection.scalar(select(Category.id).where(Category.slug == "sample"))
        connection.execute(insert(aliases).values(alias="alias", category_id=category_id))
    assert run(engine, unknown)["added"] == 1
    assert run(engine, unknown)["added"] == 0
    with engine.connect() as connection:
        assert connection.execute(select(pending).where(pending.c.state == "pending")).all() == []
        assert connection.execute(select(events)).one().event_start == datetime(2026, 2, 2, 9)


def test_unconfigured_recurring_shift_is_pending_not_duplicate(planner):
    _, engine = planner
    result = run(engine, cell(text=""), cell("2026-02-03", "Lesson 14:00"))
    assert result["added"] == result["updated"] == 0
    assert result["pending"] == result["new_pending"] == 1
    with engine.connect() as connection:
        assert connection.execute(select(events)).all() == []
        assert connection.execute(select(exceptions)).all() == []


def test_configured_initial_lesson_shift_targets_original_occurrence(planner, monkeypatch):
    _, engine = planner
    monkeypatch.setenv("SCHEDULE_PLANNER_LESSON_CATEGORIES", "lesson")
    report = run(engine, cell(text=""), cell("2026-02-04", "Lesson 14:00"))
    assert report["updated"] == 1
    assert report["added"] == 0
    with engine.connect() as connection:
        exception = connection.execute(select(exceptions)).one()
        assert exception.original_day.isoformat() == "2026-02-02"
        assert exception.event_start == datetime(2026, 2, 4, 11)
        assert connection.execute(select(events)).all() == []


def test_vacation_import_is_exact_and_removal_requires_confirmation(planner):
    database, engine = planner
    with engine.begin() as connection:
        connection.execute(insert(vacations).values(day=date(2026, 2, 4)))
    assert run(engine, cell(text="Vacation"), cell("2026-02-04", "Vacation"))["added"] == 1
    assert run(engine, cell(text=""), cell("2026-02-04", ""), version="v2")["pending"] == 1
    with engine.connect() as connection:
        item = connection.execute(select(pending).where(pending.c.kind == "delete")).one()
        assert set(connection.scalars(select(vacations.c.day))) == {date(2026, 2, 2), date(2026, 2, 4)}
    resolve_pending(database, item.id, "delete")
    assert run(engine, cell(text="Vacation"), version="v3")["added"] == 0
    with engine.connect() as connection:
        assert list(connection.scalars(select(vacations.c.day))) == [date(2026, 2, 4)]


def test_invalidated_month_reviews_are_deduplicated_and_never_delete_events(planner):
    database, engine = planner
    run(engine, cell())
    layout = {"horizon_start": "2026-02-01", "horizon_end": "2026-02-28", "months": []}
    with engine.begin() as connection:
        first = reconcile(connection, layout, "planner", "v2")
        repeated = reconcile(connection, layout, "planner", "v3")
        assert (first["pending"], first["new_pending"], repeated["pending"], repeated["new_pending"]) == (1, 1, 1, 0)
        assert not connection.execute(select(events)).one().cancelled
    assert "нет проверенной месячной страницы" in list_pending(database)
    with engine.begin() as connection:
        recovered = dict(layout, months=[{"month": "2026-02", "status": "matched"}], cells=[cell()])
        assert reconcile(connection, recovered, "planner", "v4")["pending"] == 0
    assert list_pending(database) == "Нет ожидающих предложений."


def test_approved_sticker_needs_no_time_on_matching_routine_day(planner, tmp_path, monkeypatch):
    _, engine = planner
    config = tmp_path / "synthetic-stickers.json"
    signature = "b" * 64
    config.write_text(json.dumps({"lesson": [signature]}))
    monkeypatch.setenv("SCHEDULE_PLANNER_STICKERS_FILE", str(config))
    regular, extra = cell(text=""), cell("2026-02-03", "")
    for item in (regular, extra):
        item["graphics"] = [{"kind": "fill-image", "fingerprint": signature}]
    report = run(engine, regular, extra)
    assert (report["added"], report["pending"]) == (0, 1)
    with engine.connect() as connection:
        proposal = json.loads(connection.scalar(select(pending.c.proposal)))
        assert proposal["date"] == "2026-02-03" and proposal["reason"] == "missing_time"
        assert connection.execute(select(events)).first() is None


@pytest.mark.parametrize("clock", ["", " 10:00–11:00", " 10:00–12:00", " 11:00–12:00"])
def test_ocr_duplicate_supersedes_stale_review_but_keeps_changed_time(planner, clock):
    from app.planner_recognition import sanitize_ocr

    database, engine = planner
    value = cell(text="")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "synthetic"}]
    assert run(engine, value)["pending"] == 1
    value["ocr"] = sanitize_ocr(["Lesson" + clock])
    expected = int(clock in (" 10:00–12:00", " 11:00–12:00"))
    assert run(engine, value, version="v2")["pending"] == expected
    with engine.connect() as connection:
        assert connection.scalar(select(pending.c.state).where(pending.c.id == 1)) == "superseded"
        assert connection.execute(select(events.c.id)).first() is None
        assert connection.execute(select(exceptions.c.rule_key)).first() is None
    assert (list_pending(database) == "Нет ожидающих предложений.") is (not expected)


@pytest.mark.parametrize("dismissed", [False, True])
def test_existing_wrapped_note_cleanup_keeps_timed_card_and_its_decision(planner, monkeypatch, dismissed):
    from app import planner_recognition

    database, engine = planner
    value = cell()
    value["spans"] = [
        {"text": text, "bbox": [10, 20 + i * 15, 110, 30 + i * 15], "visible": True}
        for i, text in enumerate(("19:30", "Evening", "Workshop"))
    ]
    with monkeypatch.context() as legacy:
        legacy.setattr(planner_recognition, "_wrapped_line", lambda *_: False)
        assert run(engine, value)["pending"] == 2
    with engine.connect() as connection:
        timed, fragment = connection.execute(select(pending).order_by(pending.c.id)).all()
    if dismissed:
        resolve_pending(database, timed.id, "dismiss")
    with engine.begin() as connection:
        result = reconcile(connection, dict(payload(value), reprocess=True), "planner", "v2")
        assert (result["pending"], result["new_pending"]) == (int(not dismissed), 0)
        assert dict(connection.execute(select(pending.c.id, pending.c.state)).tuples().all()) == {
            timed.id: "dismissed" if dismissed else "pending", fragment.id: "superseded",
        }


def test_sticker_does_not_duplicate_a_cancelled_routine(planner, tmp_path, monkeypatch):
    database, engine = planner
    config = tmp_path / "synthetic-stickers.json"
    signature = "c" * 64
    config.write_text(json.dumps({"lesson": [signature]}))
    monkeypatch.setenv("SCHEDULE_PLANNER_STICKERS_FILE", str(config))
    owner = OwnerService(database, load_work_calendar())
    try:
        action = Cancel("r:weekly:2026-02-02")
        owner.apply(action, expected=owner.preview(action).revision)
    finally:
        owner.close()
    value = cell(text="")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": signature}]
    assert run(engine, value)["pending"] == 1


def test_cell_diff_limits_recognition_to_changes_and_neighbors(planner, monkeypatch):
    from app import planner_cache

    _, engine = planner
    scanned = []
    original = planner_cache.recognize

    def recognize(value, catalog):
        scanned.append(value["date"])
        return original(value, catalog)

    monkeypatch.setattr(planner_cache, "recognize", recognize)
    days = [cell(f"2026-02-{day:02d}", "") for day in range(2, 7)]
    run(engine, *days)
    scanned.clear()
    days[2] = cell("2026-02-04")
    assert run(engine, *days, version="v2")["added"] == 1
    assert scanned == ["2026-02-03", "2026-02-04", "2026-02-05"]


def test_native_text_next_to_separate_raster_automatically_publishes_busy(planner, monkeypatch):
    database, engine = planner
    with engine.begin() as connection:
        connection.execute(update(calendar_settings).values(published=True))
    monkeypatch.setattr("app.calendar_api.utc_now", lambda: datetime(2026, 2, 1, tzinfo=UTC))
    app = FastAPI()
    app.include_router(calendar_router(Settings(database, database.parent), engine, load_work_calendar()))
    value = cell(text="Synthetic 12:00")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "synthetic-unapproved",
                          "bbox": [10, 50, 40, 70]}]
    with TestClient(app) as client:
        route = "/schedule/api/public/calendar"
        baseline = client.get(route).json()["busy"]
        report = run(engine, value)
        assert report["added"] == 1 and report["pending"] == report["new_pending"] == 0
        with engine.connect() as connection:
            assert connection.execute(select(pending)).first() is None
            assert connection.execute(select(events)).one().event_start == datetime(2026, 2, 2, 9)
        public = client.get(route)
        added, = [item for item in public.json()["busy"] if item not in baseline]
        assert added["label"] == "Busy" and added["start"].startswith("2026-02-02T12:00")
        assert "Synthetic" not in public.text
        repeated = run(engine, value, version="v2")
        assert repeated["added"] == repeated["updated"] == repeated["pending"] == 0


def test_incomplete_native_review_is_replaced_when_owner_supplies_duration(planner):
    database, engine = planner
    with engine.begin() as connection:
        connection.execute(update(Category).where(Category.slug == "sample").values(duration=None))
    value = cell()
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "synthetic-unapproved",
                          "bbox": [10, 50, 40, 70]}]
    run(engine, value)
    with engine.begin() as connection:
        first = connection.execute(select(pending)).one()
        assert first.kind == "review"
        assert json.loads(first.proposal)["start"].startswith("2026-02-02T12:00")
        connection.execute(update(Category).where(Category.slug == "sample").values(duration=45))
    assert "время окончания" in list_pending(database)
    with pytest.raises(OwnerError):
        resolve_pending(database, first.id, "approve")
    result = run(engine, value, version="v2")
    assert result["added"] == 1 and result["pending"] == 0
    with engine.connect() as connection:
        assert connection.scalar(select(pending.c.state).where(pending.c.id == first.id)) == "superseded"
        assert connection.execute(select(events)).one().event_end == datetime(2026, 2, 2, 9, 45)
    with pytest.raises(OwnerError):
        resolve_pending(database, first.id, "approve")
    repeated = run(engine, value, version="v3")
    assert repeated["added"] == repeated["pending"] == 0


@pytest.mark.parametrize("decision", ["pending", "approve", "dismiss"])
def test_legacy_native_review_migration_preserves_owner_decisions(planner, monkeypatch, decision):
    from app import planner_cache

    database, engine = planner
    value = cell()
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "synthetic-decoration",
                          "bbox": [10, 50, 40, 70]}]
    original = planner_cache.recognize

    def legacy_recognize(value, catalog):
        return [candidate.model_copy(update={"status": "pending", "reason": "native_review_complete"})
                if candidate.status == "recognized" else candidate
                for candidate in original(value, catalog)]

    with monkeypatch.context() as legacy:
        legacy.setattr(planner_cache, "recognize", legacy_recognize)
        assert run(engine, value, version="legacy")["new_pending"] == 1
    with engine.begin() as connection:
        item = connection.execute(select(pending)).one()
        assert item.kind == "ocr_add"
        # Older deployed cards did not carry provenance. Their identity is stable.
        proposal = json.loads(item.proposal)
        proposal.pop("time_source")
        proposal.pop("duration_source")
        connection.execute(update(pending).where(pending.c.id == item.id).values(proposal=json.dumps(proposal)))
    if decision != "pending":
        resolve_pending(database, item.id, decision)
    upgraded = dict(payload(value), recognition_input_version="native-auto")
    with engine.begin() as connection:
        first = reconcile(connection, upgraded, "planner", "native-auto")
        repeated = reconcile(connection, upgraded, "planner", "native-auto-repeat")
    assert first["added"] == int(decision == "pending")
    assert first["pending"] == first["new_pending"] == 0
    assert repeated["added"] == repeated["updated"] == repeated["pending"] == repeated["new_pending"] == 0
    with engine.connect() as connection:
        rows = connection.execute(select(events)).all()
        assert len(rows) == int(decision != "dismiss")
        assert all(not row.cancelled for row in rows)
        assert len(connection.execute(select(objects)).all()) == int(decision != "dismiss")
        assert connection.scalar(select(pending.c.state).where(pending.c.id == item.id)) == {
            "pending": "superseded", "approve": "approved", "dismiss": "dismissed",
        }[decision]
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    if decision == "dismiss":
        changed = cell(text="Synthetic 13:00")
        changed["graphics"] = value["graphics"]
        assert run(engine, changed, version="new-evidence")["added"] == 1


def ocr_cell(lines=None, status="read"):
    from app.planner_recognition import sanitize_ocr

    value = cell(text="")
    value["graphics"] = [{"kind": "fill-image", "fingerprint": "synthetic-unapproved"}]
    value["ocr"] = sanitize_ocr(lines or ["Synthetic 12:00"]) if status == "read" else {"status": status}
    return value


def test_timed_ocr_and_untimed_native_note_both_reach_owner_queue(planner):
    from app.planner_review import PlannerReviews

    database, engine = planner
    value = ocr_cell(["Synthetic 13:00"])
    value["spans"] = cell(text="Separate synthetic note")["spans"]
    report = run(engine, value)
    assert (report["added"], report["pending"], report["new_pending"]) == (0, 2, 2)
    now = datetime(2026, 2, 1, tzinfo=UTC)
    reviews = PlannerReviews(database)
    timed = reviews.browse("ready", now=now)
    note = reviews.browse("clarify", now=now)
    assert timed.action == "approve" and timed.start.hour == 13
    assert note.has_visible_note and note.start is None


def test_ocr_approval_creates_standalone_once_and_failure_never_deletes(planner):
    database, engine = planner
    value = ocr_cell()
    report = run(engine, value)
    assert report["added"] == report["updated"] == 0
    assert report["pending"] == report["new_pending"] == 1
    with engine.connect() as connection:
        item = connection.execute(select(pending)).one()
        assert item.kind == "ocr_add"
        assert connection.execute(select(events)).first() is None
    assert "Synthetic" in list_pending(database) and "12:00" in list_pending(database)
    resolve_pending(database, item.id, "approve")
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    assert run(engine, value)["pending"] == 0
    run(engine, ocr_cell(status="unavailable"), version="v2")
    run(engine, cell(text=""), version="v3")
    with engine.connect() as connection:
        event, = connection.execute(select(events))
        assert not event.cancelled and event.event_start == datetime(2026, 2, 2, 9)
        assert connection.execute(select(pending).where(pending.c.kind == "delete")).first() is None


@pytest.mark.parametrize("replacement", [None, "changed", "uncertain"])
def test_ocr_source_changes_supersede_approval(planner, replacement):
    database, engine = planner
    run(engine, ocr_cell())
    with engine.connect() as connection:
        item = connection.execute(select(pending)).one()
    if replacement is None:
        run(engine, version="v2")
    elif replacement == "changed":
        run(engine, ocr_cell(["Synthetic 13:00"]), version="v2")
    else:
        run(engine, ocr_cell(status="uncertain"), version="v2")
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None
        assert connection.scalar(select(pending.c.state).where(pending.c.id == item.id)) == "superseded"


def test_ocr_approval_rechecks_duration_defaults(planner):
    database, engine = planner
    run(engine, ocr_cell())
    with engine.begin() as connection:
        item = connection.execute(select(pending)).one()
        connection.execute(update(Category).where(Category.slug == "sample").values(duration=90))
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None


@pytest.mark.parametrize("existing", ["duplicate", "manual", "cancelled", "recurrence"])
def test_ocr_approval_cannot_override_existing_calendar(planner, existing):
    database, engine = planner
    if existing != "recurrence":
        run(engine, cell(text="Synthetic 13:00" if existing == "manual" else "Synthetic 12:00"))
        with engine.begin() as connection:
            if existing == "cancelled":
                connection.execute(update(events).values(cancelled=True))
    value = ocr_cell(["Lesson 12:00"] if existing == "recurrence" else None)
    report = run(engine, value)
    if existing == "duplicate":
        assert report["pending"] == report["new_pending"] == 0
    else:
        with engine.connect() as connection:
            item = connection.execute(select(pending)).one()
        with pytest.raises(OwnerError):
            resolve_pending(database, item.id, "approve")
    with engine.connect() as connection:
        assert len(connection.execute(select(events)).all()) == (0 if existing == "recurrence" else 1)


def test_ocr_partial_and_unknown_output_is_private_and_not_approvable(planner):
    from app.planner_cache import cells as cache

    database, engine = planner
    run(engine, ocr_cell(["Synthetic", "Private synthetic secret 14:00"]))
    with engine.connect() as connection:
        rows = connection.execute(select(pending)).all()
        persisted = "".join(row.proposal for row in rows)
        persisted += "".join(connection.scalars(select(cache.c.candidates)))
        assert all(row.kind == "review" for row in rows)
        assert "Private synthetic secret" not in persisted
        proposals = {value["reason"]: value for row in rows if (value := json.loads(row.proposal))}
        assert "start" not in proposals["ocr_partial"]
        unresolved = proposals["unknown_or_ambiguous_category"]
        assert datetime.fromisoformat(unresolved["start"]).hour == 14
        assert unresolved["time_source"] == "ocr"
        assert not {"end", "title", "category_key"} & unresolved.keys()
        assert connection.execute(select(events)).first() is None
    assert "Private synthetic secret" not in list_pending(database)
    for row in rows:
        with pytest.raises(OwnerError):
            resolve_pending(database, row.id, "approve")


def test_ocr_disable_supersedes_pending_approval(planner):
    database, engine = planner
    value = ocr_cell()
    run(engine, value)
    with engine.connect() as connection:
        item = connection.execute(select(pending)).one()
    del value["ocr"]
    run(engine, value, version="v2")
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    with engine.connect() as connection:
        assert connection.scalar(select(pending.c.state).where(pending.c.id == item.id)) == "superseded"
        assert connection.execute(select(events)).first() is None


def test_ocr_approval_rechecks_new_calendar_events(planner):
    database, engine = planner
    run(engine, ocr_cell())
    with engine.begin() as connection:
        item = connection.execute(select(pending)).one()
        reconcile(connection, payload(cell()), "other-source", "v1")
    with pytest.raises(OwnerError):
        resolve_pending(database, item.id, "approve")
    with engine.connect() as connection:
        event, = connection.execute(select(events))
        assert event.event_start == datetime(2026, 2, 2, 9)


def test_ocr_approval_does_not_need_workers_private_sticker_config(planner, tmp_path, monkeypatch):
    database, engine = planner
    config = tmp_path / "synthetic-stickers.json"
    config.write_text(json.dumps({"sample": ["b" * 64]}))
    monkeypatch.setenv("SCHEDULE_PLANNER_STICKERS_FILE", str(config))
    run(engine, ocr_cell())
    with engine.connect() as connection:
        item = connection.execute(select(pending)).one()
    monkeypatch.delenv("SCHEDULE_PLANNER_STICKERS_FILE")
    resolve_pending(database, item.id, "approve")
    with engine.connect() as connection:
        event, = connection.execute(select(events))
        assert event.event_start == datetime(2026, 2, 2, 9)
