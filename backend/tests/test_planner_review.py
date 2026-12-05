"""Synthetic review facts; no document text, real schedules, or Telegram calls."""
import json
from datetime import datetime, time

import pytest
from sqlalchemy import insert, select, update

from app.calendar_admin import InitialCalendar, initialize
from app.calendar_domain import MOSCOW
from app.calendar_store import events, exceptions, routines
from app.db import Category, create_db_engine
from app.migration import upgrade_database
from app.owner_service import aliases
from app.owner_types import OwnerError
from app.planner_reconcile import (
    _catalog,
    _defaults,
    _queue,
    objects,
    pending,
    reconcile,
    resolve_pending,
)
from app.planner_review import MissingReviewTime, PlannerReviews

NOW = datetime(2098, 6, 10, 8, tzinfo=MOSCOW)


@pytest.fixture
def review(tmp_path):
    database = tmp_path / 'synthetic.sqlite3'
    upgrade_database(database)
    engine = create_db_engine(database)
    with engine.connect() as connection:
        initialize(connection, InitialCalendar.model_validate({
            'categories': [
                {'key': 'sample', 'name': 'Synthetic', 'color': '#ABCDEF',
                 'duration': 60, 'before': 10, 'after': 15},
                {'key': 'other', 'name': 'Other', 'color': '#ABCDEF',
                 'duration': 60, 'before': 0, 'after': 0},
            ], 'routines': [],
        }))
    yield PlannerReviews(database), engine
    engine.dispose()


def queue(engine, *, kind='review', day='2098-06-11', reason='unknown_or_ambiguous_category', **facts):
    proposal = dict(date=day, reason=reason, evidence='synthetic-evidence', **facts)
    with engine.begin() as connection:
        _queue(connection, 'synthetic', kind, proposal)
        return connection.execute(select(pending).order_by(pending.c.id.desc())).first()


def ready(engine, day='2098-06-11'):
    with engine.connect() as connection:
        categories, catalog = _catalog(connection)
        category = categories['sample']
        defaults = _defaults(next(item for item in catalog if item['key'] == category.slug))
    return queue(engine, kind='import_add', day=day, reason='manual_import',
                 category_key='sample', category_id=category.id, title=category.name,
                 start=day + 'T09:00:00+03:00', end=day + 'T10:00:00+03:00',
                 before=10, after=15, defaults=defaults)


def test_navigation_sections_and_upcoming_priority(review):
    service, engine = review
    diagnostic = queue(engine, day='2098-06', reason='unknown_layout')
    unclear = queue(engine, title='Synthetic')
    later = ready(engine, '2098-06-13')
    earlier = ready(engine)
    past = ready(engine, '2098-06-09')
    assert service.browse('ready', now=NOW).id == earlier.id
    assert service.browse('ready', earlier.id, now=NOW).id == later.id
    assert service.browse('ready', earlier.id, -1, now=NOW).id == later.id
    assert service.browse('clarify', now=NOW).id == unclear.id
    assert service.card(past.id).id == past.id
    assert service.notification(diagnostic.id, past.id, now=NOW).id == earlier.id
    assert service.notification(diagnostic.id, unclear.id, now=NOW).id == unclear.id


@pytest.mark.parametrize('reason', ['unknown_graphics', 'ocr_unavailable', 'ocr_deferred', 'ocr_uncertain'])
def test_unreadable_graphic_is_not_an_owner_review_card(review, reason):
    service, engine = review
    graphic = queue(engine, reason=reason)
    item = queue(engine, day='2098-06-12', reason='unresolved_native_note')
    assert service.browse('clarify', now=NOW).id == item.id
    assert service.notification(graphic.id, graphic.id, now=NOW) is None


@pytest.mark.parametrize('facts', [
    {'start': '2098-06-11T16:00:00+03:00'},
    {'title': 'Synthetic'},
])
def test_notification_offers_useful_clarification_without_approval(review, facts):
    service, engine = review
    diagnostic = queue(engine, day='2098-06', reason='unknown_layout')
    blank = queue(engine)
    useful = queue(engine, **facts)
    card = service.notification(diagnostic.id, useful.id, now=NOW)
    assert card.id == useful.id and card.section == 'clarify'
    assert card.can_edit and card.action is None
    assert service.notification(diagnostic.id, blank.id, now=NOW) is None
    complete = ready(engine, '2098-06-13')
    assert service.notification(diagnostic.id, complete.id, now=NOW).id == complete.id


