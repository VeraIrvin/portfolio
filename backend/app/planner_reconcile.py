"""Private, transactional reconciliation of positively recognized planner evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import (
    Boolean,
    Column,
    Index,
    Integer,
    String,
    Table,
    Text,
    func,
    insert,
    select,
    update,
)

from app.calendar_domain import MOSCOW, Span, local_at, private_events
from app.calendar_store import (
    events,
    exceptions,
    metadata,
    read_calendar,
    routines,
    stored,
    vacations,
)
from app.db import Category, create_db_engine
from app.owner_service import aliases, changes, ensure_default_category
from app.owner_types import OwnerError
from app.planner_cache import recognize_changed_cells
from app.work_calendar import load_work_calendar

objects = Table(
    "planner_objects", metadata,
    Column("id", Integer, primary_key=True),
    Column("source", String, nullable=False),
    Column("signature", String, nullable=False),
    Column("proposal", Text, nullable=False),
    Column("target", Text, nullable=False),
    Column("snapshot", Text, nullable=False),
    Column("version", String, nullable=False),
    Column("owner_change", Integer, nullable=False),
    Column("tombstone", Boolean, nullable=False, server_default="0"),
)
pending = Table(
    "planner_pending", metadata,
    Column("id", Integer, primary_key=True),
    Column("source", String, nullable=False),
    Column("key", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("proposal", Text, nullable=False),
    Column("object_id", Integer),
    Column("state", String, nullable=False),
)
Index("planner_objects_source", objects.c.source)
Index("planner_pending_source_key", pending.c.source, pending.c.key)
Index("planner_pending_state_id", pending.c.state, pending.c.id)


def _json(value):
    return json.dumps(value, default=lambda item: item.isoformat(), sort_keys=True, ensure_ascii=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()

def _defaults(category):
    """Hash shared DB policy, not the import worker's private sticker config."""
    basis = {key: value for key, value in category.items() if key not in ("evidence", "before", "after")}
    basis["aliases"] = sorted(basis.get("aliases", ()))
    return _hash(basis)


def _defaults_match(proposal, category):
    if proposal.get("defaults") == _defaults(category):
        return True
    legacy = {key: value for key, value in category.items() if key != "evidence"}
    legacy.update(before=proposal.get("before", 0), after=proposal.get("after", 0))
    legacy["aliases"] = sorted(legacy.get("aliases", ()))
    return proposal.get("defaults") == _hash(legacy)


def _identity(proposal):
    return {key: value for key, value in proposal.items()
            if key not in ("before", "after", "defaults") and key not in _REVIEW_PROVENANCE}




def _catalog(connection):
    names = {}
    for row in connection.execute(select(aliases)):
        names.setdefault(row.category_id, []).append(row.alias)
    rows = connection.execute(select(Category)).all()
    config = {}
    if path := os.environ.get("SCHEDULE_PLANNER_STICKERS_FILE"):
        try:
            config = json.loads(Path(path).read_text())
            if (not isinstance(config, dict) or set(config) - {row.slug for row in rows} or
                    any(not isinstance(value, list) or
                        any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item)
                            for item in value) for value in config.values())):
                raise ValueError
        except (OSError, ValueError):
            raise OwnerError("Не удалось прочитать утверждённые обозначения планера.") from None
    return {row.slug: row for row in rows}, [dict(
        key=row.slug, name=row.name, color=row.public_color,
        aliases=tuple(names.get(row.id, ())), duration=row.duration,
        before=row.before, after=row.after, blocking=row.blocking,
        evidence={"sticker_fingerprints": config.get(row.slug, [])},
    ) for row in rows]


def _where(target):
    if target["kind"] == "event":
        return events.c.id == target["id"]
    return ((exceptions.c.rule_key == target["rule"]) &
            (exceptions.c.original_day == date.fromisoformat(target["day"])) &
            exceptions.c.manual.is_(False))


def _snapshot(connection, target):
    if target["kind"] == "event":
        row = connection.execute(select(events).where(_where(target))).mappings().one_or_none()
        return _json(dict(row) if row else None)
    if target["kind"] == "vacation":
        return _json(connection.scalar(select(vacations.c.day).where(
            vacations.c.day == date.fromisoformat(target["day"]),
        )))
    rule = connection.execute(select(routines).where(routines.c.key == target["rule"])).mappings().one_or_none()
    rows = connection.execute(select(exceptions).where(
        exceptions.c.rule_key == target["rule"],
        exceptions.c.original_day == date.fromisoformat(target["day"]),
    ).order_by(exceptions.c.manual)).mappings().all()
    return _json({"rule": dict(rule) if rule else None, "exceptions": [dict(row) for row in rows]})


