from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, update

from app import calendar_api
from app.calendar_admin import InitialCalendar, initialize
from app.calendar_store import calendar_settings, events, stored, trips
from app.config import Settings
from app.db import create_db_engine
from app.main import create_app
from app.migration import upgrade_database

API = "/schedule/api/public/calendar"


def sample_event(start, end, *, category="synthetic", cancelled=False):
    return {
        "category": category, "title": "DO-NOT-PUBLISH-EXAMPLE", "cancelled": cancelled,
        "timing": {"start": start + "+03:00", "end": end + "+03:00"},
    }


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(calendar_api, "utc_now", lambda: datetime.fromisoformat("2027-12-31T23:30+03:00"))
    settings = Settings(tmp_path / "private.sqlite3", tmp_path / "dist")
    with TestClient(create_app(settings)) as client:
        yield client, settings.database


def provision(database, *, publish=True, monochrome=False):
    upgrade_database(database)
    engine = create_db_engine(database)
    try:
        config = InitialCalendar.model_validate({
            "monochrome": monochrome,
            "categories": [
                {"key": "synthetic", "name": "FORBIDDEN-EXAMPLE", "color": "#ABCDEF"},
                {"key": "marker", "name": "Marker", "color": "#AAAAAA", "blocking": False},
            ],
            "events": [
                sample_event("2027-12-31T23:00", "2028-01-01T00:45"),
                sample_event("2028-02-29T23:45", "2028-03-01T00:45"),
                sample_event("2028-01-01T05:30", "2028-01-01T09:20"),
                sample_event("2028-01-01T11:00", "2028-01-01T12:00", category="marker"),
                sample_event("2028-01-01T13:00", "2028-01-01T14:00", cancelled=True),
                sample_event("2027-12-31T15:00", "2027-12-31T16:00"),
            ],
        })
        with engine.connect() as connection:
            initialize(connection, config)
        if publish:
            with engine.begin() as connection:
                connection.execute(update(calendar_settings).values(published=True))
    finally:
        engine.dispose()


def test_public_allowlist_and_clipping(sandbox) -> None:
    client, database = sandbox
    provision(database)
    response = client.get(API)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    data = response.json()
    assert set(data) == {"timezone", "server_now", "range_start", "range_end", "busy"}
    assert data["timezone"] == "Europe/Moscow"
    assert data["server_now"] == data["range_start"] == "2027-12-31T23:30:00+03:00"
    assert data["range_end"] == "2028-03-01T00:00:00+03:00"
    assert data["busy"] == [
        {"start": start + "+03:00", "end": end + "+03:00", "label": "Busy", "color": "#ABCDEF"}
        for start, end in [
            ("2027-12-31T23:30:00", "2028-01-01T00:45:00"),
            ("2028-01-01T09:00:00", "2028-01-01T09:20:00"),
            ("2028-02-29T23:45:00", "2028-03-01T00:00:00"),
        ]
    ]
    assert "EXAMPLE" not in response.text


def test_private_query_strings_are_not_echoed_and_ranges_are_intersected(sandbox) -> None:
    client, database = sandbox
    provision(database, monochrome=True)
    invalid = client.get(API, params={"from": "synthetic-private-value"})
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid calendar range"}
    response = client.get(API, params={"from": "2027-12-31T21:11Z", "to": "2027-12-31T21:37Z"})
    assert response.json()["busy"] == [{
        "start": "2028-01-01T00:11:00+03:00", "end": "2028-01-01T00:37:00+03:00",
        "label": "Busy", "color": "#C6CBD3",
    }]
    assert client.get(API, params={"from": "2028-03-01T00:00Z", "to": "2028-03-02T00:00Z"}).json()["busy"] == []


def test_absent_or_paused_schedule_cannot_look_free(sandbox) -> None:
    client, database = sandbox
    absent = client.get(API)
    assert absent.status_code == 503
    assert absent.json() == {"detail": "Schedule unavailable"}
    assert not database.exists()
    provision(database, publish=False)
    paused = client.get(API)
    assert paused.status_code == 503
    assert paused.json() == absent.json()


def test_legacy_event_and_trip_occupancy_uses_actual_intervals(sandbox):
    client, database = sandbox
    provision(database)
    engine = create_db_engine(database)
    try:
        with engine.begin() as connection:
            connection.execute(insert(events).values(
                category_id=1, title="Synthetic legacy", cancelled=False,
                event_start=datetime(2028, 1, 2, 9), event_end=datetime(2028, 1, 2, 10),
                busy_start=datetime(2028, 1, 2, 8), busy_end=datetime(2028, 1, 2, 11),
            ))
            connection.execute(insert(trips).values(
                category_id=1,
                departure=stored(datetime.fromisoformat("2028-01-03T12:00+03:00")),
                arrival=stored(datetime.fromisoformat("2028-01-03T13:00+03:00")),
            ))
        response = client.get(API, params={
            "from": "2028-01-02T09:00+03:00", "to": "2028-01-04T14:00+03:00",
        })
        assert response.json()["busy"] == [
            {"start": f"{day}T12:00:00+03:00", "end": f"{day}T13:00:00+03:00",
             "label": "Busy", "color": "#ABCDEF"}
            for day in ("2028-01-02", "2028-01-03")
        ]
    finally:
        engine.dispose()
