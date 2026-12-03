import asyncio
from datetime import datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from starlette.requests import Request

from app import calendar_api, meeting_api
from app.calendar_admin import InitialCalendar, initialize
from app.calendar_store import calendar_settings, events
from app.config import Settings
from app.db import create_db_engine
from app.main import create_app
from app.meeting_requests import MeetingRequests
from app.migration import upgrade_database
from app.sync_notices import notices
from app.work_calendar import load_work_calendar

API = "/schedule/api/public/meeting-requests"
CALENDAR = "/schedule/api/public/calendar"
NOW = datetime.fromisoformat("2027-12-31T23:30:00+03:00")
SUCCESS = {"message": "Request sent. This is not a confirmed meeting."}
SAMPLE = {"name": "Synthetic Guest", "telegram_username": "@SyntheticGuest", "comment": "Synthetic purpose",
          "date": "2028-01-03", "start_time": "11:00", "end_time": "11:30", "next_day": False}


@pytest.fixture
def app_and_db(tmp_path, monkeypatch):
    monkeypatch.setattr(calendar_api, "utc_now", lambda: NOW)
    settings = Settings(tmp_path / "sandbox.sqlite3", tmp_path / "dist")
    with TestClient(create_app(settings)) as client:
        yield client, settings.database


def provision(database, *, published=True):
    upgrade_database(database)
    engine = create_db_engine(database)
    try:
        with engine.connect() as connection:
            initialize(connection, InitialCalendar.model_validate({
                "categories": [{"key": "sample", "name": "Synthetic", "color": "#ABCDEF"}],
                "events": [{"category": "sample", "title": "Private synthetic title", "timing": {
                    "start": "2028-01-03T11:30:00+03:00", "end": "2028-01-03T12:00:00+03:00",
                }}],
            }))
        if published:
            with engine.begin() as connection:
                connection.execute(update(calendar_settings).values(published=True))
    finally:
        engine.dispose()


def send(client, *, key=None, **changes):
    return client.post(API, json={**SAMPLE, **changes}, headers={"Idempotency-Key": key or str(uuid4())})


def test_pending_is_private_replay_is_idempotent_and_acceptance_publishes_only_busy(app_and_db):
    client, database = app_and_db
    provision(database)
    key = str(uuid4())
    assert client.get(CALENDAR).json()["busy"] == [
        {"start": "2028-01-03T11:30:00+03:00", "end": "2028-01-03T12:00:00+03:00",
         "color": "#ABCDEF", "label": "Busy"},
    ]
    first = send(client, key=key)
    assert first.status_code == 201 and first.json() == SUCCESS
    assert first.headers["cache-control"] == "no-store"
    replay = send(client, key=key, telegram_username="syntheticguest")
    assert replay.status_code == 200 and replay.json() == SUCCESS
    assert send(client, key=key, comment="Different synthetic purpose").status_code == 409
    assert len(client.get(CALENDAR).json()["busy"]) == 1
    assert client.get(API).status_code == 405
    assert client.get(API + "/1").status_code == 404
    assert client.get("/schedule/api/owner/requests").status_code == 401

    engine = create_db_engine(database)
    try:
        service = MeetingRequests(engine, load_work_calendar(), clock=lambda: NOW)
        item, = service.list_open()
        assert item.status == "pending" and item.telegram_username == "syntheticguest"
        with engine.connect() as connection:
            notice, = connection.execute(select(notices)).all()
            assert all(value.lower() not in str(notice).lower() for value in (
                SAMPLE["name"], SAMPLE["comment"], "syntheticguest",
            ))
        updated = service.decide(item.id, "accept", expected=item.version)
        assert updated.status == "accepted"
        assert service.decide(item.id, "accept", expected=item.version).status == "accepted"
        with engine.connect() as connection:
            titles = connection.scalars(select(events.c.title)).all()
        assert len(titles) == 2 and SAMPLE["name"] not in " ".join(titles)
    finally:
        engine.dispose()

    calendar = client.get(CALENDAR)
    assert calendar.json()["busy"][0] == {"start": "2028-01-03T11:00:00+03:00",
                                       "end": "2028-01-03T11:30:00+03:00", "color": "#C6CBD3", "label": "Busy"}
    assert all(value.lower() not in calendar.text.lower() for value in (
        SAMPLE["name"], SAMPLE["comment"], "syntheticguest", "Private synthetic title",
    ))
    assert send(client, key=key).status_code == 200
    assert send(client).status_code == 409