def _owner_override(connection, target):
    if target["kind"] != "occurrence":
        return False
    return connection.execute(select(exceptions).where(
        exceptions.c.rule_key == target["rule"],
        exceptions.c.original_day == date.fromisoformat(target["day"]),
        exceptions.c.manual.is_(True),
    )).first() is not None


def reviewed_occurrence(connection, proposal, original_start):
    start = datetime.fromisoformat(proposal["start"])
    if original_start is None or start != original_start:
        return None
    window = Span(start, start + timedelta(days=1))
    matches = [
        entry for entry in private_events(read_calendar(connection, window), window, load_work_calendar())
        if entry.ref.startswith("r:") and entry.category_key == proposal["category_key"]
        and entry.timing.event.start == start
    ]
    if len(matches) > 1:
        raise OwnerError("В это время есть несколько вхождений серии; расписание не изменено.")
    if matches:
        entry = matches[0]
        _, rule, day = entry.ref.split(":")
        return dict(kind="occurrence", rule=rule, day=day), entry.timing.event
    return None


_REVIEW_PROVENANCE = frozenset({"time_source", "duration_source"})


def _pending_key(kind, object_id, proposal, generation):
    if _REVIEW_PROVENANCE.intersection(proposal):
        proposal = {key: value for key, value in proposal.items() if key not in _REVIEW_PROVENANCE}
    return _hash([kind, object_id, proposal, generation])


def _queue(connection, source, kind, proposal, object_id=None, generation=None):
    key = _pending_key(kind, object_id, proposal, generation)
    row = connection.execute(select(pending).where(
        pending.c.source == source, pending.c.key == key,
    ).order_by(pending.c.id.desc())).first()
    if row is None:
        row = next((item for item in connection.execute(select(pending).where(
            pending.c.source == source, pending.c.kind == kind,
            pending.c.object_id.is_(None) if object_id is None else pending.c.object_id == object_id,
        ).order_by(pending.c.id.desc()))
            if _identity(json.loads(item.proposal)) == _identity(proposal)
            and (generation is None or item.key == _pending_key(
                kind, object_id, json.loads(item.proposal), generation))), None)
    if row is None or row.state == "superseded":
        connection.execute(insert(pending).values(source=source, key=key, kind=kind,
            proposal=_json(proposal), object_id=object_id, state="pending"))
        return 1
    if row.state == "pending" and _REVIEW_PROVENANCE.intersection(proposal):
        enriched = _json(proposal)
        if row.proposal != enriched:
            connection.execute(update(pending).where(pending.c.id == row.id).values(proposal=enriched))
    return int(row.state == "pending")


def _values(proposal):
    start = datetime.fromisoformat(proposal["start"])
    end = datetime.fromisoformat(proposal["end"])
    return dict(title=proposal["title"], timing_mask=0,
        event_start=stored(start), event_end=stored(end),
        busy_start=stored(start), busy_end=stored(end))


def _write(connection, proposal, target=None):
    values = _values(proposal)
    if target is None:
        event_id = connection.execute(insert(events).values(
            category_id=proposal["category_id"], cancelled=False, **values,
        )).inserted_primary_key[0]
        return {"kind": "event", "id": event_id}
    if target["kind"] == "event":
        connection.execute(update(events).where(_where(target)).values(
            category_id=proposal["category_id"], cancelled=False, **values))
    else:
        exists = connection.execute(select(exceptions).where(_where(target))).first()
        if exists:
            connection.execute(update(exceptions).where(_where(target)).values(**values))
        else:
            connection.execute(insert(exceptions).values(rule_key=target["rule"],
                original_day=date.fromisoformat(target["day"]), manual=False, **values))
    return target


def _owner_change(connection):
    return connection.scalar(select(changes.c.id).order_by(changes.c.id.desc()).limit(1)) or 0


def _owner_touched(connection, obj, target):
    for change in connection.execute(select(changes).where(changes.c.id > obj.owner_change)):
        for raw in (change.before_rows, change.after_rows):
            rows = json.loads(raw)
            if target["kind"] == "event":
                if any(row["id"] == target["id"] for row in rows.get("events", [])):
                    return True
            elif target["kind"] == "vacation":
                if any(row["day"] == target["day"] for row in rows.get("vacations", ())):
                    return True
            elif (any(row["key"] == target["rule"] for row in rows.get("recurrence_rules", [])) or
                  any(row["rule_key"] == target["rule"] and row["original_day"] == target["day"]
                      for row in rows.get("recurrence_exceptions", []))):
                return True
    return False


