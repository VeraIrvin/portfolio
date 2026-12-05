"""Authenticated Mini App adapter for the shared owner calendar services."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from datetime import date as Date
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.routing import APIRoute
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app import owner_types as domain
from app.calendar_domain import MOSCOW, Span, local_at
from app.config import Settings
from app.drive_sync import request_reprocess, sync_status
from app.dropbox_link import LinkError, link_status, start_link, submit_code
from app.meeting_requests import MeetingError, MeetingRequests
from app.owner_service import OwnerService
from app.planner_reconcile import pending, resolve_pending

if TYPE_CHECKING:
    from app.mini_auth import MiniAuth

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$", max_length=64)]
Ref = Annotated[str, StringConstraints(min_length=2, max_length=100, pattern=r"^(?:[et][1-9][0-9]*|r:[a-z][a-z0-9_-]{0,63}:\d{4}-\d{2}-\d{2})$")]
Positive = Annotated[StrictInt, Field(ge=1, le=2**63 - 1)]
Revision = Annotated[StrictInt, Field(ge=0, le=2**63 - 1)]
Day = Annotated[Date, Field(ge=Date(2, 1, 1), le=Date(9998, 12, 31))]
Instant = Annotated[AwareDatetime, Field(ge=datetime(2, 1, 1, tzinfo=UTC), le=datetime(9998, 12, 31, tzinfo=UTC))]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CategoryInput(Input):
    key: Key
    name: Text
    color: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")] = "#C6CBD3"
    aliases: Annotated[list[Text], Field(max_length=100)] = []
    duration: Annotated[StrictInt, Field(ge=1, le=1440)] | None = None
    blocking: StrictBool = True

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_margins(cls, value):
        if isinstance(value, dict):
            return {key: item for key, item in value.items() if key not in {"before", "after"}}
        return value


class TimesInput(Input):
    start: Instant
    end: Instant | None = None

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_busy_times(cls, value):
        if isinstance(value, dict):
            return {key: item for key, item in value.items() if key not in {"busy_start", "busy_end"}}
        return value

    @model_validator(mode="after")
    def ordered(self):
        if self.end is not None and self.end <= self.start:
            raise ValueError("Invalid event interval")
        return self


class SpanInput(Input):
    start: Instant
    end: Instant

    @model_validator(mode="after")
    def ordered(self):
        if self.end <= self.start:
            raise ValueError("Invalid interval")
        return self


class RuleInput(Input):
    key: Key
    category: Text
    weekdays: Annotated[list[Annotated[StrictInt, Field(ge=0, le=6)]], Field(max_length=7)]
    start: time
    end: time
    mode: Literal["regular", "work", "transfer"] = "regular"
    skip_vacation: StrictBool = False
    trip_policy: Literal["keep", "overlap", "day"] = "keep"
    valid_from: Day | None = None
    valid_through: Day | None = None

    @model_validator(mode="after")
    def ordered(self):
        if (self.mode == "transfer") == bool(self.weekdays):
            raise ValueError("Invalid weekdays for routine mode")
        if self.start.tzinfo is not None or self.end.tzinfo is not None or self.start == self.end:
            raise ValueError("Invalid local routine time")
        if self.valid_from and self.valid_through and self.valid_through < self.valid_from:
            raise ValueError("Invalid routine dates")
        return self


class AddInput(Input):
    name: Literal["add"]
    title: Text
    times: TimesInput
    category: Text | None = None
    remember: CategoryInput | None = None


class MoveInput(Input):
    name: Literal["move"]
    ref: Ref
    times: TimesInput
    title: Text | None = None
    category: Text | None = None


class CancelInput(Input):
    name: Literal["cancel"]
    ref: Ref


class CategoryAction(Input):
    name: Literal["category"]
    draft: CategoryInput
    apply_existing: StrictBool = False


class RoutineInput(Input):
    name: Literal["routine"]
    rule: RuleInput


class CancelRoutineInput(Input):
    name: Literal["cancel_routine"]
    key: Key
    from_day: Day


class VacationInput(Input):
    name: Literal["vacation"]
    start: Day
    end: Day
    remove: StrictBool = False

    @model_validator(mode="after")
    def ordered(self):
        if self.end < self.start or (self.end - self.start).days > 366:
            raise ValueError("Invalid vacation interval")
        return self


class TripInput(Input):
    name: Literal["trip"]
    away: SpanInput
    ref: Annotated[str, StringConstraints(pattern=r"^t[1-9][0-9]*$", max_length=30)] | None = None
    category: Text | None = None


ActionInput = Annotated[AddInput | MoveInput | CancelInput | CategoryAction | RoutineInput | CancelRoutineInput | VacationInput | TripInput, Field(discriminator="name")]


class PreviewInput(Input):
    action: ActionInput


class ApplyInput(PreviewInput):
    revision: Revision


class UndoInput(Input):
    change_id: Positive | None = None


class PendingDecision(Input):
    decision: Literal["approve", "dismiss", "delete"]


class RequestDecision(Input):
    action: Literal["accept", "decline", "counter"]
    version: Positive
    start: Instant | None = None
    end: Instant | None = None

    @model_validator(mode="after")
    def counter_span(self):
        if self.action == "counter":
            if self.start is None or self.end is None or self.end <= self.start:
                raise ValueError("Counterproposal needs an interval")
        elif self.start is not None or self.end is not None:
            raise ValueError("Unexpected counterproposal interval")
        return self


def _action(value: ActionInput) -> domain.Action:
    data = value.model_dump(exclude={"name"})
    if isinstance(value, (AddInput, MoveInput)):
        data["times"] = domain.Times(**data["times"])
        if isinstance(value, AddInput) and data["remember"] is not None:
            data["remember"]["aliases"] = tuple(data["remember"]["aliases"])
            data["remember"] = domain.CategoryDraft(**data["remember"])
    elif isinstance(value, CategoryAction):
        data["draft"]["aliases"] = tuple(data["draft"]["aliases"])
        data["draft"] = domain.CategoryDraft(**data["draft"])
    elif isinstance(value, RoutineInput):
        data["rule"]["weekdays"] = frozenset(data["rule"]["weekdays"])
        data["rule"] = domain.OwnerRule(**data["rule"])
    elif isinstance(value, TripInput):
        data["away"] = Span(**data["away"])
    constructor = {
        "add": domain.AddEvent, "move": domain.Move, "cancel": domain.Cancel,
        "category": domain.SetCategory, "routine": domain.SetRoutine,
        "cancel_routine": domain.CancelRoutine, "vacation": domain.Vacation, "trip": domain.SaveTrip,
    }[value.name]
    return constructor(**data)


class OwnerRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request):
            try:
                response = await handler(request)
                response.headers["Cache-Control"] = "no-store"
                response.headers["X-Robots-Tag"] = "noindex, nofollow"
                return response
            except domain.OwnerError as error:
                raise HTTPException(409, str(error)) from None
            except MeetingError as error:
                raise HTTPException(409, error.message) from None
            except LinkError as error:
                raise HTTPException(409, str(error)) from None
            except sqlite3.Error:
                raise HTTPException(503, "Dropbox connection temporarily unavailable.") from None
            except SQLAlchemyError:
                raise HTTPException(503, "Календарь временно недоступен.") from None
        return safe_handler


def mini_router(settings: Settings, owner: OwnerService, meetings: MeetingRequests, auth: MiniAuth) -> APIRouter:
    router = APIRouter(prefix="/schedule/api/owner", dependencies=[Depends(auth.require)], route_class=OwnerRoute)

    async def link_body(request: Request, fields: set[str]) -> dict:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 8192:
                raise HTTPException(413, "Dropbox request too large.")
            body.extend(chunk)
        try:
            value = json.loads(body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise HTTPException(422, "Invalid Dropbox request.") from None
        if not isinstance(value, dict) or set(value) != fields or any(not isinstance(item, str) for item in value.values()):
            raise HTTPException(422, "Invalid Dropbox request.")
        return value

    @router.get("/dropbox-link")
    def dropbox_status():
        return link_status(settings.database)

    @router.post("/dropbox-link/start")
    async def dropbox_start(request: Request):
        body = await link_body(request, {"app_key", "path"})
        return start_link(settings.database, body["app_key"], body["path"])

    @router.post("/dropbox-link/code")
    async def dropbox_code(request: Request):
        body = await link_body(request, {"id", "code"})
        return submit_code(settings.database, body["id"], body["code"])

    @router.get("/calendar")
    def calendar(view: Literal["month", "week"] = "month", date: Day | None = None):
        selected = date or owner.clock().astimezone(MOSCOW).date()
        if view == "week":
            first = selected - timedelta(days=selected.weekday())
            last = first + timedelta(days=7)
        else:
            first = selected.replace(day=1)
            last = (first + timedelta(days=32)).replace(day=1)
        window = Span(local_at(first), local_at(last))
        snapshot = owner.calendar_snapshot(window)
        for kind in ("entries", "trips"):
            snapshot[kind] = [
                {"ref": entry.ref, "title": entry.title, "timing": entry.timing.event,
                 "category": entry.category, "blocking": entry.blocking}
                for entry in snapshot[kind]
            ]
        snapshot["categories"] = [
            {"key": item.key, "name": item.name, "color": item.color,
             "aliases": item.aliases, "duration": item.duration, "blocking": item.blocking}
            for item in snapshot["categories"]
        ]
        snapshot["exceptions"] = [
            {"routine": item.routine, "original_day": item.original_day, "manual": item.manual,
             "replacement": item.replacement.event if item.replacement is not None else None, "title": item.title}
            for item in snapshot["exceptions"]
        ]
        return {
            "date": selected, "view": view, "start": local_at(first), "end": local_at(last),
            **snapshot,
        }

    @router.get("/pending")
    def proposals(page: Annotated[int, Query(ge=0, le=1_000_000)] = 0):
        with owner.engine.connect() as connection:
            rows = connection.execute(select(pending).where(pending.c.state == "pending")
                .order_by(pending.c.id).offset(page * 10).limit(10))
            items = []
            for row in rows:
                raw = json.loads(row.proposal)
                proposal = {key: raw[key] for key in ("reason", "title", "date", "start", "end", "category_key") if key in raw}
                proposal["allowed_actions"] = ["dismiss"] + (
                    ["delete"] if row.kind == "delete" else
                    ["approve"] if row.kind in ("add", "ocr_add", "import_add") or
                    row.object_id is not None and row.kind != "conflict" else [])
                items.append({"id": row.id, "kind": row.kind, "proposal": proposal})
        return {"items": items}

    @router.post("/pending/{id}/decision")
    def proposal_decision(id: Annotated[int, Path(ge=1, le=2**63 - 1)], body: PendingDecision):
        return {"text": resolve_pending(settings.database, id, body.decision)}

    @router.get("/requests")
    def requests(page: Annotated[int, Query(ge=0, le=1_000_000)] = 0):
        return {"items": [asdict(item) for item in meetings.list_open(page)]}

    @router.post("/requests/{id}/decision")
    def request_decision(id: Annotated[int, Path(ge=1, le=2**63 - 1)], body: RequestDecision):
        counter = Span(body.start, body.end) if body.action == "counter" else None
        return asdict(meetings.decide(id, body.action, expected=body.version, counter=counter))

    @router.get("/sync-status")
    def status():
        return {"status": sync_status(settings.database)}

    @router.post("/sync-reprocess")
    def reprocess():
        return {"text": request_reprocess(settings.database)}

    @router.post("/actions/preview")
    def preview(body: PreviewInput):
        return asdict(owner.preview(_action(body.action)))

    @router.post("/actions/apply")
    def apply(body: ApplyInput):
        return asdict(owner.apply(_action(body.action), expected=body.revision, confirmed=True))

    @router.post("/actions/undo")
    def undo(body: UndoInput):
        return asdict(owner.undo(body.change_id))

    return router
