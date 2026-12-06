import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from app.calendar_admin import InitialCalendar, initialize
from app.config import Settings
from app.db import create_db_engine
from app.main import create_app
from app.migration import upgrade_database

OWNER = 700001
BOT_TOKEN = "123456:synthetic-offline-mini-app-token"
OWNER_API = "/schedule/api/owner"
PRIVATE_TITLE = "Synthetic private calendar entry"


def init_data(owner: int) -> str:
    fields = {"query_id": "synthetic-mini-launch", "auth_date": str(int(datetime.now(UTC).timestamp())),
              "user": json.dumps({"id": owner, "first_name": "Synthetic"}, separators=(",", ":"))}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items())).encode()
    key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    return urlencode({**fields, "hash": hmac.new(key, check, hashlib.sha256).hexdigest()})


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULE_MINI_ENABLED", "1")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN_FILE", raising=False)
    settings = Settings(tmp_path / "sandbox.sqlite3", tmp_path / "dist")
    static_mini = settings.frontend / "mini"
    static_mini.mkdir(parents=True)
    (static_mini / "index.html").write_text("<!doctype html><title>Synthetic Mini App shell</title>")
    (settings.frontend / "index.html").write_text("<!doctype html><title>Public Schedule</title>")
    upgrade_database(settings.database)
    engine = create_db_engine(settings.database)
    try:
        with engine.connect() as connection:
            initialize(connection, InitialCalendar.model_validate({
                "categories": [{"key": "sample", "name": "Synthetic", "color": "#ABCDEF"}],
                "events": [{"category": "sample", "title": PRIVATE_TITLE, "timing": {
                    "start": "2031-02-04T13:13:00+03:00", "end": "2031-02-04T14:13:00+03:00",
                }}],
            }))
    finally:
        engine.dispose()
    with TestClient(create_app(settings)) as client:
        yield client


def test_retired_notice_ignores_old_build_and_preserves_canonical_path(sandbox):
    redirect = sandbox.get("/schedule/mini", follow_redirects=False)
    assert redirect.status_code == 308
    assert redirect.headers["location"] == "/schedule/mini/"
    notice = sandbox.get("/schedule/mini/")
    assert notice.status_code == 200
    assert notice.text == "Telegram Mini App is no longer available."
    assert notice.headers["content-type"] == "text/plain; charset=utf-8"
    assert notice.headers["cache-control"] == "no-store"
    assert notice.headers["referrer-policy"] == "no-referrer"
    assert notice.headers["content-security-policy"] == (
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    assert sandbox.get("/schedule/mini/index.html").status_code == 404
    assert sandbox.get("/schedule/mini/assets/app.js").status_code == 404


@pytest.mark.parametrize("owner", [OWNER, OWNER + 1])
def test_signed_telegram_init_data_cannot_exchange_for_a_session(sandbox, owner):
    response = sandbox.post(OWNER_API + "/auth/telegram", json={"init_data": init_data(owner)})
    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}
    assert "set-cookie" not in response.headers
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@pytest.mark.parametrize("path", [
    "", "/", "/calendar", "/requests", "/requests/1/decision", "/pending", "/pending/1/decision",
    "/sync-status", "/sync/reprocess", "/actions/preview", "/actions/apply", "/actions/undo",
    "/import", "/dropbox-link", "/dropbox-link/start", "/dropbox-link/code", "/auth/telegram",
    "/unknown/nested/path",
])
def test_all_owner_routes_reject_even_previously_valid_sessions(sandbox, method, path):
    now = int(datetime.now(UTC).timestamp())
    payload = f"v1.{OWNER}.{now}.{now + 600}.{'a' * 32}"
    key = hmac.digest(BOT_TOKEN.encode(), b"schedule/mini/owner-session/v1", "sha256")
    token = f"{payload}.{hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()}"
    response = sandbox.request(
        method, OWNER_API + path,
        headers={"Authorization": f"Bearer {token}", "Cookie": f"session={token}"},
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    assert PRIVATE_TITLE not in response.text


@pytest.mark.parametrize("path", ["/import", "/auth/telegram", "/actions/apply"])
def test_retired_api_never_reads_request_body(sandbox, path):
    def no_body():
        raise AssertionError("Retired API must not read its body")
        yield b""

    response = sandbox.post(OWNER_API + path, content=no_body())
    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}


@pytest.mark.parametrize("invalid_owner", [False, True])
def test_old_web_configuration_is_not_consumed(tmp_path, monkeypatch, invalid_owner):
    monkeypatch.setenv("SCHEDULE_MINI_ENABLED", "1")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "invalid" if invalid_owner else str(OWNER))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    secret = tmp_path / "must-not-open"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_FILE", str(secret))

    original_open = os.open

    def guarded_open(path, *args, **kwargs):
        if path == str(secret):
            raise AssertionError("Web app must not open the Telegram bot token")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded_open)
    settings = Settings(tmp_path / "absent.sqlite3", tmp_path / "absent-dist")
    with TestClient(create_app(settings)) as client:
        notice = client.get("/schedule/mini/")
        assert notice.status_code == 200
        assert notice.text == "Telegram Mini App is no longer available."
        assert client.get(OWNER_API + "/calendar").status_code == 401
        assert not settings.database.exists()


def test_public_schedule_and_health_remain_available(sandbox):
    schedule = sandbox.get("/schedule/")
    assert schedule.status_code == 200
    assert "Public Schedule" in schedule.text
    public = sandbox.get("/schedule/api/public/calendar")
    assert public.status_code == 503
    assert PRIVATE_TITLE not in public.text
    assert sandbox.get("/healthz").json() == {"status": "ok"}
    assert sandbox.get("/readyz").json() == {"status": "ready"}
