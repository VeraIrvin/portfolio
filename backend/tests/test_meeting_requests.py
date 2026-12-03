from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError

from app import meeting_requests as module
from app.calendar_admin import InitialCalendar, initialize
from app.calendar_domain import MOSCOW, Span, publication_window
from app.calendar_store import calendar_settings, events
from app.db import Category, create_db_engine
from app.meeting_requests import MeetingError, MeetingRequests, requests
from app.migration import upgrade_database
from app.owner_service import OwnerService
from app.owner_types import Cancel, OwnerError, Vacation
from app.sync_notices import notices
from app.work_calendar import load_work_calendar

NOW = datetime(2027, 1, 15, 10, tzinfo=MOSCOW)


@pytest.fixture
def make_service(tmp_path):
    engines = []

    def make(*, config=None, min_minutes=5):
        path = tmp_path / f"calendar-{len(engines)}.sqlite3"
        upgrade_database(path)
        engine = create_db_engine(path)
        engines.append(engine)
        with engine.connect() as connection:
            initialize(connection, InitialCalendar.model_validate(config or {
                "categories": [{"key": "sample", "name": "Тест", "color": "#ABCDEF"}],
            }))
            connection.execute(update(calendar_settings).values(published=True))
            connection.commit()
        return MeetingRequests(engine, load_work_calendar(), min_minutes=min_minutes,
                               clock=lambda: NOW)

    yield make
    for engine in engines:
        engine.dispose()


def submit(service, key=None, **changes):
    values = dict(name="Synthetic Guest", telegram_username="@sample_guest",
                  date=date(2027, 1, 15), start_time=time(14), end_time=time(15),
                  comment="Synthetic purpose")
    values.update(changes)
    return service.submit(key or uuid4(), **values)


def count(service, table):
    with service.engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(table))


def test_normalized_replay_is_durable_without_reservation_or_outbox_pii(make_service):
    service = make_service()
    key = uuid4()
    assert submit(service, key, name="  Synthetic   Guest  ", telegram_username="@Sample_Guest",
                  comment=" Synthetic purpose ") is True
    assert submit(service, key) is False
    assert submit(service) is True  # Pending requests do not reserve.
    assert count(service, events) == 0
    assert count(service, requests) == 2
    assert count(service, notices) == 2
    request = service.get(1)
    assert request.name == "Synthetic Guest"
    assert request.telegram_username == "sample_guest"
    assert request.start == datetime(2027, 1, 15, 14, tzinfo=MOSCOW)
    assert request.start.tzinfo == MOSCOW
    with service.engine.connect() as connection:
        message = connection.scalar(select(notices.c.message).limit(1))
    assert "/requests 1" in message
    assert "Synthetic" not in message
    assert "sample_guest" not in message
    service.min_minutes = 90
    assert submit(service, key) is False  # Retries survive a changed minimum-duration policy.
    service.clock = lambda: NOW + timedelta(days=30)
    assert submit(service, key) is False  # A persisted retry survives its interval passing.
    with pytest.raises(MeetingError) as error:
        submit(service, key, comment="Different synthetic purpose")
    assert error.value.code == "conflict"


@pytest.mark.parametrize("changes", [
    {"name": " "}, {"name": "x" * 101}, {"name": "Unsafe\x00name"},
    {"telegram_username": "https://t.me/sample_guest"}, {"telegram_username": "bad"},
    {"telegram_username": "@1sample"}, {"telegram_username": "@sample-guest"},
    {"telegram_username": "@sample_guest\nother"}, {"comment": "x" * 2001},
    {"comment": "hidden\x00text"}, {"date": "2027-01-15"},
    {"date": datetime(2027, 1, 15)}, {"start_time": "14:00"},
    {"start_time": time(14, 0, 1)}, {"end_time": time(15, 0, 0, 1)},
    {"start_time": time(14, tzinfo=MOSCOW)}, {"next_day": 1},
    {"start_time": time(8), "end_time": time(10)},
    {"start_time": time(23), "end_time": time(2), "next_day": True},
    {"start_time": time(23), "end_time": time(0)},
    {"start_time": time(14), "end_time": time(14)},
    {"start_time": time(14), "end_time": time(14, 4)},
    {"start_time": time(9), "end_time": time(10)},
    {"date": date(2027, 4, 1)},
])
def test_direct_service_rejects_invalid_fields_and_ranges(make_service, changes):
    service = make_service()
    with pytest.raises(MeetingError) as error:
        submit(service, **changes)
    assert error.value.code == "invalid"
    assert count(service, requests) == 0
    assert count(service, notices) == 0