def test_notification_saturday_appointment_needs_clarification(review):
    service, engine = review
    row = queue(engine, day='2098-06-14', reason='missing_time', title='Synthetic')
    assert datetime.fromisoformat('2098-06-14').weekday() == 5
    card = service.notification(row.id, row.id, now=NOW)
    assert card.id == row.id and card.start is None and card.can_edit
    assert card.action is None


def test_notification_saturday_visible_note_without_time_or_category(review):
    service, engine = review
    blank = queue(engine, day='2098-06-13')
    note = queue(engine, day='2098-06-14', reason='unresolved_native_note')
    card = service.notification(blank.id, note.id, now=NOW)
    assert card.id == note.id and card.can_edit and card.has_visible_note
    assert card.start is None and card.title is None and card.action is None
    assert 'запись' in card.reason
    correction = service.prepare_correction(note.id, note.key, 'sample | 16:00 | 17:00')
    assert correction.start == datetime(2098, 6, 14, 16, tzinfo=MOSCOW)


def test_notification_skips_future_blank_month_and_unsafe_input(review):
    service, engine = review
    first = queue(engine, day='2098-07', reason='unknown_layout')
    for day in range(1, 32):
        queue(engine, day=f'2098-07-{day:02d}')
    queue(engine, day='2098-07-01', title='untrusted document text')
    queue(engine, day='2098-07-02', start='not-a-clock')
    last = queue(engine, day='2098-07-03', reason='unsupported_instruction',
                 title='Synthetic', start='2098-07-03T16:00:00+03:00')
    assert service.notification(first.id, last.id, now=NOW) is None
    assert service.browse('ready', now=NOW) is None
    assert service.browse('clarify', now=NOW) is None


def test_date_only_cards_use_moscow_day(review):
    service, engine = review
    row = queue(engine, day='2098-06-11', reason='unresolved_native_note')
    assert service.browse('clarify', now=datetime.fromisoformat('2098-06-10T22:00:00+00:00')).id == row.id
    assert service.browse('clarify', now=datetime.fromisoformat('2098-06-11T22:00:00+00:00')) is None


def test_correction_preview_never_publishes_and_confirmation_is_standalone(review):
    service, engine = review
    row = queue(engine)
    text = 'sample | 09:00 | 10:00 | 5 | 7'
    proposal = service.prepare_correction(row.id, row.key, text)
    assert (proposal.title, proposal.before, proposal.after) == ('Synthetic', 0, 0)
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None
        assert connection.execute(select(pending.c.state)).scalar_one() == 'pending'
    with pytest.raises(OwnerError):
        service.decide(row.id, row.key, 'approve')
    service.apply_correction(row.id, row.key, text, proposal.token)
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.event_start == datetime(2098, 6, 11, 6)
        assert event.busy_start == event.event_start
        assert event.busy_end == event.event_end
        assert connection.execute(select(pending.c.state)).scalar_one() == 'approved'
    with engine.begin() as connection:
        reconcile(connection, {"cells": [{"date": "2098-06-11"}]}, row.source, "new-snapshot")
        assert connection.scalar(select(pending.c.id).where(pending.c.kind == "delete")) is None
        assert not connection.scalar(select(events.c.cancelled))
    with pytest.raises(OwnerError):
        service.apply_correction(row.id, row.key, text, proposal.token)


@pytest.mark.parametrize('text', [
    'sample | 9:00 | 10:00',
    'sample | 09:60 | 10:00', 'sample | 23:00 | 01:00',
    'sample | 09:00 | 09:00', 'sample | 2098-06-12 09:00 | 10:00',
    'sample | 09:00 | 10:00 | 1',
])
def test_invalid_corrections_never_publish(review, text):
    service, engine = review
    row = queue(engine)
    with pytest.raises(OwnerError):
        service.prepare_correction(row.id, row.key, text)
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None


