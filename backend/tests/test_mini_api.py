"""Synthetic private endpoint tests; never contact Telegram or another network."""

import hashlib
import hmac
import json
from datetime import date, datetime, time
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import insert

from app.calendar_domain import Span
from app.calendar_store import calendar_settings
from app.config import Settings
from app.meeting_requests import MeetingRequests
from app.migration import upgrade_database
from app.mini_api import mini_router
from app.mini_auth import MiniAuth
from app.owner_service import OwnerService
from app.planner_reconcile import pending
from app.work_calendar import load_work_calendar

API = "/schedule/api/owner"
NOW = datetime.fromisoformat("2027-01-03T10:00:00+03:00")
TOKEN = "123456:" + "A" * 35
ADD = {"name": "add", "title": "Synthetic private appointment", "times": {
    "start": "2027-01-04T11:00:00+03:00", "end": "2027-01-04T12:00:00+03:00",
}}


@pytest.fixture
def private_api(tmp_path):
    settings = Settings(tmp_path / "synthetic.sqlite3", tmp_path / "dist")
    upgrade_database(settings.database)
    owner = OwnerService(settings.database, load_work_calendar(), clock=lambda: NOW)
    meetings = MeetingRequests(owner.engine, owner.work_calendar, clock=lambda: NOW)
    auth = MiniAuth(123456, TOKEN, clock=lambda: NOW)
    app = FastAPI()

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, error: RequestValidationError):
        return JSONResponse({"detail": "Проверьте параметры запроса."}, status_code=422)

    app.include_router(auth.router())
    app.include_router(mini_router(settings, owner, meetings, auth))
    with TestClient(app) as client:
        fields = {"user": json.dumps({"id": 123456}), "auth_date": str(int(NOW.timestamp())), "query_id": "synthetic"}
        secret = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
        signed = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        fields["hash"] = hmac.new(secret, signed.encode(), hashlib.sha256).hexdigest()
        session = client.post(API + "/auth/telegram", json={"init_data": urlencode(fields)})
        assert session.status_code == 200
        headers = {"Authorization": "Bearer " + session.json()["token"]}
        yield client, headers, owner, meetings
    owner.close()