def test_exact_minutes_night_boundary_horizon_and_configured_minimum(make_service):
    service = make_service(min_minutes=7)
    assert submit(service, start_time=time(14, 1), end_time=time(14, 8))
    assert submit(service, start_time=time(23, 57), end_time=time(1), next_day=True)
    assert submit(service, date=date(2027, 3, 31), start_time=time(23, 53),
                  end_time=time(0), next_day=True)
    with pytest.raises(MeetingError) as error:
        submit(service, date=date(2027, 3, 31), start_time=time(23, 53),
               end_time=time(0, 1), next_day=True)
    assert error.value.code == "invalid"
    assert publication_window(NOW).end.astimezone(MOSCOW).date() == date(2027, 4, 1)
    with pytest.raises(MeetingError):
        submit(service, start_time=time(14, 1), end_time=time(14, 7))
    with pytest.raises(MeetingError):
        service.submit("not-a-uuid", name="Synthetic", telegram_username="sample_guest",
                       date=date(2027, 1, 15), start_time=time(14), end_time=time(15))


def test_post_midnight_date_can_use_remaining_awake_window(make_service):
    service = make_service()
    assert submit(service, date=date(2027, 1, 16), start_time=time(0, 55), end_time=time(1))
    with pytest.raises(MeetingError) as error:
        submit(service, date=date(2027, 1, 16), start_time=time(1), end_time=time(1, 5))
    assert error.value.code == "invalid"


def test_unpublished_and_outbox_failure_do_not_leave_partial_requests(make_service, monkeypatch):
    service = make_service()
    with service.engine.begin() as connection:
        connection.execute(update(calendar_settings).values(published=False))
    with pytest.raises(MeetingError) as error:
        submit(service)
    assert error.value.code == "unavailable"
    with service.engine.begin() as connection:
        connection.execute(update(calendar_settings).values(published=True))

    def fail(*args, **kwargs):
        raise SQLAlchemyError("Synthetic storage failure")

    monkeypatch.setattr(module, "enqueue_notice", fail)
    with pytest.raises(MeetingError) as error:
        submit(service)
    assert error.value.code == "unavailable"
    assert count(service, requests) == 0
    assert count(service, notices) == 0


def test_recurring_busy_override_buffers_and_half_open_boundaries(make_service):
    service = make_service(config={
        "categories": [{"key": "routine", "name": "Синтетическое занятие", "color": "#ABCDEF",
                        "before": 15, "after": 10}],
        "routines": [{"key": "weekly", "category": "routine", "weekdays": [4],
                      "start": "14:00", "end": "15:00"}],
        "exceptions": [{"routine": "weekly", "original_day": "2027-01-22"}],
    })
    with pytest.raises(MeetingError) as error:
        submit(service, start_time=time(13, 50), end_time=time(14))
    assert error.value.code == "conflict"
    assert submit(service, start_time=time(13), end_time=time(13, 45))
    assert submit(service, start_time=time(15, 10), end_time=time(16))
    assert submit(service, date=date(2027, 1, 22))  # Cancelled recurring occurrence is free.


def test_accept_rechecks_conflicts_and_never_duplicates_event(make_service):
    service = make_service()
    submit(service)
    submit(service)
    accepted = service.decide(1, "accept", expected=1)
    assert accepted.status == "accepted" and accepted.version == 2
    assert not accepted.conflict
    assert service.get(2).conflict
    assert service.decide(1, "accept", expected=2) == accepted
    assert service.decide(1, "accept", expected=1) == accepted
    with pytest.raises(MeetingError) as error:
        service.decide(2, "accept", expected=1)
    assert error.value.code == "conflict"
    assert service.get(2).status == "pending"
    assert count(service, events) == 1
    with service.engine.connect() as connection:
        event = connection.execute(select(events)).one()
        category = connection.execute(select(Category).where(Category.slug == "meeting")).one()
    assert event.title == "Встреча" and "Synthetic" not in event.title
    assert category.blocking and category.public_color == "#C6CBD3"


def test_concurrent_conflicting_accepts_have_one_winner(make_service):
    service = make_service()
    submit(service)
    submit(service)
    gate = Barrier(2)

    def accept(request_id):
        gate.wait()
        try:
            return service.decide(request_id, "accept", expected=1).status
        except MeetingError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(accept, (1, 2)))
    assert sorted(results) == ["accepted", "conflict"]
    assert count(service, events) == 1


def test_concurrent_same_key_has_one_request_and_notice(make_service):
    service = make_service()
    key = uuid4()
    gate = Barrier(2)

    def send(_):
        gate.wait()
        return submit(service, key)

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(send, (1, 2))) == [False, True]
    assert count(service, requests) == 1
    assert count(service, notices) == 1