@pytest.mark.parametrize('reason', [
    'unknown_layout', 'duplicate_month', 'unsafe_text', 'unsupported_instruction',
    'travel_or_vacation', 'regular_requires_edit', 'conflicting_evidence', 'unsupported_timing',
])
def test_non_creation_operations_cannot_be_edited(review, reason):
    service, engine = review
    row = queue(engine, reason=reason)
    card = service.card(row.id)
    assert not card.can_edit and card.action is None
    with pytest.raises(OwnerError):
        service.prepare_correction(row.id, row.key, 'sample | 09:00 | 10:00')


def test_stale_row_category_and_changed_proposal_rejected(review):
    service, engine = review
    row = queue(engine)
    text = 'sample | 09:00 | 10:00'
    preview = service.prepare_correction(row.id, row.key, text)
    with pytest.raises(OwnerError):
        service.apply_correction(row.id, row.key, 'sample | 10:00 | 11:00', preview.token)
    with engine.begin() as connection:
        connection.execute(update(Category).where(Category.slug == 'sample').values(duration=90))
    with pytest.raises(OwnerError):
        service.apply_correction(row.id, row.key, text, preview.token)
    refreshed = service.prepare_correction(row.id, row.key, text)
    with engine.begin() as connection:
        connection.execute(update(pending).where(pending.c.id == row.id).values(key='changed-evidence'))
    with pytest.raises(OwnerError):
        service.apply_correction(row.id, row.key, text, refreshed.token)
    with pytest.raises(OwnerError):
        service.decide(row.id, row.key, 'dismiss')
    with pytest.raises(OwnerError):
        resolve_pending(service.database, row.id, 'dismiss', expected_key=row.key)
    # Legacy owner command remains useful without a versioned callback key.
    resolve_pending(service.database, row.id, 'dismiss')


def test_unknown_or_ambiguous_name_does_not_require_a_category(review):
    service, engine = review
    row = queue(engine)
    with engine.begin() as connection:
        category = connection.execute(select(Category).where(Category.slug == 'sample')).one()
        other = connection.execute(select(Category).where(Category.slug == 'other')).one()
        connection.execute(update(Category).where(Category.id == category.id).values(before=None, after=None))
        connection.execute(insert(aliases).values(category_id=category.id, alias='synthetic alias'))
    preview = service.prepare_correction(row.id, row.key, 'sample | 09:00 | 10:00')
    assert (preview.before, preview.after) == (0, 0)
    assert service.prepare_correction(row.id, row.key, 'Synthetic Alias | 09:00 | 10:00 | 0 | 0').title == 'Synthetic'
    assert service.prepare_correction(row.id, row.key, 'synthetic alias extra | 09:00 | 10:00').title == 'synthetic alias extra'
    # A name/key collision between two categories is ambiguous even if one is an exact key.
    with engine.begin() as connection:
        connection.execute(update(Category).where(Category.id == other.id).values(name='sample'))
    service.apply_correction(row.id, row.key, 'sample | 09:00 | 10:00')
    with engine.connect() as connection:
        assert connection.scalar(select(Category.slug).join(events, events.c.category_id == Category.id)) == 'owner-event'


@pytest.mark.parametrize('text', [
    'категория - Synthetic\nвремя начала 17:30, окончание 21:30',
    'категория: Synthetic; начало: 17:30; конец: 21:30.',
    'начало 17:30\nокончание 21:30',
    '17:30–21:30',
])
def test_labeled_correction_applies_once_with_card_date(review, text):
    service, engine = review
    row = queue(engine, title='Synthetic')
    service.apply_correction(row.id, row.key, text)
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.event_start == event.busy_start == datetime(2098, 6, 11, 14, 30)
        assert event.event_end == event.busy_end == datetime(2098, 6, 11, 18, 30)


def test_time_only_applies_even_without_a_known_title(review):
    service, engine = review
    row = queue(engine)
    service.apply_correction(row.id, row.key, '17:30–21:30')
    with engine.connect() as connection:
        item = connection.execute(select(events.c.title, Category.slug)
                                  .join(Category, events.c.category_id == Category.id)).one()
        assert item == ('Событие', 'owner-event')


