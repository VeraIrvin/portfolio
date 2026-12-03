from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from app.calendar_domain import (
    MOSCOW,
    Span,
    busy_segments,
    private_events,
    publication_window,
)
from app.calendar_store import read_calendar, read_settings
from app.config import BASE_PATH, Settings
from app.work_calendar import WorkCalendar

MONOCHROME_COLOR = "#C6CBD3"


class BusyItem(BaseModel):
    start: datetime
    end: datetime
    label: Literal["Busy"] = "Busy"
    color: str


class PublicCalendar(BaseModel):
    timezone: Literal["Europe/Moscow"] = "Europe/Moscow"
    server_now: datetime
    range_start: datetime
    range_end: datetime
    busy: list[BusyItem]


def utc_now() -> datetime:
    return datetime.now(UTC)


def _requested_window(request: Request, allowed: Span) -> Span | None:
    query = request.query_params
    if "from" not in query and "to" not in query:
        return allowed
    try:
        if len(query.getlist("from")) != 1 or len(query.getlist("to")) != 1:
            raise ValueError
        start, end = (datetime.fromisoformat(query[name]) for name in ("from", "to"))
        return allowed.intersect(Span(start, end))
    except (ValueError, OverflowError):
        raise HTTPException(422, "Invalid calendar range") from None


def calendar_router(settings: Settings, engine: Engine, holidays: WorkCalendar) -> APIRouter:
    router = APIRouter(prefix=f"{BASE_PATH}/api/public")

    @router.get("/calendar")
    def calendar(request: Request) -> PublicCalendar:
        now = utc_now()
        allowed = publication_window(now)
        window = _requested_window(request, allowed)
        rows = []
        try:
            if not settings.database.is_file():
                raise HTTPException(503, "Schedule unavailable")
            with engine.connect() as connection:
                _start_read(connection)
                state = read_settings(connection)
                if state is None or not state.published:
                    raise HTTPException(503, "Schedule unavailable")
                inputs = read_calendar(connection, window) if window is not None else None
            if window is not None and inputs is not None:
                confirmed = tuple(private_events(inputs, window, holidays))
                segments = sorted(busy_segments(confirmed, window), key=lambda row: (
                    row[0].start, row[0].end, row[1],
                ))
                rows = [
                    BusyItem(
                        start=span.start.astimezone(MOSCOW), end=span.end.astimezone(MOSCOW),
                        color=MONOCHROME_COLOR if state.monochrome else color,
                    )
                    for span, color in segments
                ]
        except (SQLAlchemyError, ValueError, KeyError, OverflowError):
            raise HTTPException(503, "Schedule unavailable") from None
        return PublicCalendar(
            server_now=now.astimezone(MOSCOW), range_start=allowed.start.astimezone(MOSCOW),
            range_end=allowed.end.astimezone(MOSCOW), busy=rows,
        )

    return router


def _start_read(connection: Connection) -> None:
    # sqlite3's legacy transaction mode does not start a transaction for SELECT.
    connection.exec_driver_sql("BEGIN")
