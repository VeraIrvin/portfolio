"""Bounded, single-file Dropbox access using public-client PKCE credentials."""

import hashlib
import json
import re
import time
from contextlib import contextmanager
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.pdf_limits import pdf_max_bytes

_JSON_LIMIT = 65536
_CHUNK = 65536
_HASH_BLOCK = 4 * 1024 * 1024
_TIMEOUT = 30
_TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
_METADATA_URL = "https://api.dropboxapi.com/2/files/get_metadata"
_DOWNLOAD_URL = "https://content.dropboxapi.com/2/files/download"
READ_SCOPE = "files.metadata.read files.content.read"
_REASONS = frozenset({
    "rate_limited", "dropbox_timeout", "dropbox_auth", "dropbox_access",
    "dropbox_not_found", "dropbox_transport", "dropbox_metadata", "dropbox_changed",
})


class DropboxError(Exception):
    """Only a fixed, safe reason may cross the transport boundary."""

    def __init__(self, reason: str):
        super().__init__(reason if reason in _REASONS else "dropbox_transport")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _text(value, maximum: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and all(33 <= ord(char) <= 126 for char in value))


def _app_key(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value) is not None


def _json(raw: bytes) -> dict:
    try:
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise DropboxError("dropbox_metadata") from None


def _read_json(response) -> dict:
    raw = response.read(_JSON_LIMIT + 1)
    if len(raw) > _JSON_LIMIT:
        raise DropboxError("dropbox_metadata")
    return _json(raw)


def _http_reason(error: HTTPError) -> str:
    if error.code == 429:
        return "rate_limited"
    if error.code == 401:
        return "dropbox_auth"
    if error.code == 403:
        return "dropbox_access"
    if error.code == 404:
        return "dropbox_not_found"
    if error.code == 400:
        return "dropbox_auth" if error.url == _TOKEN_URL else "dropbox_transport"
    if error.code == 409:
        try:
            data = _read_json(error)
            failure = data.get("error")
            if isinstance(failure, dict) and failure.get(".tag") == "path":
                path = failure.get("path")
                if isinstance(path, dict):
                    if path.get(".tag") == "not_found":
                        return "dropbox_not_found"
                    if path.get(".tag") in {"restricted_content", "no_permission"}:
                        return "dropbox_access"
        except (DropboxError, OSError, HTTPException):
            pass
    return "dropbox_transport"


