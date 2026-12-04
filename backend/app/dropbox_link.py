"""Short-lived owner-only Dropbox PKCE enrollment, using the existing state table."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

from app.dropbox_transport import READ_SCOPE

TTL = 600
_PENDING = {"awaiting_code", "queued"}
_OUTCOMES = {"connected", "not_found", "failed"}


class LinkError(Exception):
    """A fixed, safe message suitable for an owner response."""


@contextmanager
def _transaction(database: Path):
    with sqlite3.connect(database, timeout=5) as connection:
        connection.execute("BEGIN IMMEDIATE")
        yield connection


def _save(connection, value: dict) -> None:
    connection.execute(
        "INSERT INTO drive_sync_state(id,data) VALUES(3,?) "
        "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
        (json.dumps(value, separators=(",", ":")),),
    )


def _load(connection) -> dict:
    row = connection.execute("SELECT data FROM drive_sync_state WHERE id=3").fetchone()
    value = json.loads(row[0]) if row else {"status": "disconnected"}
    if value["status"] in _PENDING and time.time() >= value["expires_at"]:
        value = {"id": value["id"], "status": "expired"}
        _save(connection, value)
    return value


def _authorization_url(value: dict) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(value["verifier"].encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return "https://www.dropbox.com/oauth2/authorize?" + urlencode({
        "client_id": value["app_key"], "response_type": "code", "token_access_type": "offline",
        "code_challenge": challenge, "code_challenge_method": "S256", "scope": READ_SCOPE,
    })


def _public(value: dict) -> dict:
    result = {"status": value["status"]}
    if value["status"] in _PENDING:
        result.update(id=value["id"], expires_at=value["expires_at"])
    if value["status"] == "awaiting_code":
        result["authorization_url"] = _authorization_url(value)
    return result


def link_status(database: Path) -> dict:
    with _transaction(database) as connection:
        return _public(_load(connection))


def start_link(database: Path, app_key: str, path: str) -> dict:
    if not isinstance(app_key, str) or not re.fullmatch(r"[A-Za-z0-9]{1,128}", app_key):
        raise LinkError("Invalid Dropbox App key.")
    if (not isinstance(path, str) or not 1 < len(path) <= 1024 or not path.startswith("/")
            or "\\" in path or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or any(part in {"", ".", ".."} for part in path[1:].split("/"))
            or not path.lower().endswith(".pdf")):
        raise LinkError("Enter one exact absolute Dropbox PDF path.")
    with _transaction(database) as connection:
        if _load(connection)["status"] in _PENDING:
            raise LinkError("A Dropbox connection is already pending.")
        value = {"id": secrets.token_urlsafe(24), "status": "awaiting_code", "app_key": app_key,
                 "path": path, "verifier": secrets.token_urlsafe(64), "expires_at": time.time() + TTL}
        _save(connection, value)
        return _public(value)


def submit_code(database: Path, id: str, code: str) -> dict:
    if not isinstance(code, str) or not re.fullmatch(r"[\x21-\x7e]{1,2048}", code):
        raise LinkError("Invalid Dropbox authorization code.")
    with _transaction(database) as connection:
        value = _load(connection)
        accepted = value["status"] == "awaiting_code" and value["id"] == id
        if accepted:
            value.update(status="queued", code=code, expires_at=time.time() + TTL)
            _save(connection, value)
    if not accepted:
        raise LinkError("Dropbox connection expired or already submitted.")
    return _public(value)


def read_link_job(database: Path) -> dict | None:
    with _transaction(database) as connection:
        value = _load(connection)
        if value["status"] != "queued":
            return None
        return {key: value[key] for key in ("id", "app_key", "path", "verifier", "code")}


def finish_link_job(database: Path, id: str, outcome: str) -> None:
    if outcome not in _OUTCOMES:
        raise LinkError("Invalid Dropbox connection outcome.")
    with _transaction(database) as connection:
        value = _load(connection)
        if value["status"] == "queued" and value["id"] == id:
            _save(connection, {"id": id, "status": outcome})
