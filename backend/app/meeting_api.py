"""Public submission only; no request IDs, contents, or delivery state leave this route."""

import asyncio
from datetime import date, time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app import calendar_api
from app.config import BASE_PATH, Settings
from app.meeting_requests import MeetingError, MeetingRequests
from app.work_calendar import WorkCalendar

MAX_BODY_BYTES = 16 * 1024
BODY_TIMEOUT_SECONDS = 5
ACKNOWLEDGEMENT = "Request sent. This is not a confirmed meeting."
INVALID_REQUEST = "Check your name, Telegram username, and the proposed date and time."
CONFLICT = "That time is no longer available, or this submission key was already used for different details."
ClockInput = Annotated[str, StringConstraints(pattern=r"^[0-9]{2}:[0-9]{2}$", min_length=5, max_length=5)]


class MeetingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    telegram_username: Annotated[str, StringConstraints(min_length=5, max_length=33)]
    date: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", min_length=10, max_length=10)]
    start_time: ClockInput
    end_time: ClockInput
    next_day: bool = False
    comment: Annotated[str, StringConstraints(max_length=2000)] = ""


async def _body(request: Request) -> bytearray:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json" or request.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(415, "Send an uncompressed JSON request.")
    declared = request.headers.getlist("content-length")
    if declared:
        length = declared[0]
        if len(declared) != 1 or not length.isascii() or not length.isdecimal() or len(length) > 10:
            raise HTTPException(400, "Invalid request body.")
        if int(length) > MAX_BODY_BYTES:
            raise HTTPException(413, "Request body is too large.")
    body = bytearray()
    try:
        async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise HTTPException(413, "Request body is too large.")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Request body timed out.") from None
    except ClientDisconnect:
        raise HTTPException(400, "Incomplete request body.") from None
    return body


def meeting_router(settings: Settings, engine: Engine, holidays: WorkCalendar) -> APIRouter:
    router = APIRouter(prefix=f"{BASE_PATH}/api/public")
    service = MeetingRequests(engine, holidays, min_minutes=settings.meeting_min_minutes,
                              clock=lambda: calendar_api.utc_now())

    @router.post("/meeting-requests", status_code=201)
    async def submit(request: Request) -> JSONResponse:
        keys = request.headers.getlist("idempotency-key")
        try:
            if len(keys) != 1 or len(keys[0]) != 36:
                raise ValueError
            key = UUID(keys[0])
            if key.version != 4 or str(key) != keys[0].lower():
                raise ValueError
        except ValueError:
            raise HTTPException(422, "A valid submission key is required.") from None

        raw = await _body(request)
        try:
            item = MeetingInput.model_validate_json(raw)
            day = date.fromisoformat(item.date)
            start, end = time.fromisoformat(item.start_time), time.fromisoformat(item.end_time)
        except ValueError:
            raise HTTPException(422, INVALID_REQUEST) from None

        try:
            if not settings.database.is_file():
                raise HTTPException(503, "Schedule unavailable")
            fresh = await run_in_threadpool(
                service.submit, key, name=item.name, telegram_username=item.telegram_username,
                date=day, start_time=start, end_time=end, next_day=item.next_day, comment=item.comment,
            )
        except MeetingError as exc:
            if exc.code == "invalid":
                raise HTTPException(422, INVALID_REQUEST) from None
            if exc.code == "conflict":
                raise HTTPException(409, CONFLICT) from None
            raise HTTPException(503, "Schedule unavailable") from None
        except SQLAlchemyError:
            raise HTTPException(503, "Schedule unavailable") from None
        return JSONResponse({"message": ACKNOWLEDGEMENT}, status_code=201 if fresh else 200)

    return router