@contextmanager
def _response(opener, request):
    try:
        with opener.open(request, timeout=_TIMEOUT) as response:
            if response.status != 200:
                raise DropboxError("dropbox_transport")
            yield response
    except HTTPError as error:
        try:
            reason = _http_reason(error)
        finally:
            error.close()
        raise DropboxError(reason) from None
    except (TimeoutError, URLError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        raise DropboxError("dropbox_timeout" if isinstance(reason, TimeoutError)
                           else "dropbox_transport") from None
    except (OSError, HTTPException):
        raise DropboxError("dropbox_transport") from None


def _token(opener, fields: dict) -> dict:
    request = Request(_TOKEN_URL, data=urlencode(fields).encode("ascii"),
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    with _response(opener, request) as response:
        data = _read_json(response)
    if (not _text(data.get("access_token"), 8192)
            or not isinstance(data.get("token_type"), str)
            or data["token_type"].lower() != "bearer"
            or type(data.get("expires_in")) is not int
            or not 0 < data["expires_in"] <= 604800):
        raise DropboxError("dropbox_auth")
    return data


def exchange_code(app_key: str, verifier: str, code: str) -> tuple[str, str]:
    """Exchange Dropbox's displayed OOB code without a redirect URI or secret."""
    if (not _app_key(app_key) or not isinstance(verifier, str)
            or re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) is None
            or not _text(code, 4096)):
        raise DropboxError("dropbox_auth")
    data = _token(build_opener(_NoRedirect()), {
        "grant_type": "authorization_code", "client_id": app_key,
        "code_verifier": verifier, "code": code,
    })
    refresh_token, account_id, scope = data.get("refresh_token"), data.get("account_id"), data.get("scope")
    if (not _text(refresh_token, 8192) or not _text(account_id, 256)
            or not isinstance(scope, str) or set(scope.split()) != set(READ_SCOPE.split())):
        raise DropboxError("dropbox_auth")
    return refresh_token, account_id


def _path_valid(path) -> bool:
    return (isinstance(path, str) and 1 < len(path) <= 4096 and path.startswith("/")
            and not any(ord(char) < 32 or ord(char) == 127 for char in path)
            and "\\" not in path
            and all(part not in {"", ".", ".."} for part in path[1:].split("/")))


def _metadata(data: dict, path: str, *, download: bool = False) -> dict:
    try:
        size, digest = data["size"], data["content_hash"]
        modified, identity, revision = data["server_modified"], data["id"], data["rev"]
        # Download returns FileMetadata directly, without the lookup union tag.
        if (data.get(".tag", "file" if download else None) != "file" or type(size) is not int
                or not 0 < size <= pdf_max_bytes()
                or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or not _text(identity, 256) or not identity.startswith("id:")
                or not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{9,64}", revision) is None
                or not isinstance(modified, str)
                or re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", modified) is None
                or (not download or "path_lower" in data) and data.get("path_lower") != path.lower()):
            raise ValueError
        datetime.fromisoformat(modified)
    except (KeyError, ValueError, TypeError):
        raise DropboxError("dropbox_metadata") from None
    return {"size": size, "content_hash": digest, "mtime": modified,
            "id": identity, "rev": revision}


class Dropbox:
    def __init__(self, app_key: str, refresh_token: str, path: str):
        if not _app_key(app_key) or not _text(refresh_token, 8192):
            raise DropboxError("dropbox_auth")
        if not _path_valid(path):
            raise DropboxError("dropbox_metadata")
        self._app_key = app_key
        self._refresh_token = refresh_token
        self._path = path
        self._opener = build_opener(_NoRedirect())
        self._access_token = None
        self._expires = 0.0
        self._fingerprint = None

    def _authorization(self) -> str:
        if self._access_token is None or time.monotonic() >= self._expires:
            started = time.monotonic()
            data = _token(self._opener, {
                "grant_type": "refresh_token", "client_id": self._app_key,
                "refresh_token": self._refresh_token,
            })
            self._access_token = data["access_token"]
            self._expires = started + max(0, data["expires_in"] - 30)
        return "Bearer " + self._access_token

    def stat(self) -> dict:
        # A failed lookup must not leave an earlier revision available to fetch.
        self._fingerprint = None
        request = Request(_METADATA_URL, data=json.dumps({"path": self._path}).encode(),
                          headers={"Authorization": self._authorization(),
                                   "Content-Type": "application/json"})
        with _response(self._opener, request) as response:
            fingerprint = _metadata(_read_json(response), self._path)
        self._fingerprint = fingerprint
        return fingerprint.copy()

    def fetch(self, path: Path) -> None:
        fingerprint = self._fingerprint
        if fingerprint is None:
            raise DropboxError("dropbox_metadata")
        request = Request(_DOWNLOAD_URL, data=b"", headers={
            "Authorization": self._authorization(),
            "Dropbox-API-Arg": json.dumps({"path": "rev:" + fingerprint["rev"]}),
            "Content-Type": "application/octet-stream",
        })
        with _response(self._opener, request) as response:
            raw = response.headers.get("Dropbox-API-Result")
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > _JSON_LIMIT:
                raise DropboxError("dropbox_metadata")
            metadata = _metadata(_json(raw.encode("utf-8")), self._path, download=True)
            if metadata != fingerprint:
                raise DropboxError("dropbox_changed")
            total, block_size = 0, 0
            limit = pdf_max_bytes()
            block_hash, content_hash = hashlib.sha256(), hashlib.sha256()
            try:
                with path.open("wb") as destination:
                    while True:
                        chunk = response.read(min(_CHUNK, fingerprint["size"] - total + 1))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > fingerprint["size"] or total > limit:
                            raise DropboxError("dropbox_changed")
                        destination.write(chunk)
                        offset = 0
                        while offset < len(chunk):
                            end = min(len(chunk), offset + _HASH_BLOCK - block_size)
                            block_hash.update(memoryview(chunk)[offset:end])
                            block_size += end - offset
                            offset = end
                            if block_size == _HASH_BLOCK:
                                content_hash.update(block_hash.digest())
                                block_hash, block_size = hashlib.sha256(), 0
                    if block_size:
                        content_hash.update(block_hash.digest())
                    if total != fingerprint["size"] or content_hash.hexdigest() != fingerprint["content_hash"]:
                        raise DropboxError("dropbox_changed")
            except (DropboxError, OSError, HTTPException):
                path.unlink(missing_ok=True)
                raise