@pytest.mark.parametrize(("fields", "code"), [
    ({"start_time": "11:27", "end_time": "11:32"}, 409),
    ({"date": "2027-12-31", "start_time": "23:29", "end_time": "23:50"}, 422),
    ({"start_time": "01:00", "end_time": "01:05"}, 422),
    ({"start_time": "08:59", "end_time": "09:30"}, 422),
    ({"start_time": "11:04", "end_time": "11:08"}, 422),
    ({"start_time": "11:04", "end_time": "11:04"}, 422),
    ({"start_time": "11:00:00"}, 422),
    ({"next_day": "false"}, 422),
    ({"date": "2028-02-30"}, 422),
    ({"date": "2028-02-29", "start_time": "23:50", "end_time": "00:01", "next_day": True}, 422),
    ({"start_time": "23:00", "end_time": "00:30"}, 422),
    ({"start_time": "23:00", "end_time": "01:01", "next_day": True}, 422),
    ({"telegram_username": "https://example.invalid/synthetic"}, 422),
    ({"name": "\u0000synthetic-private"}, 422),
    ({"comment": "x" * 2001}, 422),
    ({"email": "synthetic@example.invalid"}, 422),
])
def test_server_rejects_bad_ranges_and_input_without_echo(app_and_db, fields, code):
    client, database = app_and_db
    provision(database)
    reply = send(client, **fields)
    assert reply.status_code == code
    assert set(reply.json()) == {"detail"}
    assert "synthetic" not in reply.text.lower()


def test_valid_midnight_and_minute_boundaries(app_and_db):
    client, database = app_and_db
    provision(database)
    assert send(client, date="2027-12-31", start_time="23:52", end_time="00:27", next_day=True).status_code == 201
    assert send(client, date="2028-02-29", start_time="23:55", end_time="00:00", next_day=True).status_code == 201
    assert send(client, start_time="00:55", end_time="01:00").status_code == 201
    assert send(client, start_time="11:13", end_time="11:18").status_code == 201


def test_unpublished_calendar_does_not_store_requests(app_and_db):
    client, database = app_and_db
    assert send(client).status_code == 503
    assert not database.exists()
    provision(database, published=False)
    assert send(client).status_code == 503
    engine = create_db_engine(database)
    try:
        assert not MeetingRequests(engine, load_work_calendar(), clock=lambda: NOW).list_open()
    finally:
        engine.dispose()


def test_transport_limits_and_safe_error_envelopes(app_and_db):
    client, _ = app_and_db
    headers = {"Idempotency-Key": str(uuid4()), "Content-Type": "application/json"}
    assert client.post(API, json=SAMPLE).status_code == 422
    assert client.post(API, json=SAMPLE, headers={"Idempotency-Key": "not-a-uuid"}).status_code == 422
    assert client.post(API, content=b"synthetic-private", headers=headers).status_code == 422
    assert client.post(API, content=b"synthetic-private", headers={**headers, "Content-Type": "text/plain"}).status_code == 415
    assert client.post(API, content=b"x" * (meeting_api.MAX_BODY_BYTES + 1), headers=headers).status_code == 413
    stream = (b"x" * n for n in (meeting_api.MAX_BODY_BYTES, 1))
    assert client.post(API, content=stream, headers=headers).status_code == 413


def test_slow_stream_times_out_without_processing_a_partial_body(monkeypatch):
    monkeypatch.setattr(meeting_api, "BODY_TIMEOUT_SECONDS", 0.01)

    async def receive():
        await asyncio.sleep(0.1)

    body = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
    with pytest.raises(meeting_api.HTTPException) as raised:
        asyncio.run(meeting_api._body(body))
    assert raised.value.status_code == 408