def _remember(connection, source, version, proposal, target):
    connection.execute(insert(objects).values(source=source, signature=_hash(proposal),
        proposal=_json(proposal), target=_json(target), snapshot=_snapshot(connection, target),
        version=version, owner_change=_owner_change(connection), tombstone=False))


def _transfer(old, new, clear_days, *, occurrence=False, lesson=False):
    if old["category_key"] != new["category_key"]:
        return False
    before, after = datetime.fromisoformat(old["start"]), datetime.fromisoformat(new["start"])
    if occurrence:
        return (lesson and before.isocalendar()[:2] == after.isocalendar()[:2] and
                (before.date() == after.date() or before.date().isoformat() in clear_days))
    if before.date() == after.date():
        return True
    return (abs((before.date() - after.date()).days) == 1 and
            before.date().isoformat() in clear_days and before.timetz() == after.timetz() and
            datetime.fromisoformat(old["end"]) - before == datetime.fromisoformat(new["end"]) - after)


def _candidate_is_duplicate(candidate, entries):
    start = candidate.start.replace(tzinfo=MOSCOW) if candidate.start is not None else None
    end = candidate.end.replace(tzinfo=MOSCOW) if candidate.end is not None else None
    matches = (
        entry for entry in entries if entry.category_key == candidate.category_key
        and (entry.ref.startswith("r:") if start is None else entry.timing.event.start == start)
        and (end is None or entry.timing.event.end == end)
    )
    return next(matches, None) is not None and next(matches, None) is None


def _layout_reviews(payload):
    if not payload.get("horizon_start"):
        return
    layouts = {item["month"]: item for item in payload["months"]}
    month = date.fromisoformat(payload["horizon_start"]).replace(day=1)
    last = date.fromisoformat(payload["horizon_end"])
    while month <= last:
        key = month.isoformat()[:7]
        layout = layouts.get(key, {})
        if layout.get("status") != "matched":
            yield {"date": key, "reason": layout.get("reason", "unknown_layout"),
                   "evidence": _hash(["layout", key, layout.get("reason")])}
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def _reconcile_vacations(connection, source, version, marked_days, clear_days, previous, report):
    linked = {json.loads(row.target)["day"]: row for row in previous
              if json.loads(row.target)["kind"] == "vacation"}
    for day, row in linked.items():
        target = json.loads(row.target)
        if row.tombstone:
            continue
        if _snapshot(connection, target) != row.snapshot or _owner_touched(connection, row, target):
            connection.execute(update(objects).where(objects.c.id == row.id).values(tombstone=True))
            if day in marked_days:
                report["conflicts"] += 1
                report["pending"] += _queue(connection, source, "review", {"date": day, "reason": "manual_vacation"})
        elif day in clear_days:
            report["pending"] += _queue(connection, source, "delete", {"date": day, "reason": "vacation_removed"},
                                        row.id, clear_days[day])
    for day in sorted(marked_days - linked.keys()):
        local = date.fromisoformat(day)
        if connection.scalar(select(vacations.c.day).where(vacations.c.day == local)) is None:
            connection.execute(insert(vacations).values(day=local))
            _remember(connection, source, version, {"date": day, "reason": "vacation_removed"},
                      {"kind": "vacation", "day": day})
            report["added"] += 1