def test_multiple_correction_dates_ask_only_for_one_date(review):
    service, engine = review
    row = queue(engine)
    with pytest.raises(OwnerError, match='Какую дату'):
        service.prepare_correction(row.id, row.key, 'Synthetic 11 и 12 июня 17:30–21:30')


def test_legacy_pending_margins_do_not_block_approval(review):
    from app.planner_reconcile import _hash

    service, engine = review
    row = ready(engine)
    with engine.begin() as connection:
        _, catalog = _catalog(connection)
        category = next(item for item in catalog if item['key'] == 'sample')
        legacy = {key: value for key, value in category.items() if key != 'evidence'}
        legacy['aliases'] = sorted(legacy['aliases'])
        proposal = json.loads(row.proposal)
        legacy.update(before=proposal['before'], after=proposal['after'])
        proposal['defaults'] = _hash(legacy)
        connection.execute(update(pending).where(pending.c.id == row.id).values(proposal=json.dumps(proposal)))
        connection.execute(update(Category).where(Category.slug == 'sample').values(before=None, after=999))
    assert service.card(row.id).action == 'approve'
    service.decide(row.id, row.key, 'approve')
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.busy_start == event.event_start and event.busy_end == event.event_end

@pytest.mark.parametrize('decision', ['pending', 'approve', 'dismiss'])
def test_policy_upgrade_preserves_review_key_and_decision(review, decision):
    from app.planner_reconcile import _hash, _json, _pending_key

    service, engine = review
    value = {'date': '2098-06-11', 'graphics': [], 'spans': [
        {'text': 'Synthetic 09:00', 'bbox': [10, 20, 100, 30], 'visible': True}]}
    with engine.begin() as connection:
        reconcile(connection, {'cells': [value]}, 'synthetic', 'old', review_only=True)
        row = connection.execute(select(pending)).one()
        proposal = json.loads(row.proposal)
        proposal.update(before=10, after=15)
        _, catalog = _catalog(connection)
        category = next(item for item in catalog if item['key'] == 'sample')
        legacy = {key: value for key, value in category.items() if key != 'evidence'}
        legacy['aliases'] = sorted(legacy['aliases'])
        legacy.update(before=proposal['before'], after=proposal['after'])
        proposal['defaults'] = _hash(legacy)
        key = _pending_key(row.kind, None, proposal, None)
        connection.execute(update(pending).where(pending.c.id == row.id).values(
            proposal=_json(proposal), key=key))
    if decision != 'pending':
        service.decide(row.id, key, decision)
    with engine.begin() as connection:
        connection.execute(update(Category).where(Category.slug == 'sample').values(before=None, after=999))
        report = reconcile(connection, {'cells': [value]}, 'synthetic', 'policy-8', review_only=True)
        current = connection.execute(select(pending)).one()
        assert current.key == key
        assert current.state == {'pending': 'pending', 'approve': 'approved', 'dismiss': 'dismissed'}[decision]
        assert report['new_pending'] == 0


def test_new_existing_event_prevents_confirmation(review):
    service, engine = review
    row = queue(engine)
    text = 'sample | 09:00 | 10:00'
    preview = service.prepare_correction(row.id, row.key, text)
    other = queue(engine, day='2098-06-11', reason='missing_time')
    second_text = 'sample | 11:00 | 12:00'
    second = service.prepare_correction(other.id, other.key, second_text)
    service.apply_correction(other.id, other.key, second_text, second.token)
    with pytest.raises(OwnerError):
        service.apply_correction(row.id, row.key, text, preview.token)
    with engine.connect() as connection:
        assert connection.execute(select(events)).one().event_start == datetime(2098, 6, 11, 8)


def test_regular_guard_and_safe_display(review):
    service, engine = review
    row = queue(engine, title='untrusted document content', start='not-a-clock')
    card = service.card(row.id)
    assert card.title is None and card.start is None and card.end is None
    assert 'untrusted' not in card.reason
    known = ready(engine)
    with engine.begin() as connection:
        category = connection.execute(select(Category).where(Category.slug == 'sample')).one()
        connection.execute(insert(routines).values(key='synthetic-weekly', category_id=category.id,
            mode='regular', weekday_mask=1, start=time(9), end=time(10),
            skip_vacation=False, trip_policy='keep'))
    assert service.card(known.id).action is None
    with pytest.raises(OwnerError):
        service.prepare_correction(row.id, row.key, 'sample | 09:00 | 10:00')


