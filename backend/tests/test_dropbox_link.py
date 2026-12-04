"""Synthetic Dropbox enrollment tests; no network or production credentials."""

import base64
import hashlib
import json
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from test_mini_api import private_api as private_api

from app import dropbox_link as link
from app.migration import upgrade_database

API = "/schedule/api/owner/dropbox-link"
APP_KEY = "syntheticappkey"
PDF = "/Synthetic private folder/Planner.pdf"
CODE = "synthetic-one-time-code"


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    upgrade_database(path)
    return path


def stored(database):
    with sqlite3.connect(database) as connection:
        return json.loads(connection.execute("SELECT data FROM drive_sync_state WHERE id=3").fetchone()[0])


def test_offline_oob_s256_and_single_exact_path(database):
    started = link.start_link(database, APP_KEY, PDF)
    url = urlsplit(started["authorization_url"])
    query = parse_qs(url.query)
    assert (url.scheme, url.netloc, url.path) == ("https", "www.dropbox.com", "/oauth2/authorize")
    assert set(query) == {"client_id", "response_type", "token_access_type", "code_challenge",
                          "code_challenge_method", "scope"}
    assert set(query["scope"][0].split()) == {"files.content.read", "files.metadata.read"}
    assert query["token_access_type"] == ["offline"]
    assert query["code_challenge_method"] == ["S256"]
    verifier = stored(database)["verifier"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert query["code_challenge"] == [challenge]
    assert PDF not in json.dumps(started)
    assert verifier not in json.dumps(started)
    with pytest.raises(link.LinkError, match="already pending"):
        link.start_link(database, APP_KEY, "/Other.pdf")
    assert link.read_link_job(database) is None
    queued = link.submit_code(database, started["id"], CODE)
    assert queued["status"] == "queued"
    assert CODE not in json.dumps(queued)
    assert "authorization_url" not in queued
    assert link.read_link_job(database) == {
        "id": started["id"], "app_key": APP_KEY, "path": PDF, "verifier": verifier, "code": CODE,
    }
    with pytest.raises(link.LinkError):
        link.submit_code(database, started["id"], CODE)


@pytest.mark.parametrize("path", ["/", "relative.pdf", "/a/../b.pdf", "/a//b.pdf", "/a/./b.pdf", "/folder/", "/a\\b.pdf", "/a\nb.pdf", "/a.txt"])
def test_rejects_nonliteral_pdf_paths(database, path):
    with pytest.raises(link.LinkError):
        link.start_link(database, APP_KEY, path)


@pytest.mark.parametrize("outcome", ["connected", "not_found", "failed"])
def test_completion_consumes_secrets_only_for_exact_job(database, outcome):
    started = link.start_link(database, APP_KEY, PDF)
    link.submit_code(database, started["id"], CODE)
    link.finish_link_job(database, "unrelated-job", outcome)
    assert link.read_link_job(database) is not None
    link.finish_link_job(database, started["id"], outcome)
    assert stored(database) == {"id": started["id"], "status": outcome}
    assert link.link_status(database) == {"status": outcome}
    assert link.read_link_job(database) is None
    replacement = link.start_link(database, APP_KEY, PDF)
    link.submit_code(database, replacement["id"], CODE)
    link.finish_link_job(database, started["id"], "failed")
    assert link.read_link_job(database)["id"] == replacement["id"]


@pytest.mark.parametrize("queued", [False, True])
def test_expiry_erases_secrets_and_allows_restart(database, monkeypatch, queued):
    now = [1000.0]
    monkeypatch.setattr(link.time, "time", lambda: now[0])
    started = link.start_link(database, APP_KEY, PDF)
    if queued:
        link.submit_code(database, started["id"], CODE)
    now[0] += link.TTL
    assert link.read_link_job(database) is None
    assert stored(database) == {"id": started["id"], "status": "expired"}
    with pytest.raises(link.LinkError):
        link.submit_code(database, started["id"], CODE)
    replacement = link.start_link(database, APP_KEY, PDF)
    assert replacement["id"] != started["id"]


def test_private_api_never_echoes_code_or_invalid_body(private_api):
    client, headers, _, _ = private_api
    for endpoint in (API + "/start", API + "/code"):
        assert client.post(endpoint, json={"code": CODE}).status_code == 401
    assert client.get(API).status_code == 401
    started = client.post(API + "/start", headers=headers, json={"app_key": APP_KEY, "path": PDF})
    assert started.status_code == 200
    assert started.headers["cache-control"] == "no-store"
    job = started.json()
    response = client.post(API + "/code", headers=headers, json={"id": job["id"], "code": CODE})
    assert response.status_code == 200
    assert CODE not in response.text
    assert response.json()["status"] == "queued"
    for payload in ({"id": job["id"], "code": [CODE]}, {"id": job["id"], "code": CODE, "extra": CODE}):
        denied = client.post(API + "/code", headers=headers, json=payload)
        assert denied.status_code == 422
        assert CODE not in denied.text
    malformed = client.post(API + "/code", headers=headers, content=CODE)
    assert malformed.status_code == 422
    assert CODE not in malformed.text
    large = client.post(API + "/code", headers=headers, content=CODE * 1000)
    assert large.status_code == 413
    assert CODE not in large.text
    status = client.get(API, headers=headers)
    assert CODE not in status.text
    assert PDF not in status.text
    assert status.json()["status"] == "queued"