def reconcile(connection, payload: dict, source: str, version: str, *, review_only: bool = False) -> dict:
    """Apply positive evidence, or queue isolated manual review; never commit."""
    report = dict(added=0, updated=0, pending=0, conflicts=0)
    categories, catalog = _catalog(connection)
    pending_before = connection.scalar(select(func.max(pending.c.id))) or 0
    lessons = {key.strip() for key in os.environ.get("SCHEDULE_PLANNER_LESSON_CATEGORIES", "").split(",") if key.strip()}
    if lessons - categories.keys():
        raise OwnerError("Проверьте категории переноса занятий в настройках планера.")
    proposals, clear_days, marked_days = {}, {}, set()
    regular_categories = None
    active_reviews = set()
    # A recognition-policy upgrade must not undo an explicit owner rejection.
    # Match the original native evidence AND its category/interval, not merely a
    # date or a category (which could suppress an unrelated later addition).
    dismissed_native = set()
    for row in connection.execute(select(pending.c.proposal).where(
        pending.c.source == source, pending.c.kind == "ocr_add", pending.c.state == "dismissed",
    )):
        review = json.loads(row.proposal)
        if review.get("reason") == "native_review_complete":
            dismissed_native.add(tuple(review.get(key) for key in
                ("evidence", "category_key", "start", "end")))

    def day_entries(day):
        nonlocal work_calendar
        if work_calendar is None:
            work_calendar = load_work_calendar()
        local = date.fromisoformat(day)
        window = Span(local_at(local), local_at(local + timedelta(days=1)))
        return [entry for entry in private_events(read_calendar(connection, window), window, work_calendar)
                if entry.timing.event.start.astimezone(MOSCOW).date() == local]

    work_calendar = None

    def queue_review(kind, proposal):
        active_reviews.add(_hash([kind, _identity(proposal)]))
        return _queue(connection, source, kind, proposal)

    for review in _layout_reviews(payload):
        report["pending"] += queue_review("review", review)
    for cell, candidates in recognize_changed_cells(connection, payload, source, catalog):
        if not candidates:
            clear_days[cell["date"]] = cell.get("render_fingerprint") or _hash(cell)
        day_schedule = None
        for candidate in candidates:
            if candidate.status == "vacation":
                marked_days.add(cell["date"])
                continue
            if candidate.status == "marker" and not candidate.blocking:
                continue
            if (candidate.category_key is not None and candidate.status != "recognized"
                    and candidate.reason in {"missing_time", "missing_or_ambiguous_time", "missing_duration",
                                             "ocr_partial", "ocr_complete", "native_review_complete"}):
                if day_schedule is None:
                    day_schedule = day_entries(cell["date"])
                if _candidate_is_duplicate(candidate, day_schedule):
                    continue
            if candidate.status != "recognized":
                review = dict(date=cell["date"], reason=candidate.reason, evidence=candidate.evidence_fingerprint)
                kind = "review"
                if candidate.start is not None:
                    review["start"] = candidate.start.replace(tzinfo=MOSCOW).isoformat()
                    review["time_source"] = candidate.origin
                if candidate.category_key:
                    category = categories[candidate.category_key]
                    review["title"] = category.name
                    if candidate.reason == "native_review_complete":
                        if regular_categories is None:
                            regular_categories = set(connection.scalars(select(routines.c.category_id).distinct()))
                        if category.id in regular_categories:
                            review["reason"] = "regular_requires_edit"
                    if review["reason"] in ("ocr_complete", "native_review_complete"):
                        defaults = next(item for item in catalog if item["key"] == category.slug)
                        review.update(category_id=category.id, category_key=category.slug,
                            end=candidate.end.replace(tzinfo=MOSCOW).isoformat(),
                            before=0, after=0,
                            defaults=_defaults(defaults))
                        if candidate.duration_source:
                            review["duration_source"] = candidate.duration_source
                        # Preserve the approval contract used by the already deployed bot and Mini App.
                        kind = "ocr_add"
                report["pending"] += queue_review(kind, review)
                continue
            category = categories[candidate.category_key]
            proposal = dict(category_id=category.id, category_key=category.slug,
                title=category.name, start=candidate.start.replace(tzinfo=MOSCOW).isoformat(),
                end=candidate.end.replace(tzinfo=MOSCOW).isoformat(),
                before=0, after=0)
            if (candidate.evidence_fingerprint, category.slug, proposal["start"],
                    proposal["end"]) in dismissed_native:
                continue
            proposals[_hash(proposal)] = proposal
    if review_only:
        for proposal in proposals.values():
            proposal.update(reason="manual_import", defaults=_defaults(next(
                item for item in catalog if item["key"] == proposal["category_key"])))
            report["pending"] += queue_review("import_add", proposal)
        for day in sorted(marked_days):
            report["pending"] += queue_review("review", {
                "date": day, "reason": "travel_or_vacation"})
        connection.execute(update(pending).where(
            pending.c.source == source, pending.c.state == "pending",
            pending.c.id.not_in([row.id for row in connection.execute(select(pending).where(
                pending.c.source == source)) if _hash([row.kind, _identity(json.loads(row.proposal))]) in active_reviews])
        ).values(state="superseded"))
        report["new_pending"] = connection.scalar(select(func.count()).select_from(pending).where(
            pending.c.id > pending_before, pending.c.source == source))
        return report
    for row in connection.execute(select(pending).where(
        pending.c.source == source, pending.c.state == "pending", pending.c.kind == "add",
    )).all():
        if _hash(_identity(json.loads(row.proposal))) not in {_hash(_identity(item)) for item in proposals.values()}:
            connection.execute(update(pending).where(pending.c.id == row.id).values(state="superseded"))
    for row in connection.execute(select(pending).where(
        pending.c.source == source, pending.c.state == "pending", pending.c.kind == "delete",
    )).all():
        proposal = json.loads(row.proposal)
        day = proposal["date"] if "date" in proposal else datetime.fromisoformat(proposal["start"]).date().isoformat()
        expected = _hash(["delete", row.object_id, proposal, clear_days.get(day)])
        if day not in clear_days or row.key != expected:
            connection.execute(update(pending).where(pending.c.id == row.id).values(state="superseded"))
    for row in connection.execute(select(pending).where(
        pending.c.source == source, pending.c.state == "pending", pending.c.kind.in_(("review", "ocr_add")),
    )).all():
        proposal = json.loads(row.proposal)
        if "evidence" in proposal and _hash([row.kind, _identity(proposal)]) not in active_reviews:
            connection.execute(update(pending).where(pending.c.id == row.id).values(state="superseded"))
    previous = connection.execute(select(objects).where(objects.c.source == source)).all()
    _reconcile_vacations(connection, source, version, marked_days, clear_days, previous, report)
    previous = [row for row in previous if json.loads(row.target)["kind"] != "vacation"]
    by_signature = {_hash(_identity(json.loads(row.proposal))): row for row in previous}
    # Detect owner edits even on an otherwise unchanged import. Tombstones survive undo.
    guarded = set()
    for row in previous:
        target = json.loads(row.target)
        if (row.tombstone or _snapshot(connection, target) != row.snapshot or
                _owner_override(connection, target) or _owner_touched(connection, row, target)):
            guarded.add(row.id)
            if not row.tombstone:
                connection.execute(update(objects).where(objects.c.id == row.id).values(tombstone=True))
    proposal_identities = {_hash(_identity(item)) for item in proposals.values()}
    unmatched = [row for row in previous if _hash(_identity(json.loads(row.proposal))) not in proposal_identities]
    new = {key: value for key, value in proposals.items() if _hash(_identity(value)) not in by_signature}
    occurrences = []
    if proposals:
        starts = [datetime.fromisoformat(item["start"]) for item in proposals.values()]
        ends = [datetime.fromisoformat(item["end"]) for item in proposals.values()]
        window = Span(min(starts) - timedelta(days=7), max(ends) + timedelta(days=7))
        occurrences = list(private_events(read_calendar(connection, window), window, load_work_calendar()))
    consumed = set()
    for signature, proposal in proposals.items():
        row = by_signature.get(_hash(_identity(proposal)))
        if row is None:
            matches = [old for old in unmatched if old.id not in consumed and
                       not json.loads(old.target).get("ocr") and
                       _transfer(json.loads(old.proposal), proposal, clear_days,
                                 occurrence=json.loads(old.target)["kind"] == "occurrence",
                                 lesson=proposal["category_key"] in lessons)]
            alternatives = [item for item in new.values() if item["category_key"] == proposal["category_key"]]
            # A unique disappeared and appeared entry is a transfer, not a new identity.
            if len(matches) == len(alternatives) == 1:
                row = matches[0]
        if row is not None:
            consumed.add(row.id)
            connection.execute(update(pending).where(
                pending.c.object_id == row.id, pending.c.kind == "delete",
                pending.c.state == "pending",
            ).values(state="superseded"))
            if row.id in guarded:
                report["conflicts"] += 1
                report["pending"] += _queue(connection, source, "conflict", proposal, row.id)
                continue
            if _identity(json.loads(row.proposal)) != _identity(proposal):
                target = _write(connection, proposal, json.loads(row.target))
                connection.execute(update(objects).where(objects.c.id == row.id).values(
                    signature=signature, proposal=_json(proposal), snapshot=_snapshot(connection, target), version=version))
                report["updated"] += 1
            continue
        if any(json.loads(old.proposal)["category_key"] == proposal["category_key"] for old in unmatched):
            is_occurrence = any(json.loads(old.target)["kind"] == "occurrence" and
                json.loads(old.proposal)["category_key"] == proposal["category_key"] for old in unmatched)
            report["pending"] += _queue(connection, source, "review" if is_occurrence else "add", proposal)
            continue
        day = datetime.fromisoformat(proposal["start"]).astimezone(MOSCOW).date()
        manual_occurrence = connection.execute(select(exceptions).join(
            routines, routines.c.key == exceptions.c.rule_key,
        ).where(exceptions.c.original_day == day, exceptions.c.manual.is_(True),
                routines.c.category_id == proposal["category_id"])).first()
        if manual_occurrence:
            report["conflicts"] += 1
            report["pending"] += _queue(connection, source, "review", proposal)
            continue
        cancelled = connection.execute(select(events.c.id).where(
            events.c.category_id == proposal["category_id"], events.c.cancelled.is_(True),
            events.c.event_start == stored(datetime.fromisoformat(proposal["start"])),
            events.c.event_end == stored(datetime.fromisoformat(proposal["end"])),
        )).first()
        if cancelled:
            report["conflicts"] += 1
            report["pending"] += _queue(connection, source, "review", proposal)
            continue
        same_day_manual = [entry for entry in occurrences if not entry.ref.startswith("r:") and
            entry.category_key == proposal["category_key"] and
            entry.timing.event.start.astimezone(MOSCOW).date() == day]
        if same_day_manual:
            exact = any(entry.timing.event.start == datetime.fromisoformat(proposal["start"]) and
                        entry.timing.event.end == datetime.fromisoformat(proposal["end"])
                        for entry in same_day_manual)
            if not exact:
                report["pending"] += _queue(connection, source, "add", proposal)
            continue
        matching = [entry for entry in occurrences if entry.ref.startswith("r:") and entry.category_key == proposal["category_key"] and
                    entry.timing.event.start == datetime.fromisoformat(proposal["start"]) and
                    entry.timing.event.end == datetime.fromisoformat(proposal["end"])]
        if len(matching) == 1:
            _, rule, day = matching[0].ref.split(":")
            target = dict(kind="occurrence", rule=rule, day=day)
            if _owner_override(connection, target):
                report["conflicts"] += 1
                report["pending"] += _queue(connection, source, "review", proposal)
                continue
        elif matching:
            report["pending"] += _queue(connection, source, "review", proposal)
            continue
        else:
            weekly = [entry for entry in occurrences if entry.ref.startswith("r:") and
                entry.category_key == proposal["category_key"] and
                entry.timing.event.start.astimezone(MOSCOW).isocalendar()[:2] == day.isocalendar()[:2]]
            if weekly:
                original_days = [entry.ref.split(":")[2] for entry in weekly]
                if (proposal["category_key"] in lessons and len(weekly) == 1 and
                        original_days[0] in clear_days and
                        sum(item["category_key"] == proposal["category_key"] and
                            datetime.fromisoformat(item["start"]).date().isocalendar()[:2] == day.isocalendar()[:2]
                            for item in proposals.values()) == 1):
                    _, rule, original = weekly[0].ref.split(":")
                    target = dict(kind="occurrence", rule=rule, day=original)
                    if _owner_override(connection, target):
                        report["pending"] += _queue(connection, source, "review", proposal)
                        continue
                    _write(connection, proposal, target)
                    _remember(connection, source, version, proposal, target)
                    report["updated"] += 1
                else:
                    report["pending"] += _queue(connection, source, "review", proposal)
                continue
            if connection.execute(select(routines.c.key).where(
                routines.c.category_id == proposal["category_id"],
            ).limit(1)).first():
                report["pending"] += _queue(connection, source, "review", proposal)
                continue
            target = _write(connection, proposal)
            report["added"] += 1
        _remember(connection, source, version, proposal, target)
    for row in unmatched:
        if row.id in consumed:
            continue
        proposal = json.loads(row.proposal)
        day = datetime.fromisoformat(proposal["start"]).astimezone(MOSCOW).date().isoformat()
        if (day in clear_days and row.id not in guarded and
                json.loads(row.target)["kind"] == "event" and not json.loads(row.target).get("ocr")):
            report["pending"] += _queue(connection, source, "delete", proposal, row.id, clear_days[day])
    report["new_pending"] = connection.scalar(select(func.count()).select_from(pending).where(
        pending.c.source == source, pending.c.id > pending_before, pending.c.state == "pending",
    ))
    return report