@pytest.mark.parametrize(('ends', 'changed'), [(time(16), False), (time(17), True)])
def test_end_only_whole_hour_matches_only_the_shown_occurrence(review, ends, changed):
    service, engine = review
    with engine.begin() as connection:
        category = connection.scalar(select(Category.id).where(Category.slug == 'sample'))
        connection.execute(insert(routines).values(
            key='synthetic-weekly', category_id=category, mode='regular',
            weekday_mask=1 << datetime(2098, 6, 11).weekday(), start=time(15), end=ends,
            skip_vacation=False, trip_policy='keep'))
    row = queue(engine, start='2098-06-11T15:00:00+03:00')
    service.apply_correction(row.id, row.key, 'закончится в 16\nкатегория - Synthetic')
    with engine.connect() as connection:
        assert connection.scalar(select(pending.c.state)) == 'approved'
        assert connection.scalar(select(routines.c.end)) == ends
        assert connection.execute(select(events.c.id)).first() is None
        override = connection.execute(select(exceptions)).one_or_none()
        if changed:
            assert override.manual and override.original_day.isoformat() == '2098-06-11'
            assert override.event_end == datetime(2098, 6, 11, 13)
        else:
            assert override is None


def test_changed_row_evidence_without_key_change_invalidates_preview(review):
    service, engine = review
    row = queue(engine)
    text = 'sample | 09:00 | 10:00'
    preview = service.prepare_correction(row.id, row.key, text)
    changed = json.loads(row.proposal)
    changed['evidence'] = 'different-synthetic-evidence'
    with engine.begin() as connection:
        connection.execute(update(pending).where(pending.c.id == row.id).values(proposal=json.dumps(changed)))
    with pytest.raises(OwnerError):
        service.apply_correction(row.id, row.key, text, preview.token)
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None


def test_owner_tombstone_cannot_be_bypassed_by_correction(review):
    service, engine = review
    first = queue(engine)
    text = 'sample | 09:00 | 10:00'
    preview = service.prepare_correction(first.id, first.key, text)
    service.apply_correction(first.id, first.key, text, preview.token)
    with engine.begin() as connection:
        connection.execute(update(objects).values(tombstone=True))
    next_row = queue(engine, day='2098-06-12')
    with pytest.raises(OwnerError):
        service.prepare_correction(next_row.id, next_row.key, text)


def test_natural_unknown_title_applies_directly_with_the_card_weekday(review):
    service, engine = review
    row = queue(engine, day='2098-06-15', reason='unresolved_native_note')
    text = 'встреча в субботу 17:30-21:30'
    preview = service.prepare_correction(row.id, row.key, text)
    assert preview.title == 'встреча'
    assert preview.start == datetime(2098, 6, 14, 17, 30, tzinfo=MOSCOW)
    assert preview.end == datetime(2098, 6, 14, 21, 30, tzinfo=MOSCOW)
    assert (preview.before, preview.after) == (0, 0)
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None
        assert set(connection.scalars(select(Category.name))) == {'Synthetic', 'Other'}
    service.apply_correction(row.id, row.key, text)
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.title == 'встреча'
        assert event.event_start == datetime(2098, 6, 14, 14, 30)
        assert 'встреча' not in set(connection.scalars(select(Category.name)))


def test_end_only_preserves_known_start_and_does_not_require_travel(review):
    service, engine = review
    with engine.begin() as connection:
        connection.execute(update(Category).where(Category.slug == 'sample').values(before=None, after=None))
    row = queue(engine, title='Synthetic', start='2098-06-11T17:30:00+03:00')
    service.apply_correction(row.id, row.key, 'встреча закончится в 21:30')
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.title == 'Synthetic'
        assert event.event_start == event.busy_start == datetime(2098, 6, 11, 14, 30)
        assert event.event_end == event.busy_end == datetime(2098, 6, 11, 18, 30)


@pytest.mark.parametrize('reply', ['17:00', '17', 'в 17:00'])
def test_single_clock_saves_missing_end_without_asking_for_start(review, reply):
    service, engine = review
    row = queue(engine, start='2098-06-11T16:00:00+03:00')
    service.apply_correction(row.id, row.key, reply)
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.event_start == datetime(2098, 6, 11, 13)
        assert event.event_end == datetime(2098, 6, 11, 14)


