"""Synthetic local import coverage; no Telegram, remote transport or private fixtures."""
import json

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import insert, select
from test_planner_reconcile import cell

from app import drive_sync, mini_import
from app.calendar_admin import InitialCalendar, initialize
from app.calendar_store import events, exceptions, vacations
from app.config import Settings
from app.db import create_db_engine
from app.drive_store import snapshots, state
from app.drive_sync import SyncFailure, SyncWorker, owner_lock
from app.migration import upgrade_database
from app.owner_types import OwnerError
from app.planner_cache import cells
from app.planner_reconcile import objects, pending, reconcile, resolve_pending

API = "/schedule/api/owner/import"
PDF = b"%PDF-1.7\nsynthetic-version-a\n%%EOF\n"
HEADERS = {"Authorization": "Bearer synthetic-session", "Content-Type": "application/pdf"}


class Auth:
    async def require(self, request: Request):
        if request.headers.get("authorization") != HEADERS["Authorization"]:
            raise HTTPException(401, "Unauthorized")


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    database = tmp_path / "synthetic.sqlite3"
    upgrade_database(database)
    engine = create_db_engine(database)
    with engine.connect() as connection:
        initialize(connection, InitialCalendar.model_validate({
            "categories": [{"key": "sample", "name": "Synthetic", "color": "#ABCDEF",
                            "duration": 60, "before": 10, "after": 15}],
        }))
    facts = {"page_count": 1, "months": [], "cells": [cell("2026-12-03")]}
    parsed = []
    uploaded = []

    def parse(path, **kwargs):
        parsed.append(path)
        assert path.stat().st_mode & 0o077 == 0
        assert path.parent.stat().st_mode & 0o077 == 0
        return json.loads(json.dumps(facts))

    def worker(config):
        uploaded.append(config.destination)
        assert config.destination.stat().st_mode & 0o077 == 0
        assert config.destination.parent.stat().st_mode & 0o077 == 0
        return SyncWorker(config, parser=parse)

    monkeypatch.setattr(mini_import, "SyncWorker", worker)
    monkeypatch.setattr(drive_sync, "runtime_signature", lambda: None)
    app = FastAPI()
    app.include_router(mini_import.import_router(Settings(database, tmp_path / "dist"), Auth()))
    with TestClient(app) as client:
        yield client, database, engine, facts, parsed, uploaded
    engine.dispose()


def send(client, body=PDF, **headers):
    return client.post(API, content=body, headers={**HEADERS, **headers})


def rows(engine, table):
    with engine.connect() as connection:
        return connection.execute(select(table)).all()


def test_denied_upload_never_creates_temp_or_parses(sandbox, monkeypatch):
    client, _, _, _, parsed, uploaded = sandbox

    def forbidden(*args, **kwargs):
        pytest.fail("Unauthenticated upload touched temporary storage")

    monkeypatch.setattr(mini_import.tempfile, "TemporaryDirectory", forbidden)
    response = client.post(API, content=PDF, headers={"Content-Type": "application/pdf"})
    assert response.status_code == 401
    assert parsed == uploaded == []


@pytest.mark.parametrize("streamed", [False, True])
def test_size_limit_sanitizes_and_cleans_up(sandbox, monkeypatch, caplog, streamed):
    client, database, _, _, parsed, uploaded = sandbox
    directory = database.parent / "uploads"
    directory.mkdir()
    monkeypatch.setattr(mini_import.tempfile, "tempdir", str(directory))
    monkeypatch.setattr(mini_import, "pdf_max_bytes", lambda: 24)
    marker = "synthetic-secret-filename.pdf"
    body = iter([PDF[:12], PDF[12:]]) if streamed else PDF
    response = send(client, body, **{"Content-Disposition": f'attachment; filename="{marker}"'})
    assert response.status_code == 413
    assert marker not in response.text + caplog.text
    assert parsed == uploaded == []
    assert list(directory.iterdir()) == []


@pytest.mark.parametrize("body", [b"not a PDF", b"%PDF-9.9\nsynthetic\n%%EOF\n", b"%PDF-1.7\ntruncated PDF"])
def test_invalid_envelope_never_parses(sandbox, body):
    client, _, _, _, parsed, _ = sandbox
    assert send(client, body).status_code == 422
    assert parsed == []


def test_real_isolated_parser_rejects_structurally_invalid_pdf(sandbox, monkeypatch):
    client, _, _, _, parsed, _ = sandbox
    monkeypatch.setattr(mini_import, "SyncWorker", SyncWorker)
    assert send(client).status_code == 422
    assert parsed == []


def test_local_upload_applies_deduplicates_and_removes_all_temps(sandbox):
    client, _, engine, _, parsed, uploaded = sandbox
    assert send(client).json()["mode"] == "applied"
    assert send(client).json()["mode"] == "applied"
    assert len(rows(engine, events)) == 1
    assert len(rows(engine, objects)) == 1
    assert len(parsed) == 1
    assert all(not path.exists() and not path.parent.exists() for path in parsed + uploaded)
    assert rows(engine, state) == []


def test_busy_database_rejects_without_parsing(sandbox):
    client, database, _, _, parsed, uploaded = sandbox
    with owner_lock(database):
        assert send(client).status_code == 409
    assert parsed == uploaded == []


