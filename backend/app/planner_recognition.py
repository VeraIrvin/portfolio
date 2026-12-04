"""Deterministic, private local evidence recognition; never publishes events.

Catalog evidence may additionally contain ``sticker_fingerprints`` and
``text_aliases``. Fingerprints must be approved locally, not inferred from a
picture's appearance. Missing visibility evidence always stays pending.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict


class Candidate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["recognized", "vacation", "marker", "pending"]
    category_key: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    duration_minutes: int | None = None
    duration_source: Literal["pdf", "category"] | None = None
    buffer_before_minutes: int = 0
    buffer_after_minutes: int = 0
    blocking: bool = False
    reason: str
    evidence_fingerprint: str
    origin: Literal["native", "ocr"] = "native"


_HOUR = r"[01]?\d|2[0-3]"
_CLOCK = rf"(?:0?[1-9]|1[0-2])(?::[0-5]\d)?\s*[ap]m|(?:{_HOUR})[:.][0-5]\d"
_TIMES = re.compile(
    rf"(?<!\w)(?P<start>(?:в\s+)?(?:{_CLOCK})|в\s+(?:{_HOUR})(?![:.]))"
    rf"(?:\s*[-–—]\s*(?P<end>{_CLOCK}))?(?!\w)", re.I,
)
_INSTRUCTIONS = re.compile(r"\b(cancel(?:led|ed)?|move[ds]?|delete[ds]?|remove[ds]?|ignore|reschedul\w*|every|repeat\w*|отмен\w*|перен\w*|удал\w*|кажд\w*)\b", re.I)
_VACATION_MARKERS = frozenset({"vacation", "отпуск"})
_SPECIAL = re.compile(r"\b(vacation|holiday|travel|trip|flight|отпуск\w*|каникул\w*|поездк\w*|перел[её]т\w*)\b", re.I)


def _get(value, name, default=None):
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def _normal(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip(" ,;:-–—")


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _clock(value):
    value = "".join(value.lower().removeprefix("в").split()).replace(".", ":")
    if value.endswith(("am", "pm")):
        period, value = value[-2:], value[:-2]
        hour, _, minute = value.partition(":")
        return time(int(hour) % 12 + (12 if period == "pm" else 0), int(minute or 0))
    hour, _, minute = value.partition(":")
    return time(int(hour), int(minute or 0))

def _entry_lines(lines, aliases=()):
    """Pair a lone clock with a label; never absorb a separate vacation marker."""
    entries = []
    index = 0
    while index < len(lines):
        text = lines[index]
        if (_TIMES.fullmatch(text.strip()) and index + 1 < len(lines)
                and not _TIMES.search(lines[index + 1]) and _normal(lines[index + 1]) not in _VACATION_MARKERS):
            label = index + 1
            wrapped = label + 1
            if (aliases and wrapped < len(lines) and not _TIMES.search(lines[wrapped])
                    and _normal(lines[label]) not in aliases
                    and _normal(" ".join(lines[label:wrapped + 1])) in aliases):
                text += " " + " ".join(lines[label:wrapped + 1])
                index = wrapped
            else:
                text += " " + lines[label]
                index = label
        elif (_normal(text) not in _VACATION_MARKERS and not _TIMES.search(text)
              and index + 1 < len(lines) and _TIMES.fullmatch(lines[index + 1].strip())):
            index += 1
            text += " " + lines[index]
        entries.extend(part.strip() for part in text.split(";") if part.strip())
        index += 1
    return entries



def sanitize_ocr(lines: list[str]) -> dict:
    """Reduce ephemeral OCR to opaque labels and strictly parsed clock atoms."""
    entries = []
    # A separate cancellation/instruction line must not leave a positive sibling.
    # An exact day marker is not a travel instruction for adjacent appointments.
    lines = [line for line in lines if _normal(line) not in _VACATION_MARKERS]
    if any(_INSTRUCTIONS.search(line) or _SPECIAL.search(line) for line in lines):
        return {"status": "read", "entries": []}
    for line in _entry_lines(lines):
        times = list(_TIMES.finditer(line))
        if len(times) > 1:
            continue
        match = times[0] if times else None
        label = _normal(line[:match.start()] + " " + line[match.end():] if match else line)
        if label or match:
            entries.append(dict(label_hash=_fingerprint(label),
                                start=_clock(match["start"]).isoformat(timespec="minutes") if match else None,
                                end=_clock(match["end"]).isoformat(timespec="minutes")
                                if match and match["end"] else None))
    return {"status": "read", "entries": entries}


def _recognize_ocr(cell, catalog):
    evidence = _fingerprint(cell)
    reason = {"unavailable": "ocr_unavailable", "deferred": "ocr_deferred"}.get(
        cell.get("ocr", {}).get("status"), "ocr_uncertain")
    review = Candidate(status="pending", origin="ocr", reason=reason,
                       evidence_fingerprint=evidence)
    ocr = cell.get("ocr", {})
    if ocr.get("status") != "read":
        return [review]
    labels = {}
    for category in catalog:
        config = _get(category, "evidence", {}) or {}
        aliases = [_get(category, "name", ""), _get(category, "key", ""),
                   *(_get(category, "aliases", ()) or ()), *config.get("text_aliases", [])]
        for label in {_normal(item) for item in aliases if item} - {""}:
            labels.setdefault(_fingerprint(label), []).append(category)
    results = []
    for index, entry in enumerate(ocr.get("entries", ())):
        matches = labels.get(entry.get("label_hash"), ())
        identity = _fingerprint([evidence, index])
        if len(matches) != 1:
            start = entry.get("start")
            if start:
                results.append(review.model_copy(update={
                    "reason": "unknown_or_ambiguous_category",
                    "start": datetime.combine(date.fromisoformat(cell["date"]), time.fromisoformat(start)),
                    "evidence_fingerprint": identity,
                }))
            else:
                results.append(review.model_copy(update={"evidence_fingerprint": identity}))
            continue
        category = matches[0]
        # Reuse the native deterministic parser, never an OCR-specific clock grammar.
        text = _get(category, "key")
        if entry.get("start"):
            text += " " + entry["start"]
            if entry.get("end"):
                text += "-" + entry["end"]
        synthetic = dict(date=cell["date"], bbox=[0, 0, 0, 0], graphics=[],
                         spans=[dict(text=text, bbox=[10, 20, 100, 30], visible=True)])
        candidate, = _recognize_native(synthetic, catalog)
        results.append(candidate.model_copy(update={
            "status": "pending", "origin": "ocr", "reason": "ocr_complete"
            if candidate.status == "recognized" else "ocr_partial",
            "category_key": _get(category, "key"),
            "evidence_fingerprint": identity,
        }))
    return results or [review]


def _lines(cell):
    """Group fragments by baseline, not PDF serialization or block order."""
    rows = []
    day = str(date.fromisoformat(cell["date"]).day)
    corner = cell.get("bbox", [0, 0, 0, 0])
    for span in sorted(cell.get("spans", []), key=lambda s: (s["bbox"][1], s["bbox"][0])):
        text, box = span["text"].strip(), span["bbox"]
        if not text:
            continue
        if text == day and box[0] <= corner[0] + 6 and box[1] <= corner[1] + 5:
            continue
        center = (box[1] + box[3]) / 2
        for row in rows:
            if abs(row[0] - center) <= min(3, (box[3] - box[1]) * .3):
                row[1].append(span)
                break
        else:
            rows.append((center, [span]))
    return [sorted(row[1], key=lambda s: s["bbox"][0]) for row in rows]


def _join_fragments(row):
    text = row[0]["text"]
    for previous, current in zip(row, row[1:]):
        gap = current["bbox"][0] - previous["bbox"][2]
        height = min(previous["bbox"][3] - previous["bbox"][1],
                     current["bbox"][3] - current["bbox"][1])
        separator = "" if gap <= height * .12 else " "
        text += separator + current["text"]
    return text.strip()


def recognize(cell: dict, categories: Iterable) -> list[Candidate]:
    """Preserve native evidence and its safety vetoes; OCR is review-only."""
    catalog = list(categories)
    native = _recognize_native(cell, catalog)
    if cell.get("vacation_sticker"):
        native.insert(0, Candidate(status="vacation", reason="vacation_marker",
                                   evidence_fingerprint=_fingerprint([cell["date"], "vacation_sticker"])))
    appointments = [item for item in native if item.status != "vacation"]
    if any(item.status in ("recognized", "marker")
           or item.start is not None or item.reason in (
               "unsafe_text", "unsupported_instruction", "travel_or_vacation", "unresolved_native_note")
           for item in appointments):
        return native
    if cell.get("ocr") is not None:
        if any(_INSTRUCTIONS.search(text) or _SPECIAL.search(text)
               for text in map(_join_fragments, _lines(cell))
               if _normal(text) not in _VACATION_MARKERS):
            return native
        ocr = _recognize_ocr(cell, catalog)
        if (any(item.reason == "ocr_complete" or item.start for item in ocr)
                or not any(item.category_key for item in appointments)):
            return [item for item in native if item.status == "vacation"] + ocr
    return native


def _recognize_native(cell: dict, catalog: list) -> list[Candidate]:
    """Recognize visible native evidence using deterministic catalog policy."""
    labels = {}
    for category in catalog:
        config = _get(category, "evidence", {}) or {}
        aliases = [_get(category, "name", ""), _get(category, "key", ""),
                   *(_get(category, "aliases", ()) or ()), *config.get("text_aliases", [])]
        for alias in {_normal(item) for item in aliases if item} - {""}:
            labels.setdefault(alias, []).append(category)
    identity = _fingerprint(cell)

    def pending(reason, evidence=identity, **details):
        return Candidate(status="pending", reason=reason, evidence_fingerprint=evidence, **details)

    rows = _lines(cell)
    graphics = cell.get("graphics", [])
    if not rows and not graphics:
        return []
    if any(s.get("visible") is not True or s.get("struck", False)
           for row in rows for s in row):
        return [pending("unsafe_text")]
    # Unknown raster marks may be ignored only when spatially separate from all
    # native text. Never interpret their contents or relax vector/annotation risk.
    # Keep review entry grouping/evidence stable for previously dismissed reviews.
    review_only = False
    harmless_rasters = bool(graphics)
    sticker_categories = []
    for graphic in graphics:
        matches = [category for category in catalog
                   if graphic.get("kind") != "annotation" and graphic.get("fingerprint")
                   in (_get(category, "evidence", {}) or {}).get("sticker_fingerprints", [])]
        box = graphic.get("bbox")
        overlaps_text = box is not None and any(
            box[0] < span["bbox"][2] and box[2] > span["bbox"][0]
            and box[1] < span["bbox"][3] and box[3] > span["bbox"][1]
            for row in rows for span in row)
        if graphic.get("kind") == "fill-image" and overlaps_text:
            review_only = True
            harmless_rasters = False
        if len(matches) == 1:
            sticker_categories.append(matches[0])
        else:
            review_only = True
            if (matches or graphic.get("kind") != "fill-image" or box is None
                    or overlaps_text):
                harmless_rasters = False
    lines = [_join_fragments(row) for row in rows]
    if review_only and any(_INSTRUCTIONS.search(line) for line in lines):
        return [pending("unsupported_instruction")]
    entries = _entry_lines(lines, aliases=labels)
    results = []
    for position, text in enumerate(entries):
        evidence = _fingerprint([identity, position, text])
        if _INSTRUCTIONS.search(text):
            results.append(pending("unsupported_instruction", evidence))
            continue
        if _normal(text) in _VACATION_MARKERS:
            results.append(Candidate(status="vacation", reason="vacation_marker", evidence_fingerprint=evidence))
            continue
        if _SPECIAL.search(text):
            results.append(pending("travel_or_vacation", evidence))
            continue
        times = list(_TIMES.finditer(text))
        if not times:
            matching = labels.get(_normal(text), ())
            if (not review_only and len(matching) == 1 and not _get(matching[0], "blocking", True)
                    and not sticker_categories):
                results.append(Candidate(status="marker", category_key=_get(matching[0], "key"),
                                         reason="informational", evidence_fingerprint=evidence))
                continue
            if len(matching) == 1:
                results.append(pending("missing_or_ambiguous_time", evidence, category_key=_get(matching[0], "key")))
                continue
            if re.fullmatch(r"[^\W\d_]+(?:[ '-]+[^\W\d_]+)*", text, re.UNICODE):
                results.append(pending("unresolved_native_note", evidence))
                continue
        if len(times) != 1:
            results.append(pending("missing_or_ambiguous_time", evidence))
            continue
        match = times[0]
        label = _normal(text[:match.start()] + " " + text[match.end():])
        matches = labels.get(label, ())
        if not review_only and not label and len(entries) == 1 and len(sticker_categories) == 1:
            matches = sticker_categories
        if len(matches) != 1:
            results.append(pending("unknown_or_ambiguous_category", evidence,
                                   start=datetime.combine(date.fromisoformat(cell["date"]), _clock(match["start"]))))
            continue
        category = matches[0]
        if sticker_categories and any(_get(item, "key") != _get(category, "key") for item in sticker_categories):
            results.append(pending("conflicting_evidence", evidence))
            continue
        start = datetime.combine(date.fromisoformat(cell["date"]), _clock(match["start"]))
        duration = _get(category, "duration")
        if match["end"]:
            end = datetime.combine(start.date(), _clock(match["end"]))
            duration = int((end - start).total_seconds() // 60)
        elif isinstance(duration, int) and not isinstance(duration, bool) and duration > 0:
            end = start + timedelta(minutes=duration)
        else:
            results.append(pending("missing_duration", evidence, category_key=_get(category, "key"), start=start))
            continue
        before, after = _get(category, "before", 0), _get(category, "after", 0)
        if before is None or after is None:
            if _get(category, "blocking", True):
                results.append(pending("missing_travel_buffer", evidence, category_key=_get(category, "key"), start=start))
                continue
            before, after = before or 0, after or 0
        if (duration <= 0 or end.date() != start.date()
                or not isinstance(before, int) or not isinstance(after, int)
                or before < 0 or after < 0):
            results.append(pending("unsupported_timing", evidence))
            continue
        needs_review = review_only and not harmless_rasters
        results.append(Candidate(status="pending" if needs_review else "recognized", category_key=_get(category, "key"),
                                 start=start, end=end, duration_minutes=duration,
                                 duration_source="pdf" if match["end"] else "category",
                                 buffer_before_minutes=before, buffer_after_minutes=after,
                                 blocking=_get(category, "blocking", True),
                                 reason="native_review_complete" if needs_review else "catalog_match",
                                 evidence_fingerprint=evidence))
    if review_only and not entries:
        results.append(pending("unknown_graphics"))
    elif not entries and len(sticker_categories) == 1:
        category = sticker_categories[0]
        results.append(Candidate(status="marker", category_key=_get(category, "key"),
                                 blocking=_get(category, "blocking", True), reason="missing_time",
                                 evidence_fingerprint=identity))
    elif graphics and not entries:
        results.append(pending("missing_time"))
    return results
