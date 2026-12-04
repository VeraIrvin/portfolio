import hashlib
import io
import json
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import Request

import pytest

from app import dropbox_transport as transport
from app.dropbox_transport import Dropbox, DropboxError, exchange_code

APP_KEY = "synthetic_public_key"
REFRESH = "synthetic_refresh"
ACCESS = "synthetic_access"
PRIVATE_PATH = "/Private/Owner schedule.pdf"
BODY = b"%PDF-1.7\nsynthetic private PDF\n%%EOF\n"


def content_hash(body):
    return hashlib.sha256(b"".join(
        hashlib.sha256(body[start:start + 4 * 1024 * 1024]).digest()
        for start in range(0, len(body), 4 * 1024 * 1024)
    )).hexdigest()


def metadata(body=BODY, **changes):
    return {
        ".tag": "file", "size": len(body), "content_hash": content_hash(body),
        "server_modified": "2026-12-01T10:00:00Z", "id": "id:synthetic-file",
        "rev": "0123456789abcdef", "path_lower": PRIVATE_PATH.lower(), **changes,
    }


def token(**changes):
    return {"access_token": ACCESS, "token_type": "bearer", "expires_in": 14400,
            "refresh_token": REFRESH, "account_id": "dbid:synthetic-account",
            "scope": transport.READ_SCOPE, **changes}


class Response(io.BytesIO):
    status = 200

    def __init__(self, value=b"", *, headers=None, fragment=None):
        super().__init__(json.dumps(value).encode() if isinstance(value, dict) else value)
        self.headers = headers or {}
        self.fragment = fragment
        self.read_sizes = []

    def read(self, size=-1):
        assert size > 0, "All network reads must be bounded"
        self.read_sizes.append(size)
        return super().read(min(size, self.fragment) if self.fragment else size)


class Opener:
    def __init__(self):
        self.responses = []
        self.requests = []

    def open(self, request, *, timeout):
        assert timeout == 30
        assert request.full_url in {
            "https://api.dropboxapi.com/oauth2/token",
            "https://api.dropboxapi.com/2/files/get_metadata",
            "https://content.dropboxapi.com/2/files/download",
        }
        self.requests.append(request)
        assert self.responses, "Unexpected network operation"
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture(autouse=True)
def opener(monkeypatch):
    monkeypatch.setenv("SCHEDULE_PDF_MAX_BYTES", str(8 * 1024 * 1024))
    result = Opener()

    def build(*handlers):
        assert len(handlers) == 1
        assert isinstance(handlers[0], transport._NoRedirect)
        return result

    monkeypatch.setattr(transport, "build_opener", build)
    return result


def prepared(opener, body=BODY):
    opener.responses.extend([Response(token()), Response(metadata(body))])
    client = Dropbox(APP_KEY, REFRESH, PRIVATE_PATH)
    fingerprint = client.stat()
    return client, fingerprint


def test_oob_exchange_uses_pkce_without_secret_or_redirect(opener):
    opener.responses.append(Response(token()))
    assert exchange_code(APP_KEY, "v" * 43, "synthetic-code") == (REFRESH, "dbid:synthetic-account")
    request, = opener.requests
    assert parse_qs(request.data.decode()) == {
        "client_id": [APP_KEY], "grant_type": ["authorization_code"],
        "code_verifier": ["v" * 43], "code": ["synthetic-code"],
    }


@pytest.mark.parametrize("changes", [
    {"refresh_token": None}, {"account_id": ""}, {"access_token": "bad\ntoken"},
    {"expires_in": True}, {"expires_in": 0}, {"expires_in": 604801},
    {"token_type": None}, {"token_type": "Basic"},
    {"scope": "files.metadata.read files.content.read files.content.write"},
    {"scope": None},
])
def test_exchange_rejects_invalid_credentials(opener, changes):
    opener.responses.append(Response(token(**changes)))
    with pytest.raises(DropboxError, match="^dropbox_auth$"):
        exchange_code(APP_KEY, "v" * 43, "synthetic-code")