def test_drive_review_preserves_state_and_calendar_and_approval_is_explicit(sandbox):
    client, database, engine, facts, parsed, _ = sandbox
    accepted = {"source": "synthetic-drive-identity", "accepted": {
        "sha256": "a" * 64, "horizon": ["2026-12-01", "2027-02-28"]}}
    destination = database.parent / "accepted.pdf"
    destination.write_bytes(b"synthetic accepted Drive evidence")
    with engine.begin() as connection:
        connection.execute(insert(state).values(id=1, data=json.dumps(accepted)))
        connection.execute(insert(snapshots).values(sha256="a" * 64, horizon_start="2026-12-01",
            horizon_end="2027-02-28", result='{"synthetic":"accepted"}', analyzed_at="2099-01-01"))
        reconcile(connection, {"cells": [cell("2026-12-02")]}, "planner", "drive-v1")
    originals = {table.name: rows(engine, table) for table in (events, exceptions, vacations, objects, state)}
    drive_cache = [row for row in rows(engine, cells) if row.source == "planner"]
    accepted_snapshot = rows(engine, snapshots)[0]
    response = send(client)
    assert response.status_code == 200 and response.json()["mode"] == "review"
    assert send(client).json()["mode"] == "review"
    assert len(parsed) == 1
    for table in (events, exceptions, vacations, objects, state):
        assert rows(engine, table) == originals[table.name]
    assert [row for row in rows(engine, cells) if row.source == "planner"] == drive_cache
    assert accepted_snapshot in rows(engine, snapshots)
    assert destination.read_bytes() == b"synthetic accepted Drive evidence"
    suggestion = rows(engine, pending)[0]
    assert suggestion.kind == "import_add" and suggestion.source == "manual-review"
    assert json.loads(suggestion.proposal)["start"].startswith("2026-12-03T12:00")
    resolve_pending(database, suggestion.id, "approve")
    assert len(rows(engine, events)) == 2
    assert rows(engine, events)[0] == originals[events.name][0]
    assert send(client).json()["mode"] == "review"
    assert len(rows(engine, pending)) == 1


def test_valid_replacement_revokes_only_stale_manual_review(sandbox):
    client, database, engine, facts, _, _ = sandbox
    with engine.begin() as connection:
        connection.execute(insert(state).values(id=1, data=json.dumps({"source": "drive"})))
        connection.execute(insert(pending).values(source="planner", key="synthetic", kind="review",
            proposal='{"date":"2026-12-01"}', state="pending"))
    assert send(client).json()["mode"] == "review"
    old = next(row for row in rows(engine, pending) if row.source == "manual-review")
    assert send(client, b"invalid").status_code == 422
    assert next(row for row in rows(engine, pending) if row.id == old.id).state == "pending"
    facts["cells"] = [cell("2026-12-04")]
    assert send(client, PDF.replace(b"version-a", b"version-b")).json()["mode"] == "review"
    assert next(row for row in rows(engine, pending) if row.id == old.id).state == "superseded"
    with pytest.raises(OwnerError):
        resolve_pending(database, old.id, "approve")
    assert next(row for row in rows(engine, pending) if row.source == "planner").state == "pending"
    assert rows(engine, events) == []


def test_worker_failure_is_sanitized_and_removes_upload(sandbox, monkeypatch, caplog):
    client, _, _, _, _, uploaded = sandbox
    original = mini_import.SyncWorker

    def failing(config):
        worker = original(config)
        worker.parser = lambda *args, **kwargs: (_ for _ in ()).throw(SyncFailure("storage"))
        return worker

    monkeypatch.setattr(mini_import, "SyncWorker", failing)
    response = send(client, **{"Content-Disposition": 'attachment; filename="synthetic-secret.pdf"'})
    assert response.status_code == 503
    assert "synthetic-secret" not in response.text + caplog.text
    assert all(not path.exists() and str(path) not in response.text + caplog.text for path in uploaded)


@pytest.mark.parametrize("code", ["parser_timeout", "parser_resources"])
def test_exhausted_parser_is_unavailable_not_an_invalid_upload(sandbox, monkeypatch, code):
    client, _, _, _, _, uploaded = sandbox
    original = mini_import.SyncWorker

    def failing(config):
        worker = original(config)

        def fail(*args, **kwargs):
            raise SyncFailure(code)

        worker.parser = fail
        return worker

    monkeypatch.setattr(mini_import, "SyncWorker", failing)
    assert send(client).status_code == 503
    assert all(not path.exists() and not path.parent.exists() for path in uploaded)


def test_expired_upload_wall_removes_partial_evidence(sandbox, monkeypatch):
    import asyncio

    client, database, _, _, parsed, _ = sandbox
    directory = database.parent / "uploads"
    directory.mkdir()
    monkeypatch.setattr(mini_import.tempfile, "tempdir", str(directory))

    async def stalled(self):
        yield PDF[:12]
        await asyncio.sleep(10)

    monkeypatch.setattr(Request, "stream", stalled)
    monkeypatch.setattr(mini_import, "UPLOAD_SECONDS", 0.01)
    assert send(client).status_code == 503
    assert parsed == []
    assert list(directory.iterdir()) == []