def test_single_clock_before_known_start_does_not_save(review):
    service, engine = review
    row = queue(engine, start='2098-06-11T16:00:00+03:00')
    with pytest.raises(OwnerError, match='позже начала'):
        service.apply_correction(row.id, row.key, '15:00')
    with engine.connect() as connection:
        assert connection.scalar(select(pending.c.state)) == 'pending'
        assert connection.execute(select(events.c.id)).first() is None


def test_end_only_without_start_keeps_the_end_for_a_short_answer(review):
    service, engine = review
    row = queue(engine)
    with pytest.raises(MissingReviewTime, match='начинается') as missing:
        service.apply_correction(row.id, row.key, 'встреча закончится в 21:30')
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None
    service.apply_correction(row.id, row.key, missing.value.complete('в 17:30'))
    with engine.connect() as connection:
        event = connection.execute(select(events)).one()
        assert event.event_start == datetime(2098, 6, 11, 14, 30)
        assert event.event_end == datetime(2098, 6, 11, 18, 30)


def test_natural_correction_inherits_only_missing_trusted_card_fields(review):
    service, engine = review
    row = ready(engine)
    preview = service.prepare_correction(row.id, row.key, '17:30–21:30')
    assert preview.title == 'Synthetic'
    assert preview.start == datetime(2098, 6, 11, 17, 30, tzinfo=MOSCOW)
    assert (preview.before, preview.after) == (0, 0)
    title_only = service.prepare_correction(row.id, row.key, 'sample')
    assert title_only.start == datetime(2098, 6, 11, 9, tzinfo=MOSCOW)
    assert title_only.end == datetime(2098, 6, 11, 10, tzinfo=MOSCOW)


def test_natural_move_keeps_duration_from_the_card(review):
    service, engine = review
    row = ready(engine)
    text = 'перенеси на 18:00'
    preview = service.prepare_correction(row.id, row.key, text)
    assert preview.start == datetime(2098, 6, 11, 18, tzinfo=MOSCOW)
    assert preview.end == datetime(2098, 6, 11, 19, tzinfo=MOSCOW)
    service.apply_correction(row.id, row.key, text, preview.token)
    with engine.connect() as connection:
        assert connection.scalar(select(events.c.event_end)) == datetime(2098, 6, 11, 16)


def test_natural_explicit_date_and_token_bind_same_interpretation(review):
    service, engine = review
    row = queue(engine)
    text = 'Synthetic 2098-06-20 09:00-10:00'
    preview = service.prepare_correction(row.id, row.key, text)
    assert preview.start == datetime(2098, 6, 20, 9, tzinfo=MOSCOW)
    with pytest.raises(OwnerError):
        service.apply_correction(row.id, row.key, text.replace('20', '21', 1), preview.token)
    service.apply_correction(row.id, row.key, text, preview.token)
    with engine.connect() as connection:
        assert connection.execute(select(events.c.event_start)).scalar_one() == datetime(2098, 6, 20, 6)


@pytest.mark.parametrize('text', [
    'Synthetic 2098-06-11 в понедельник 09:00-10:00',
    'Synthetic 09:00',
    'Synthetic 09:60-10:00',
])
def test_natural_invalid_dates_and_partial_clocks_never_publish(review, text):
    service, engine = review
    row = ready(engine)
    with pytest.raises(OwnerError):
        service.prepare_correction(row.id, row.key, text)
    with engine.connect() as connection:
        assert connection.execute(select(events)).first() is None


def test_neutral_correction_cannot_bypass_existing_owner_event(review):
    service, engine = review
    row = queue(engine)
    text = 'Синтетический семинар 09:00-10:00'
    preview = service.prepare_correction(row.id, row.key, text)
    service.apply_correction(row.id, row.key, text, preview.token)
    next_row = queue(engine, reason='missing_time')
    with pytest.raises(OwnerError, match='ручное изменение'):
        service.prepare_correction(next_row.id, next_row.key, 'Синтетический семинар 11:00-12:00')
