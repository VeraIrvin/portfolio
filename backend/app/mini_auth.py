"""Local, owner-only Telegram initData exchange and short Bearer sessions."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.requests import ClientDisconnect

_MAX_BODY = 16384
_MAX_INIT_DATA = 8192
_SESSION_SECONDS = 600
_INIT_SECONDS = 300
_FUTURE_SECONDS = 30
_ERROR = "Authentication required"
_TOKEN_PATTERN = re.compile(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,128}")


def utc_now() -> datetime:
    return datetime.now(UTC)


def _unauthorized() -> HTTPException:
    return HTTPException(401, _ERROR, headers={
        "WWW-Authenticate": "Bearer", "Cache-Control": "no-store",
    })


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("Invalid JSON constant")


def _json(value: str | bytes | bytearray) -> object:
    return json.loads(value, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


class MiniAuth:
    def __init__(
        self, owner_id: int | None, bot_token: str | None, *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._clock = clock
        self._owner = owner_id
        self._telegram_key = None
        self._session_key = None
        if owner_id is None and bot_token is None:
            return
        if (
            type(owner_id) is not int or not 0 < owner_id < 2**52
            or not isinstance(bot_token, str) or not _TOKEN_PATTERN.fullmatch(bot_token)
        ):
            raise ValueError("Invalid Mini App configuration")
        self._telegram_key = hmac.digest(b"WebAppData", bot_token.encode(), "sha256")
        self._session_key = hmac.digest(
            bot_token.encode(), b"schedule/mini/owner-session/v1", "sha256",
        )

    @classmethod
    def from_env(cls) -> "MiniAuth":
        if os.environ.get("SCHEDULE_MINI_ENABLED") != "1":
            return cls(None, None)
        try:
            owner = os.environ.get("OWNER_TELEGRAM_ID", "")
            if not re.fullmatch(r"[1-9][0-9]{0,15}", owner):
                raise ValueError("Invalid owner")
            path = os.environ.get("TELEGRAM_BOT_TOKEN_FILE")
            if path:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with os.fdopen(fd, "rb") as secret:
                    info = os.fstat(secret.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                        raise ValueError("Invalid secret file")
                    token = secret.read(257)
                    if len(token) > 256:
                        raise ValueError("Invalid secret length")
                token = token.decode("utf-8").strip()
            else:
                token = os.environ.get("TELEGRAM_BOT_TOKEN")
            return cls(int(owner), token)
        except (OSError, UnicodeError, ValueError):
            raise ValueError("Invalid Mini App configuration") from None

    def _verify_init_data(self, value: str, now: int) -> None:
        if not value or len(value) > _MAX_INIT_DATA:
            raise ValueError("Invalid data")
        if re.search(r"%(?![0-9a-fA-F]{2})", value):
            raise ValueError("Invalid encoding")
        pairs = parse_qsl(
            value, keep_blank_values=True, strict_parsing=True,
            encoding="utf-8", errors="strict", max_num_fields=32,
        )
        fields = {}
        for key, item in pairs:
            if (
                key in fields or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key)
                or len(item) > 4096 or "\n" in item or "\r" in item
            ):
                raise ValueError("Invalid fields")
            fields[key] = item
        supplied = fields.pop("hash", "")
        if not re.fullmatch(r"[0-9a-f]{64}", supplied):
            raise ValueError("Invalid hash")
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        expected = hmac.new(self._telegram_key, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError("Invalid signature")
        date = fields.get("auth_date", "")
        if not re.fullmatch(r"[0-9]{1,12}", date):
            raise ValueError("Invalid date")
        age = now - int(date)
        if not -_FUTURE_SECONDS <= age <= _INIT_SECONDS:
            raise ValueError("Expired data")
        user = _json(fields.get("user", ""))
        if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] != self._owner:
            raise ValueError("Invalid owner")

    def _issue(self, now: int) -> str:
        payload = f"v1.{self._owner}.{now}.{now + _SESSION_SECONDS}.{secrets.token_hex(16)}"
        tag = hmac.new(self._session_key, payload.encode(), hashlib.sha256).hexdigest()
        return f"{payload}.{tag}"

    def require(self, request: Request) -> int:
        """FastAPI dependency: authenticate only a short-lived Authorization Bearer."""
        if getattr(request.state, "mini_auth", None) is self:
            return self._owner
        if self._session_key is None:
            raise _unauthorized()
        headers = request.headers.getlist("authorization")
        if len(headers) != 1 or len(headers[0]) > 512:
            raise _unauthorized()
        scheme, separator, token = headers[0].partition(" ")
        if not separator or scheme.lower() != "bearer":
            raise _unauthorized()
        match = re.fullmatch(
            r"(v1\.([1-9][0-9]{0,15})\.([0-9]{1,12})\.([0-9]{1,12})\.[0-9a-f]{32})\.([0-9a-f]{64})",
            token,
        )
        if match is None:
            raise _unauthorized()
        payload, owner, issued, expires, supplied = match.groups()
        expected = hmac.new(self._session_key, payload.encode(), hashlib.sha256).hexdigest()
        now = int(self._clock().timestamp())
        if (
            not hmac.compare_digest(supplied, expected) or int(owner) != self._owner
            or int(expires) - int(issued) != _SESSION_SECONDS
            or int(issued) > now + _FUTURE_SECONDS or int(expires) <= now
        ):
            raise _unauthorized()
        request.state.mini_auth = self
        return self._owner

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.post("/schedule/api/owner/auth/telegram")
        async def telegram(request: Request, response: Response) -> dict:
            if self._telegram_key is None:
                raise _unauthorized()
            try:
                if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                    raise ValueError("Invalid content type")
                lengths = request.headers.getlist("content-length")
                if lengths and (
                    len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,6}", lengths[0])
                    or int(lengths[0]) > _MAX_BODY
                ):
                    raise ValueError("Invalid length")
                body = bytearray()
                async with asyncio.timeout(2):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > _MAX_BODY:
                            raise ValueError("Body too large")
                        body.extend(chunk)
                data = _json(body)
                if not isinstance(data, dict) or set(data) != {"init_data"} or not isinstance(data["init_data"], str):
                    raise ValueError("Invalid body")
                now = int(self._clock().timestamp())
                self._verify_init_data(data["init_data"], now)
            except (ValueError, UnicodeError, RecursionError, TimeoutError, ClientDisconnect):
                raise _unauthorized() from None
            response.headers["Cache-Control"] = "no-store"
            return {"token": self._issue(now), "expires_in": _SESSION_SECONDS}

        return router