def list_pending(database, page: int = 0) -> str:
    if type(page) is not int or page < 0:
        raise OwnerError("Укажите неотрицательный номер страницы.")
    engine = create_db_engine(Path(database))
    try:
        with engine.connect() as connection:
            rows = connection.execute(select(pending).where(pending.c.state == "pending")
                .order_by(pending.c.id).offset(page * 10).limit(10)).all()
            if not rows:
                return "Нет ожидающих предложений."
            lines = [f"Предложения, страница {page + 1}:"]
            for row in rows:
                proposal = json.loads(row.proposal)
                labels = {"delete": "подтвердить удаление", "conflict": "конфликт ручного изменения",
                          "review": "требуется уточнение", "add": "подтвердить новое событие",
                          "ocr_add": "проверить распознанное событие и подтвердить",
                          "import_add": "проверить импортированное событие и подтвердить"}
                reasons = {
                    "ocr_complete": "проверьте распознанное время; требуется approve",
                    "native_review_complete": "проверьте время и метку в Goodnotes; для добавления требуется approve",
                    "regular_requires_edit": "изменение регулярного события уточните вручную",
                    "manual_import": "проверьте время; требуется approve; Drive не изменён",
                    "ocr_partial": "распознана только часть события; уточните время в планере",
                    "ocr_uncertain": "изображение требует проверки; расписание сохранено",
                    "ocr_unavailable": "локальное распознавание недоступно; расписание сохранено",
                    "ocr_deferred": "изображение ожидает локального распознавания; расписание сохранено",
                    "travel_or_vacation": "уточните дату и время отъезда и возвращения; поездка ещё не опубликована (/trip)",
                    "unknown_layout": "нет проверенной месячной страницы; расписание сохранено",
                    "duplicate_month": "две страницы на месяц; выберите правильную в планере и повторите импорт",
                    "manual_vacation": "сохранено ручное изменение отпуска",
                    "vacation_removed": "отметка отпуска исчезла; подтвердите восстановление работы",
                    "missing_travel_buffer": "проверьте время события",
                    "missing_duration": "укажите время окончания",
                    "missing_time": "для дополнительного события укажите фактическое время",
                    "missing_or_ambiguous_time": "укажите точное время события в планере или через /add",
                    "unknown_or_ambiguous_category": "проверьте время события",
                    "unsupported_instruction": "перенос/отмену/повторение задайте вручную",
                }
                label = reasons.get(proposal.get("reason"), labels[row.kind])
                context = proposal.get("title", "")
                when = proposal.get("start", proposal.get("date", ""))
                lines.append(f"{row.id}: {when}{' · ' + context if context else ''} — {label}")
            return "\n".join(lines)
    finally:
        engine.dispose()