def preview(client, headers, action):
    response = client.post(API + "/actions/preview", json={"action": action}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def apply(client, headers, action):
    draft = preview(client, headers, action)
    response = client.post(API + "/actions/apply", json={"action": action, "revision": draft["revision"]}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_calendar_crud_stale_apply_and_undo(private_api):
    client, headers, owner, _ = private_api
    draft = preview(client, headers, ADD)
    assert owner.snapshot(Span(
        datetime.fromisoformat("2027-01-04T00:00:00+03:00"), datetime.fromisoformat("2027-01-05T00:00:00+03:00"))) == []
    created = apply(client, headers, ADD)
    assert client.post(API + "/actions/apply", json={"action": ADD, "revision": draft["revision"]}, headers=headers).status_code == 409
    calendar = client.get(API + "/calendar", params={"view": "week", "date": "2027-01-04"}, headers=headers).json()
    assert calendar["date"] == "2027-01-04"
    assert calendar["view"] == "month"
    assert calendar["start"] == "2027-01-01T00:00:00+03:00"
    assert calendar["end"] == "2027-02-01T00:00:00+03:00"
    entry, = calendar["entries"]
    assert entry["title"] == ADD["title"] and entry["blocking"] is True
    moved = {"name": "move", "ref": entry["ref"], "times": {
        "start": "2027-01-04T14:00:00+03:00", "end": "2027-01-04T15:00:00+03:00"}}
    apply(client, headers, moved)
    cancelled = apply(client, headers, {"name": "cancel", "ref": entry["ref"]})
    assert client.get(API + "/calendar?date=2027-01-04", headers=headers).json()["entries"] == []
    assert client.post(API + "/actions/undo", json={"change_id": cancelled["change_id"]}, headers=headers).status_code == 200
    restored, = client.get(API + "/calendar?date=2027-01-04", headers=headers).json()["entries"]
    assert datetime.fromisoformat(restored["timing"]["start"]).hour == 11  # UTC, corresponding to 14:00 Moscow
    assert client.post(API + "/actions/undo", json={"change_id": created["change_id"]}, headers=headers).status_code == 409


@pytest.mark.parametrize("selected,start,end", [
    ("2028-02-29", "2028-02-01", "2028-03-01"),
    ("2027-12-31", "2027-12-01", "2028-01-01"),
])
def test_calendar_month_interval_ignores_legacy_view(private_api, selected, start, end):
    client, headers, _, _ = private_api
    for day in (start, selected, end):
        apply(client, headers, {"name": "add", "title": day, "times": {
            "start": f"{day}T09:00:00+03:00", "end": f"{day}T10:00:00+03:00",
        }})
    for view in (None, "month", "week"):
        params = {"date": selected, **({"view": view} if view else {})}
        response = client.get(API + "/calendar", params=params, headers=headers)
        assert response.status_code == 200
        calendar = response.json()
        assert calendar["date"] == selected and calendar["view"] == "month"
        assert calendar["start"] == f"{start}T00:00:00+03:00"
        assert calendar["end"] == f"{end}T00:00:00+03:00"
        assert {entry["title"] for entry in calendar["entries"]} == {start, selected}


def test_private_domain_views_and_confirmation(private_api):
    client, headers, _, _ = private_api
    apply(client, headers, {"name": "category", "draft": {"key": "synthetic", "name": "Synthetic category"}})
    rule = {"key": "synthetic", "category": "synthetic", "weekdays": [0], "start": "09:00", "end": "10:00", "skip_vacation": True}
    assert preview(client, headers, {"name": "routine", "rule": rule})["requires_confirmation"] is True
    apply(client, headers, {"name": "routine", "rule": rule})
    apply(client, headers, {"name": "vacation", "start": "2027-01-04", "end": "2027-01-04"})
    trip = {"name": "trip", "away": {"start": "2027-01-07T10:00:00+03:00", "end": "2027-01-08T10:00:00+03:00"}}
    apply(client, headers, trip)
    calendar = client.get(API + "/calendar?date=2027-01-04", headers=headers).json()
    assert calendar["vacations"] == ["2027-01-04"]
    assert calendar["routines"][0]["key"] == "synthetic"
    linked, = calendar["trips"]
    assert linked["ref"].startswith("t") and any(item["ref"] == linked["ref"] for item in calendar["entries"])
    apply(client, headers, {"name": "vacation", "start": "2027-01-04", "end": "2027-01-04", "remove": True})
    occurrence = next(item for item in client.get(API + "/calendar?date=2027-01-04", headers=headers).json()["entries"] if item["ref"].startswith("r:"))
    apply(client, headers, {"name": "cancel", "ref": occurrence["ref"]})
    exception, = client.get(API + "/calendar?date=2027-01-04", headers=headers).json()["exceptions"]
    assert exception["original_day"] == "2027-01-04" and exception["replacement"] is None
    apply(client, headers, {"name": "cancel_routine", "key": "synthetic", "from_day": "2027-01-11"})


def test_pending_safe_projection_and_decision(private_api):
    client, headers, owner, _ = private_api
    with owner.engine.begin() as connection:
        row_id = connection.execute(insert(pending).values(source="synthetic", key="internal-key", kind="review", state="pending", proposal=json.dumps({
            "reason": "missing_time", "title": "Synthetic review", "date": "2027-01-04", "evidence": "private-hash", "defaults": "internal-hash", "category_id": 42,
        }))).inserted_primary_key[0]
    result = client.get(API + "/pending", headers=headers)
    item, = result.json()["items"]
    assert item == {"id": row_id, "kind": "review", "proposal": {"reason": "missing_time", "title": "Synthetic review", "date": "2027-01-04", "allowed_actions": ["dismiss"]}}
    assert client.post(f"{API}/pending/{row_id}/decision", json={"decision": "dismiss"}, headers=headers).status_code == 200
    assert client.get(API + "/pending", headers=headers).json() == {"items": []}
    assert client.post(f"{API}/pending/{row_id}/decision", json={"decision": "dismiss"}, headers=headers).status_code == 409


def test_request_actual_counter_span_stale_and_accept(private_api):
    client, headers, owner, meetings = private_api
    with owner.engine.begin() as connection:
        connection.execute(insert(calendar_settings).values(id=1, published=True, monochrome=False))
    meetings.submit(uuid4(), name="Synthetic visitor", telegram_username="@SyntheticVisitor",
                    comment="Synthetic comment", date=date(2027, 1, 4), start_time=time(11), end_time=time(12))
    item, = client.get(API + "/requests", headers=headers).json()["items"]
    url = f"{API}/requests/{item['id']}/decision"
    counter = {"action": "counter", "version": item["version"], "start": "2027-01-05T13:00:00+03:00", "end": "2027-01-05T14:00:00+03:00"}
    response = client.post(url, json=counter, headers=headers)
    assert response.status_code == 200
    changed = response.json()
    assert changed["status"] == "counterproposed" and changed["start"] == counter["start"]
    assert client.post(url, json={"action": "decline", "version": item["version"]}, headers=headers).status_code == 409
    accepted = client.post(url, json={"action": "accept", "version": changed["version"]}, headers=headers)
    assert accepted.status_code == 200 and accepted.json()["status"] == "accepted"
    entry, = client.get(API + "/calendar?date=2027-01-05", headers=headers).json()["entries"]
    assert datetime.fromisoformat(entry["timing"]["start"]).astimezone(datetime.fromisoformat(counter["start"]).tzinfo).isoformat() == counter["start"]


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/calendar", None), ("GET", "/pending", None), ("GET", "/requests", None),
    ("GET", "/sync-status", None), ("POST", "/sync-reprocess", None),
    ("POST", "/actions/preview", {"action": ADD}), ("POST", "/actions/apply", {"action": ADD, "revision": 0}),
    ("POST", "/actions/undo", {}), ("POST", "/pending/1/decision", {"decision": "dismiss"}),
    ("POST", "/requests/1/decision", {"action": "decline", "version": 1}),
])
def test_every_domain_route_requires_real_bearer_auth(private_api, method, path, body):
    client, _, _, _ = private_api
    assert client.request(method, API + path, json=body).status_code == 401
    assert client.request(method, API + path, json=body, headers={"Authorization": "Bearer forged"}).status_code == 401


