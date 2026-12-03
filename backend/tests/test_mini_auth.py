import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient

from app import mini_auth
from app.mini_auth import MiniAuth

OWNER = 123456
BOT_TOKEN = "654321:" + "SyntheticOfflineSecret_" * 2
NOW = datetime(2028, 1, 3, 10, tzinfo=UTC)
AUTH = "/schedule/api/owner/auth/telegram"
PRIVATE = "/schedule/api/owner/private"


def sign(*, date=None, user=None, extra=None):
    # Deliberately independent of the application's signing/session helpers.
    fields = {
        "auth_date": str(int(NOW.timestamp()) if date is None else date),
        "user": json.dumps({"id": OWNER, "first_name": "Synthetic"} if user is None else user),
        "query_id": "synthetic-offline-query",
        **(extra or {}),
    }
    key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    canonical = "\n".join(key + "=" + value for key, value in sorted(fields.items()))
    fields["hash"] = hmac.new(key, canonical.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


@pytest.fixture
def sandbox():
    current = [NOW]
    auth = MiniAuth(OWNER, BOT_TOKEN, clock=lambda: current[0])
    app = FastAPI()
    app.include_router(auth.router())

    @app.get(PRIVATE)
    def private(owner=Depends(auth.require)):
        return {"owner": owner, "private": "Synthetic private title"}

    with TestClient(app) as client:
        yield client, auth, current


def denied(response):
    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    exposed = response.text + str(response.headers)
    for value in (BOT_TOKEN, "Synthetic private title", "Synthetic", str(OWNER), "init_data", "Traceback"):
        assert value not in exposed


def exchange(client):
    response = client.post(AUTH, json={"init_data": sign()})
    assert response.status_code == 200
    assert response.json()["expires_in"] == 600
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    token = response.json()["token"]
    assert BOT_TOKEN not in token
    return token


def test_official_independent_signature_and_short_bearer_session(sandbox):
    client, _, current = sandbox
    token = exchange(client)
    headers = {"Authorization": "Bearer " + token}
    assert client.get(PRIVATE, headers=headers).json() == {
        "owner": OWNER, "private": "Synthetic private title",
    }
    current[0] += timedelta(seconds=599)
    assert client.get(PRIVATE, headers=headers).status_code == 200
    current[0] += timedelta(seconds=1)
    denied(client.get(PRIVATE, headers=headers))


@pytest.mark.parametrize("offset", [-300, 30], ids=["MINI-01-age-boundary", "MINI-01-future-skew-boundary"])
def test_freshness_inclusive_boundaries(sandbox, offset):
    client, _, _ = sandbox
    assert client.post(AUTH, json={"init_data": sign(date=int(NOW.timestamp()) + offset)}).status_code == 200


@pytest.mark.parametrize("value", [
    "", "hash=" + "0" * 64,
    sign()[:-1] + ("0" if sign()[-1] != "0" else "1"),
    sign(date=int(NOW.timestamp()) - 301),
    sign(date=int(NOW.timestamp()) + 31),
    sign(date="nan"), sign(date="9" * 100),
    sign(user={"id": OWNER + 1}), sign(user={"id": str(OWNER)}),
    sign(user={"id": True}), sign(user={}), sign(user=[]),
    sign() + "&auth_date=0", sign() + "&%75ser=%7B%7D", sign() + "&hash=" + "0" * 64,
    sign() + "&unknown=%ZZ", sign() + "&unknown=%FF", sign() + "&missing_equals",
    sign(extra={"unknown": "line\nbreak"}), sign(extra={"unknown": "x" * 4097}),
    sign(extra={f"field_{index}": "x" for index in range(32)}),
    "x" * 8193,
], ids=[
    "MINI-01-empty", "MINI-01-missing-fields", "MINI-01-forged-tag",
    "MINI-01-expired", "MINI-01-future", "MINI-01-date-type", "MINI-01-date-limit",
    "MINI-01-non-owner", "MINI-01-string-id", "MINI-01-bool-id", "MINI-01-missing-id", "MINI-01-user-type",
    "MINI-01-duplicate-date", "MINI-01-encoded-duplicate", "MINI-01-duplicate-hash",
    "MINI-01-percent-encoding", "MINI-01-utf8-encoding", "MINI-01-query-shape",
    "MINI-01-canonical-newline", "MINI-01-field-limit", "MINI-01-field-count", "MINI-01-data-limit",
])
def test_invalid_init_data_is_private(sandbox, value):
    client, _, _ = sandbox
    denied(client.post(AUTH, json={"init_data": value}))


@pytest.mark.parametrize("body", [
    {}, [], {"init_data": 123}, {"init_data": None}, {"init_data": sign(), "extra": "secret"},
], ids=["MINI-01-missing-body-field", "MINI-01-body-array", "MINI-01-body-number", "MINI-01-body-null", "MINI-01-body-extra"])
def test_invalid_body_is_private(sandbox, body):
    denied(sandbox[0].post(AUTH, json=body))


@pytest.mark.parametrize("body,content_type", [
    (b'{"init_data":"secret","init_data":"secret"}', "application/json"),
    (b'{"init_data":NaN}', "application/json"),
    (b'{"init_data":"\xff"}', "application/json"),
    (b"{broken synthetic private content", "application/json"),
    (b"[" * 2000, "application/json"),
    (b"x" * 16385, "application/json"),
    (b"{}", "text/plain"),
], ids=["MINI-01-body-duplicate", "MINI-01-body-nan", "MINI-01-body-utf8", "MINI-01-body-json", "MINI-01-body-depth", "MINI-01-body-limit", "MINI-01-content-type"])
def test_malformed_body_is_private(sandbox, body, content_type):
    denied(sandbox[0].post(AUTH, content=body, headers={"Content-Type": content_type}))


def test_body_limit_without_content_length(sandbox):
    denied(sandbox[0].post(
        AUTH, content=iter([b"x" * 8192, b"y" * 8193]),
        headers={"Content-Type": "application/json"},
    ))


@pytest.mark.parametrize("header", [None, "Basic secret", "Bearer forged", "Bearer " + "x" * 513],
                         ids=["MINI-01-no-session", "MINI-01-wrong-scheme", "MINI-01-forged-session", "MINI-01-header-limit"])
def test_invalid_session_is_private(sandbox, header):
    client, _, _ = sandbox
    denied(client.get(PRIVATE, headers={} if header is None else {"Authorization": header}))


def test_cookie_query_duplicate_headers_and_tampered_session_are_rejected(sandbox):
    client, _, _ = sandbox
    token = exchange(client)
    denied(client.get(PRIVATE + "?token=" + token, headers={"Cookie": "session=" + token}))
    denied(client.get(PRIVATE, headers=[("Authorization", "Bearer " + token)] * 2))
    parts = token.split(".")
    for index in (0, 1, 2, 3, 4, 5):
        changed = parts.copy()
        changed[index] = ("0" if changed[index][0] != "0" else "1") + changed[index][1:]
        denied(client.get(PRIVATE, headers={"Authorization": "Bearer " + ".".join(changed)}))


def test_session_key_is_separate_and_configuration_bound(sandbox):
    client, auth, _ = sandbox
    token = exchange(client)
    payload = token.rsplit(".", 1)[0]
    telegram_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    wrong_tag = hmac.new(telegram_key, payload.encode(), hashlib.sha256).hexdigest()
    denied(client.get(PRIVATE, headers={"Authorization": "Bearer " + payload + "." + wrong_tag}))
    request = Request({"type": "http", "headers": [(b"authorization", ("Bearer " + token).encode())]})
    assert auth.require(request) == OWNER
    # Cached success is valid only for this exact auth instance.
    for other in (MiniAuth(None, None), MiniAuth(OWNER + 1, BOT_TOKEN), MiniAuth(OWNER, BOT_TOKEN + "x")):
        with pytest.raises(HTTPException) as error:
            other.require(request)
        assert error.value.status_code == 401


def test_request_local_success_is_memoized(sandbox, monkeypatch):
    client, auth, _ = sandbox
    token = exchange(client)
    request = Request({"type": "http", "headers": [(b"authorization", ("Bearer " + token).encode())]})
    assert auth.require(request) == OWNER

    def no_second_signature(*args, **kwargs):
        raise AssertionError("Signature recomputed for the same request")

    monkeypatch.setattr(mini_auth.hmac, "new", no_second_signature)
    assert auth.require(request) == OWNER


def test_slow_stream_has_bounded_exchange_time(monkeypatch):
    auth = MiniAuth(OWNER, BOT_TOKEN, clock=lambda: NOW)
    endpoint = auth.router().routes[0].endpoint
    original_timeout = asyncio.timeout
    monkeypatch.setattr(mini_auth.asyncio, "timeout", lambda _: original_timeout(0.001))

    async def receive():
        await asyncio.sleep(1)
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def invoke():
        request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
        with pytest.raises(HTTPException) as error:
            await endpoint(request, Response())
        assert error.value.status_code == 401
        assert error.value.detail == "Authentication required"

    asyncio.run(invoke())


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("SCHEDULE_MINI_ENABLED", "OWNER_TELEGRAM_ID", "TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_disabled_by_default_even_with_secrets(clean_env):
    clean_env.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    clean_env.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    for enabled in (None, "0", "true", "yes"):
        if enabled is not None:
            clean_env.setenv("SCHEDULE_MINI_ENABLED", enabled)
        auth = MiniAuth.from_env()
        app = FastAPI()
        app.include_router(auth.router())
        with TestClient(app) as client:
            denied(client.post(AUTH, json={"init_data": sign()}))
        with pytest.raises(HTTPException) as error:
            auth.require(Request({"type": "http", "headers": []}))
        assert error.value.status_code == 401


def test_enabled_env_and_protected_file_precedence(clean_env, tmp_path):
    clean_env.setenv("SCHEDULE_MINI_ENABLED", "1")
    clean_env.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    clean_env.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    env_auth = MiniAuth.from_env()
    assert BOT_TOKEN not in repr(env_auth) and str(OWNER) not in repr(env_auth)
    token_file = tmp_path / "bot.secret"
    token_file.write_text(BOT_TOKEN + "\n")
    token_file.chmod(0o600)
    clean_env.setenv("TELEGRAM_BOT_TOKEN_FILE", str(token_file))
    clean_env.setenv("TELEGRAM_BOT_TOKEN", "invalid-unused-env-secret")
    file_auth = MiniAuth.from_env()
    file_auth._clock = lambda: NOW
    app = FastAPI()
    app.include_router(file_auth.router())
    with TestClient(app) as client:
        exchange(client)
    token_file.chmod(0o644)
    with pytest.raises(ValueError, match="^Invalid Mini App configuration$"):
        MiniAuth.from_env()
    token_file.unlink()
    with pytest.raises(ValueError, match="^Invalid Mini App configuration$"):
        MiniAuth.from_env()


@pytest.mark.parametrize("owner,token", [
    (None, BOT_TOKEN), (0, BOT_TOKEN), (-1, BOT_TOKEN), (2**52, BOT_TOKEN),
    ("123456", BOT_TOKEN), (True, BOT_TOKEN), (OWNER, None), (OWNER, "private-invalid-secret"),
], ids=["MINI-01-owner-missing", "MINI-01-owner-zero", "MINI-01-owner-negative", "MINI-01-owner-large", "MINI-01-owner-string", "MINI-01-owner-bool", "MINI-01-token-missing", "MINI-01-token-invalid"])
def test_invalid_constructor_configuration_is_generic(owner, token):
    with pytest.raises(ValueError, match="^Invalid Mini App configuration$"):
        MiniAuth(owner, token)


@pytest.mark.parametrize("owner", [None, "0", "-1", "4503599627370496", "secret-owner", "1" * 100],
                         ids=["MINI-01-env-missing", "MINI-01-env-zero", "MINI-01-env-negative", "MINI-01-env-large", "MINI-01-env-invalid", "MINI-01-env-length"])
def test_invalid_enabled_environment_fails_closed(clean_env, owner):
    clean_env.setenv("SCHEDULE_MINI_ENABLED", "1")
    clean_env.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    if owner is not None:
        clean_env.setenv("OWNER_TELEGRAM_ID", owner)
    with pytest.raises(ValueError, match="^Invalid Mini App configuration$"):
        MiniAuth.from_env()


def test_secret_file_symlink_directory_and_oversize_fail_closed(clean_env, tmp_path):
    clean_env.setenv("SCHEDULE_MINI_ENABLED", "1")
    clean_env.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    secret = tmp_path / "secret"
    secret.write_text("x" * 257)
    secret.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(secret)
    for path in (secret, link, tmp_path):
        clean_env.setenv("TELEGRAM_BOT_TOKEN_FILE", str(path))
        with pytest.raises(ValueError, match="^Invalid Mini App configuration$"):
            MiniAuth.from_env()