def resolve_pending(database, id: int, decision: str, *, expected_key: str | None = None,
                    correction=None) -> str:
    if type(id) is not int or id <= 0 or decision not in ("dismiss", "approve", "delete", "approve deletion", "approve_deletion"):
        raise OwnerError("Укажите идентификатор и решение: dismiss, approve или delete.")
    engine = create_db_engine(Path(database))
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            row = connection.execute(select(pending).where(pending.c.id == id, pending.c.state == "pending")).one_or_none()
            if row is None:
                raise OwnerError("Предложение уже обработано или не найдено.")
            if expected_key is not None and row.key != expected_key:
                raise OwnerError("Предложение устарело; откройте карточку заново.")
            kind = row.kind
            corrected = None
            if correction is not None:
                if decision != "approve" or expected_key is None:
                    raise OwnerError("Исправление требует отдельного подтверждения.")
                corrected = correction(connection, row)
                kind = "import_add"
            if decision == "dismiss":
                connection.execute(update(pending).where(pending.c.id == id).values(state="dismissed"))
                connection.commit()
                return "Предложение отклонено."
            if kind in ("add", "ocr_add", "import_add") and decision == "approve":
                proposal = corrected if corrected is not None else json.loads(row.proposal)
                if corrected is not None and (target := proposal.pop("occurrence", None)) is not None:
                    proposal.pop("occurrence_snapshot")
                    unchanged = proposal.pop("occurrence_unchanged")
                    if not unchanged:
                        connection.execute(insert(exceptions).values(
                            rule_key=target["rule"], original_day=date.fromisoformat(target["day"]),
                            manual=True, **_values(proposal),
                        ))
                    connection.execute(update(pending).where(pending.c.id == id).values(state="approved"))
                    connection.commit()
                    return ("Событие уже в календаре." if unchanged else
                            "Время этого вхождения обновлено. Серия не изменена.")
                neutral = corrected is not None and proposal["category_key"] is None
                if neutral:
                    category = ensure_default_category(connection)
                    if not category.blocking:
                        raise OwnerError("Не удалось сохранить событие как занятое время.")
                    proposal.update(category_id=category.id, category_key=category.slug)
                else:
                    categories, catalog = _catalog(connection)
                    category = categories.get(proposal["category_key"])
                    if (category is None or category.id != proposal["category_id"] or
                            (category.name != proposal["title"] and corrected is None)):
                        raise OwnerError("Категория изменена; повторите импорт перед подтверждением.")
                    if kind in ("ocr_add", "import_add"):
                        defaults = next(item for item in catalog if item["key"] == category.slug)
                        if not _defaults_match(proposal, defaults):
                            raise OwnerError("Категория изменена; повторите импорт перед подтверждением.")
                        # Reviewed imports never change a recurrence or override an owner decision.
                        if connection.execute(select(routines.c.key).where(
                                routines.c.category_id == category.id).limit(1)).first():
                            raise OwnerError("У категории есть регулярное событие; уточните изменение вручную.")
                        midnight = datetime.fromisoformat(proposal["start"]).replace(
                            hour=0, minute=0, second=0, microsecond=0)
                        if connection.execute(select(events.c.id).where(
                                events.c.category_id == category.id,
                                events.c.event_start >= stored(midnight),
                                events.c.event_start < stored(midnight + timedelta(days=1))).limit(1)).first():
                            raise OwnerError("На эту дату уже есть событие категории; уточните вручную.")
                for obj in connection.execute(select(objects).where(objects.c.source == row.source)):
                    prior = json.loads(obj.proposal)
                    if (prior.get("category_key") == proposal["category_key"]
                            and (not neutral or prior.get("title", "").casefold() == proposal["title"].casefold())):
                        target = json.loads(obj.target)
                        if (obj.tombstone or _owner_touched(connection, obj, target) or
                                _snapshot(connection, target) != obj.snapshot):
                            raise OwnerError("Обнаружено ручное изменение; уточните событие вручную.")
                start = datetime.fromisoformat(proposal["start"])
                end = datetime.fromisoformat(proposal["end"])
                window = Span(start - timedelta(days=1), end + timedelta(days=1))
                if any(entry.category_key == proposal["category_key"]
                       and (not neutral or (entry.title or "").casefold() == proposal["title"].casefold())
                       and entry.timing.event.start == start and entry.timing.event.end == end
                       for entry in private_events(read_calendar(connection, window), window, load_work_calendar())):
                    raise OwnerError("Такое событие уже есть; отклоните предложение.")
                target = _write(connection, proposal)
                if kind in ("ocr_add", "import_add"):
                    if kind == "ocr_add" or corrected is not None:
                        target["ocr"] = True
                    proposal = {key: value for key, value in proposal.items()
                                if key not in ("date", "reason", "evidence", "defaults")
                                and key not in _REVIEW_PROVENANCE}
                _remember(connection, row.source, "owner-approved", proposal, target)
                connection.execute(update(pending).where(pending.c.id == id).values(state="approved"))
                connection.commit()
                return "Новое событие подтверждено."
            if row.object_id is None:
                raise OwnerError("Недостаточно данных: уточните событие вручную.")
            obj = connection.execute(select(objects).where(objects.c.id == row.object_id)).one_or_none()
            if obj is None:
                raise OwnerError("Предложение устарело; обновите календарь.")
            target = json.loads(obj.target)
            if (obj.tombstone or obj.snapshot != _snapshot(connection, target) or
                    _owner_override(connection, target) or _owner_touched(connection, obj, target)):
                raise OwnerError("Событие изменено вручную; предложение нельзя применить автоматически.")
            if row.proposal != obj.proposal:
                raise OwnerError("Предложение устарело; обновите календарь.")
            if row.kind == "delete":
                if decision not in ("delete", "approve deletion", "approve_deletion"):
                    raise OwnerError("Удаление требует явного решения delete.")
                if target["kind"] == "event":
                    connection.execute(update(events).where(_where(target)).values(cancelled=True))
                elif target["kind"] == "vacation":
                    connection.execute(vacations.delete().where(vacations.c.day == date.fromisoformat(target["day"])))
                else:
                    raise OwnerError("Пропажа отметки не отменяет регулярное событие.")
                connection.execute(update(objects).where(objects.c.id == obj.id).values(tombstone=True))
            elif decision == "approve" and row.kind != "conflict":
                proposal = json.loads(row.proposal)
                _write(connection, proposal, target)
                connection.execute(update(objects).where(objects.c.id == obj.id).values(snapshot=_snapshot(connection, target)))
            else:
                raise OwnerError("Ручной конфликт нельзя перезаписать; измените событие вручную.")
            connection.execute(update(pending).where(pending.c.id == id).values(state="approved"))
            connection.commit()
            return "Предложение применено."
    finally:
        engine.dispose()