@pytest.mark.parametrize("action", [
    {**ADD, "surprise": "no"}, {**ADD, "times": {"start": "2027-01-04T11:00:00"}},
    {"name": "trip", "away": {"start": "2027-01-04T12:00:00+03:00", "end": "2027-01-04T11:00:00+03:00"}},
    {"name": "category", "draft": {"key": "synthetic", "name": "Synthetic", "duration": 1441}},
    {"name": "routine", "rule": {"key": "synthetic", "category": "synthetic", "weekdays": [7], "start": "09:00", "end": "10:00"}},
])
def test_invalid_actions_use_generic_validation(private_api, action):
    client, headers, _, _ = private_api
    response = client.post(API + "/actions/preview", json={"action": action}, headers=headers)
    assert response.status_code == 422 and response.json() == {"detail": "Проверьте параметры запроса."}


@pytest.mark.parametrize("day", ["0001-01-01", "9999-12-31", "2027-02-30", "not-a-date"])
def test_invalid_calendar_dates_are_safe(private_api, day):
    client, headers, _, _ = private_api
    response = client.get(API + "/calendar", params={"date": day}, headers=headers)
    assert response.status_code == 422
    assert response.json() == {"detail": "Проверьте параметры запроса."}


@pytest.mark.parametrize("instant", [
    "0001-01-01T00:00:00+00:00", "9999-12-31T23:59:59+00:00",
    "2027-01-04T11:00:00+25:00", "not-an-instant",
])
def test_invalid_instants_are_safe(private_api, instant):
    client, headers, _, _ = private_api
    response = client.post(API + "/actions/preview", headers=headers, json={
        "action": {**ADD, "times": {"start": instant}},
    })
    assert response.status_code == 422
    assert response.json() == {"detail": "Проверьте параметры запроса."}


def test_legacy_margins_are_ignored_and_not_exposed(private_api):
    client, headers, _, _ = private_api
    apply(client, headers, {"name": "category", "draft": {
        "key": "synthetic", "name": "Synthetic category", "before": 90, "after": 120,
    }})
    apply(client, headers, {**ADD, "category": "synthetic", "times": {
        **ADD["times"], "busy_start": "obsolete", "busy_end": "obsolete",
    }})
    calendar = client.get(API + "/calendar?date=2027-01-04", headers=headers).json()
    entry, = calendar["entries"]
    assert set(entry["timing"]) == {"start", "end"}
    for boundary in ("start", "end"):
        assert datetime.fromisoformat(entry["timing"][boundary]) == datetime.fromisoformat(ADD["times"][boundary])
    category = next(item for item in calendar["categories"] if item["key"] == "synthetic")
    assert "before" not in category and "after" not in category