def test_refresh_is_memory_cached_and_expires(opener, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(transport.time, "monotonic", lambda: now[0])
    client, fingerprint = prepared(opener)
    assert fingerprint == {
        "size": len(BODY), "content_hash": content_hash(BODY),
        "mtime": "2026-12-01T10:00:00Z", "id": "id:synthetic-file", "rev": "0123456789abcdef",
    }
    opener.responses.append(Response(metadata()))
    client.stat()
    assert len(opener.requests) == 3
    now[0] += 14400
    opener.responses.extend([Response(token(access_token="replacement")), Response(metadata())])
    client.stat()
    assert len(opener.requests) == 5
    assert parse_qs(opener.requests[0].data.decode()) == {
        "grant_type": ["refresh_token"], "client_id": [APP_KEY], "refresh_token": [REFRESH],
    }
    assert opener.requests[-1].get_header("Authorization") == "Bearer replacement"
    assert all(json.loads(request.data) == {"path": PRIVATE_PATH}
               for request in opener.requests if request.full_url.endswith("get_metadata"))


@pytest.mark.parametrize("path", ["", "/", "relative.pdf", "id:other", "rev:123", "/a/../b.pdf",
                                  "/a//b.pdf", "/a/./b.pdf", "/a.pdf\n", "/a\\b.pdf", "/a/"])
def test_only_literal_single_file_paths_are_accepted(opener, path):
    with pytest.raises(DropboxError, match="^dropbox_metadata$"):
        Dropbox(APP_KEY, REFRESH, path)
    assert not opener.requests


@pytest.mark.parametrize("changes", [
    {".tag": "folder"}, {"size": True}, {"size": 0}, {"size": 513 * 1024 * 1024},
    {"content_hash": "a" * 63}, {"content_hash": "A" * 64}, {"id": ""},
    {"rev": "rev:untrusted"}, {"server_modified": "2026-12-01T10:00:00"},
    {"server_modified": "2026-99-01T10:00:00Z"}, {"path_lower": "/other.pdf"},
])
def test_rejects_untrusted_metadata(opener, changes):
    opener.responses.extend([Response(token()), Response(metadata(**changes))])
    with pytest.raises(DropboxError, match="^dropbox_metadata$"):
        Dropbox(APP_KEY, REFRESH, PRIVATE_PATH).stat()


def test_fetch_requires_successful_stat_and_does_not_use_mutated_result(opener, tmp_path):
    client = Dropbox(APP_KEY, REFRESH, PRIVATE_PATH)
    path = tmp_path / "download.pdf"
    with pytest.raises(DropboxError, match="^dropbox_metadata$"):
        client.fetch(path)
    assert not opener.requests
    client, result = prepared(opener)
    result["rev"] = "untrusted"
    opener.responses.append(Response(BODY, headers={"Dropbox-API-Result": json.dumps(metadata())}))
    client.fetch(path)
    assert path.read_bytes() == BODY
    assert json.loads(opener.requests[-1].get_header("Dropbox-api-arg")) == {
        "path": "rev:0123456789abcdef",
    }


@pytest.mark.parametrize("length", [4 * 1024 * 1024 - 1, 4 * 1024 * 1024, 4 * 1024 * 1024 + 17])
def test_dropbox_hash_uses_four_megabyte_blocks_with_fragmented_reads(opener, tmp_path, length):
    body = b"x" * length
    client, _ = prepared(opener, body)
    response = Response(body, headers={"Dropbox-API-Result": json.dumps(metadata(body))}, fragment=7001)
    opener.responses.append(response)
    path = tmp_path / "download.pdf"
    client.fetch(path)
    assert path.read_bytes() == body
    assert max(response.read_sizes) <= 65536


@pytest.mark.parametrize("body", [BODY[:-1], BODY + b"extra", b"x" * len(BODY)])
def test_download_checks_size_and_content_hash_and_removes_partial(opener, tmp_path, body):
    client, _ = prepared(opener)
    response = Response(body, headers={"Dropbox-API-Result": json.dumps(metadata())})
    opener.responses.append(response)
    path = tmp_path / "download.pdf"
    with pytest.raises(DropboxError, match="^dropbox_changed$"):
        client.fetch(path)
    assert not path.exists()
    assert max(response.read_sizes) <= len(BODY) + 1


@pytest.mark.parametrize("changes", [{"rev": "abcdef0123456789"}, {"id": "id:replacement"},
                                      {"content_hash": "a" * 64}])
def test_download_metadata_must_match_last_stat_before_writing(opener, tmp_path, changes):
    client, _ = prepared(opener)
    response = Response(BODY, headers={"Dropbox-API-Result": json.dumps(metadata(**changes))})
    opener.responses.append(response)
    path = tmp_path / "download.pdf"
    with pytest.raises(DropboxError, match="^dropbox_changed$"):
        client.fetch(path)
    assert not path.exists()
    assert not response.read_sizes


@pytest.mark.parametrize("raw", [b"not json", b"[]", b"{" + b" " * 65536])
def test_metadata_json_is_bounded_and_validated(opener, raw):
    response = Response(raw)
    opener.responses.extend([Response(token()), response])
    with pytest.raises(DropboxError, match="^dropbox_metadata$"):
        Dropbox(APP_KEY, REFRESH, PRIVATE_PATH).stat()
    assert response.read_sizes == [65537]


@pytest.mark.parametrize("header", [None, "x" * 65537, "not-json", "[]"])
def test_download_metadata_header_is_required_and_bounded(opener, tmp_path, header):
    client, _ = prepared(opener)
    opener.responses.append(Response(BODY, headers={"Dropbox-API-Result": header}))
    path = tmp_path / "download.pdf"
    with pytest.raises(DropboxError, match="^dropbox_metadata$"):
        client.fetch(path)
    assert not path.exists()


@pytest.mark.parametrize(("status", "reason"), [
    (301, "dropbox_transport"), (302, "dropbox_transport"), (307, "dropbox_transport"),
    (401, "dropbox_auth"), (403, "dropbox_access"), (404, "dropbox_not_found"),
    (429, "rate_limited"), (500, "dropbox_transport"),
])
def test_http_errors_never_expose_response_or_credentials(opener, status, reason):
    error = HTTPError(transport._TOKEN_URL, status, "private upstream text", {}, io.BytesIO(b"secret"))
    opener.responses.append(error)
    with pytest.raises(DropboxError) as caught:
        exchange_code(APP_KEY, "v" * 43, "synthetic-code")
    assert str(caught.value) == reason
    assert caught.value.__suppress_context__


@pytest.mark.parametrize(("error", "reason"), [
    (URLError(TimeoutError("private timeout")), "dropbox_timeout"),
    (TimeoutError("private timeout"), "dropbox_timeout"),
    (URLError("private transport failure"), "dropbox_transport"),
    (OSError("private socket failure"), "dropbox_transport"),
])
def test_network_errors_are_fixed_codes(opener, error, reason):
    opener.responses.append(error)
    with pytest.raises(DropboxError) as caught:
        exchange_code(APP_KEY, "v" * 43, "synthetic-code")
    assert str(caught.value) == reason


def test_not_found_error_is_structured_not_a_substring_match(opener):
    client, _ = prepared(opener)
    body = json.dumps({"error": {".tag": "path", "path": {".tag": "not_found"}}}).encode()
    opener.responses.append(HTTPError(transport._METADATA_URL, 409, "private", {}, io.BytesIO(body)))
    with pytest.raises(DropboxError, match="^dropbox_not_found$"):
        client.stat()
    with pytest.raises(DropboxError, match="^dropbox_metadata$"):
        client.fetch(None)


def test_redirect_handler_refuses_credential_forwarding():
    request = Request(transport._TOKEN_URL, data=b"private", headers={"Authorization": "Bearer private"})
    assert transport._NoRedirect().redirect_request(
        request, None, 307, "redirect", {}, "https://unrelated.invalid/steal",
    ) is None


def test_error_class_cannot_echo_arbitrary_text():
    assert str(DropboxError("private response body")) == "dropbox_transport"


def test_download_accepts_direct_file_metadata_without_union_tag(opener, tmp_path):
    client, _ = prepared(opener)
    result = metadata()
    del result[".tag"]
    opener.responses.append(Response(BODY, headers={"Dropbox-API-Result": json.dumps(result)}))
    path = tmp_path / "download.pdf"
    client.fetch(path)
    assert path.read_bytes() == BODY
