import hashlib
import hmac
import json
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


def test_static_shell_is_generic_and_private_routes_reject_before_reading_body(sandbox):
    shell = sandbox.get("/schedule/mini", follow_redirects=False)
    assert shell.status_code == 308 and shell.headers["location"] == "/schedule/mini/"
    shell = sandbox.get("/schedule/mini/")
    assert shell.status_code == 200 and PRIVATE_TITLE not in shell.text
    assert BOT_TOKEN not in shell.text
    assert shell.headers["cache-control"] == "no-store"
    assert shell.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors https://web.telegram.org" in shell.headers["content-security-policy"]

    def no_body():
        raise AssertionError("Unauthenticated upload must not read its body")
        yield b""

    upload = sandbox.post(OWNER_API + "/import", headers={"Content-Type": "application/pdf"}, content=no_body())
    assert upload.status_code == 401 and upload.headers["cache-control"] == "no-store"
    for path in ("/calendar", "/requests", "/pending", "/sync-status"):
        denied = sandbox.get(OWNER_API + path)
        assert denied.status_code == 401 and PRIVATE_TITLE not in denied.text
        assert denied.headers["cache-control"] == "no-store"
    denied = sandbox.post(OWNER_API + "/actions/apply", content=b"not-json", headers={"Content-Type": "application/json"})
    assert denied.status_code == 401


def test_bearer_only_reveals_calendar_to_owner_without_changing_publication(sandbox):
    extra = {"view": "week", "date": "2031-02-04"}
    foreign = sandbox.post(OWNER_API + "/auth/telegram", json={"init_data": init_data(OWNER + 1)})
    assert foreign.status_code in (401, 403) and "token" not in foreign.json()
    login = sandbox.post(OWNER_API + "/auth/telegram", json={"init_data": init_data(OWNER)})
    assert login.status_code == 200 and "set-cookie" not in login.headers
    assert login.headers["cache-control"] == "no-store"
    token = login.json()["token"]
    assert sandbox.get(OWNER_API + "/calendar", params=extra, headers={"Cookie": f"session={token}"}).status_code == 401
    assert sandbox.get(OWNER_API + "/calendar", params=extra, headers={"Authorization": f"Bearer {token}x"}).status_code == 401
    authorized = sandbox.get(OWNER_API + "/calendar", params=extra, headers={"Authorization": f"Bearer {token}"})
    assert authorized.status_code == 200 and authorized.headers["cache-control"] == "no-store"
    entry, = authorized.json()["entries"]
    assert entry["title"] == PRIVATE_TITLE and entry["timing"]["event"]["start"].startswith("2031-02-04")
    public = sandbox.get("/schedule/api/public/calendar")
    assert public.status_code == 503 and PRIVATE_TITLE not in public.text
