"""Private evidence cache for changed planner cells and their direct neighbors."""

import hashlib
import json
from datetime import date, timedelta

from sqlalchemy import Column, String, Table, Text, select
from sqlalchemy.dialects.sqlite import insert

from app.calendar_store import metadata
from app.planner_recognition import Candidate, recognize

cells = Table(
    "planner_cell_cache", metadata,
    Column("source", String, primary_key=True),
    Column("day", String, primary_key=True),
    Column("fingerprint", String, nullable=False),
    Column("candidates", Text, nullable=False),
)
_DAY = timedelta(days=1)


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def recognize_changed_cells(connection, payload, source, catalog):
    """Keep the active horizon only; reuse a cell when evidence and policy agree."""
    previous = {row.day: row for row in connection.execute(select(cells).where(cells.c.source == source))}
    evidence = {cell["date"]: (cell.get("text_fingerprint"), cell.get("render_fingerprint"),
                               cell.get("ocr"), cell.get("vacation_sticker"))
                if "text_fingerprint" in cell and "render_fingerprint" in cell else _hash(cell)
                for cell in payload.get("cells", ())}
    policy = _hash(["event-interval-v2", payload.get("recognition_input_version"),
                    sorted(({key: value for key, value in item.items() if key not in ("before", "after")}
                            for item in catalog), key=lambda row: row["key"])])
    changes = []
    for cell in payload.get("cells", ()):
        day = cell["date"]
        local = date.fromisoformat(day)
        fingerprint = _hash([policy, evidence[day], evidence.get((local - _DAY).isoformat()),
                             evidence.get((local + _DAY).isoformat())])
        row = previous.get(day)
        if row is not None and row.fingerprint == fingerprint and not payload.get("reprocess"):
            candidates = [Candidate.model_validate(item) for item in json.loads(row.candidates)]
        else:
            candidates = recognize(cell, catalog)
            changes.append(dict(source=source, day=day, fingerprint=fingerprint, candidates=json.dumps(
                [candidate.model_dump(mode="json") for candidate in candidates], ensure_ascii=False,
            )))
        yield cell, candidates
    if changes:
        stmt = insert(cells)
        connection.execute(stmt.on_conflict_do_update(
            index_elements=[cells.c.source, cells.c.day],
            set_={"fingerprint": stmt.excluded.fingerprint, "candidates": stmt.excluded.candidates},
        ), changes)
    obsolete = previous.keys() - evidence.keys()
    if obsolete:
        connection.execute(cells.delete().where(cells.c.source == source, cells.c.day.in_(obsolete)))