def test_counter_decline_and_stale_buttons_never_reserve(make_service):
    service = make_service()
    submit(service)
    counter = Span(datetime(2027, 1, 15, 16, 3, tzinfo=MOSCOW),
                   datetime(2027, 1, 15, 17, 7, tzinfo=MOSCOW))
    proposed = service.decide(1, "counter", expected=1, counter=counter)
    assert proposed.status == "counterproposed"
    assert proposed.start == counter.start and proposed.end == counter.end
    assert proposed.start.tzinfo == MOSCOW
    assert count(service, events) == 0
    assert submit(service, start_time=time(16, 3), end_time=time(17, 7))
    with pytest.raises(MeetingError) as error:
        service.decide(1, "decline", expected=1)
    assert error.value.code == "stale"
    accepted = service.decide(1, "accept", expected=2)
    assert accepted.start == proposed.start and accepted.end == proposed.end
    assert service.decide(1, "accept", expected=2) == accepted
    with pytest.raises(MeetingError) as error:
        service.decide(1, "accept", expected=1)
    assert error.value.code == "stale"
    assert service.get(2).conflict
    assert service.decide(2, "decline", expected=1).status == "declined"
    assert service.list_open() == []
    assert count(service, events) == 1


def test_counter_checks_busy_now_and_minimum_then_accept_checks_again(make_service):
    service = make_service()
    submit(service)
    submit(service, start_time=time(16), end_time=time(17))
    counter = Span(datetime(2027, 1, 15, 16, tzinfo=MOSCOW),
                   datetime(2027, 1, 15, 17, tzinfo=MOSCOW))
    service.decide(1, "counter", expected=1, counter=counter)
    service.decide(2, "accept", expected=1)
    with pytest.raises(MeetingError) as error:
        service.decide(1, "accept", expected=2)
    assert error.value.code == "conflict"
    with pytest.raises(MeetingError) as error:
        service.decide(1, "counter", expected=2, counter=counter)
    assert error.value.code == "conflict"
    service.clock = lambda: NOW + timedelta(days=1)
    with pytest.raises(MeetingError) as error:
        service.decide(1, "accept", expected=2)
    assert error.value.code == "invalid"
    assert service.decide(1, "decline", expected=2).status == "declined"


def test_existing_category_is_preserved_and_buffers_are_rechecked(make_service):
    service = make_service(config={
        "categories": [{"key": "meeting", "name": "Свой тип", "color": "#123456",
                        "before": 15, "after": 20}],
        "events": [{"category": "meeting", "title": "Синтетический блок", "timing": {
            "start": "2027-01-15T12:00+03:00", "end": "2027-01-15T13:40+03:00",
            "busy_start": "2027-01-15T12:00+03:00", "busy_end": "2027-01-15T13:50+03:00",
        }}],
    })
    submit(service)
    with pytest.raises(MeetingError) as error:
        service.decide(1, "accept", expected=1)
    assert error.value.code == "conflict"  # New meeting's 13:45 buffer collides.
    with service.engine.connect() as connection:
        category = connection.execute(select(Category).where(Category.slug == "meeting")).one()
    assert category.name == "Свой тип" and category.public_color == "#123456"
    assert category.before == 15 and category.after == 20
    assert service.get(1).status == "pending"


def test_nonblocking_meeting_category_cannot_create_unreserved_acceptance(make_service):
    service = make_service(config={"categories": [{
        "key": "meeting", "name": "Свой тип", "color": "#123456", "blocking": False,
    }]})
    submit(service)
    with pytest.raises(MeetingError) as error:
        service.decide(1, "accept", expected=1)
    assert error.value.code == "unavailable"
    assert count(service, events) == 0
    assert service.get(1).status == "pending"


def test_unknown_request_and_pagination_are_safe(make_service):
    service = make_service()
    with pytest.raises(MeetingError) as error:
        service.get(42)
    assert error.value.code == "not_found"
    for _ in range(12):
        submit(service)
    assert [request.id for request in service.list_open()] == list(range(1, 11))
    assert [request.id for request in service.list_open(1)] == [11, 12]
    assert service.list_open(2) == []
    with pytest.raises(MeetingError):
        service.list_open(-1)


def test_accept_invalidates_old_undo_and_manual_cancel_undo_remains_consistent(make_service):
    service = make_service()
    owner = OwnerService(Path(service.engine.url.database), service.holidays, clock=lambda: NOW)
    try:
        action = Vacation(date(2027, 1, 16), date(2027, 1, 17))
        preview = owner.preview(action)
        old_change = owner.apply(action, expected=preview.revision, confirmed=True)
        submit(service)
        submit(service)
        service.decide(1, "accept", expected=1)
        with pytest.raises(OwnerError):
            owner.undo(old_change.change_id)
        cancel = Cancel("e1")
        preview = owner.preview(cancel)
        receipt = owner.apply(cancel, expected=preview.revision, confirmed=True)
        assert not service.get(2).conflict
        assert service.decide(1, "accept", expected=2).status == "accepted"
        assert not service.get(2).conflict  # Repeated acceptance never resurrects a manual cancellation.
        owner.undo(receipt.change_id)
        assert service.get(2).conflict
        assert count(service, events) == 1
    finally:
        owner.close()
