"""Private, local monthly-template evidence extraction; never event recognition.

All results remain pending: text alone cannot establish visible event semantics.
``cells`` contains only inclusive-horizon dates, with ISO ``date``, ``month``
(YYYY-MM), zero-based ``page``, PDF-point ``bbox``, compact ``spans`` (each
``text`` and ``bbox``), and SHA256 ``text_fingerprint`` / ``render_fingerprint``.
Text and coordinates are PRIVATE worker data, never public API or log data.
"""

import calendar
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path

import pymupdf

from app.pdf_limits import pdf_max_bytes
from app.planner_ocr import CellOCR, ocr_cell_key, reusable_ocr

MAX_PAGES = 1000
MAX_PAGE_POINTS = 2000
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_CELL_TEXT = 8192
WEEKDAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
MONTHS = tuple(calendar.month_name[i].upper() for i in range(1, 13))

# Only the standalone, owner-identified Goodnotes artwork, not a document hash.
# Match decoded pixels independently of the PDF version, placement or date.
_VACATION_ARTWORK = (1500, 313, "1225d44c5b968f5fa00458c84681bb8125e0f4087125252de3248c7471a530f9",
                     "e7772d93e5f4a051f570f3cb6d861b378327ea79a9dd7b07e471bdd46f52ecd7")


def _vacation_artwork_rects(page):
    width, height, digest, mask_digest = _VACATION_ARTWORK
    rects = set()
    checked = set()
    for xref, mask, w, h, *_ in page.get_images():
        if (w, h) != (width, height) or xref in checked:
            continue
        checked.add(xref)
        pixmap = pymupdf.Pixmap(page.parent, xref)
        if hashlib.sha256(pixmap.samples_mv).hexdigest() != digest:
            continue
        actual_mask = hashlib.sha256(page.parent.xref_stream(mask) or b"").hexdigest() if mask else None
        if actual_mask != mask_digest:
            continue
        rects.update(tuple(box) for box in page.get_image_rects(xref))
    return rects


class ParserFailure(Exception):
    """Neutral validation failure, containing neither input text nor paths."""


def _fail():
    raise ParserFailure("Planner PDF could not be safely analyzed")


def _clusters(values):
    groups = []
    for value in sorted(values):
        if groups and value - groups[-1][-1] < 1.5:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(group) / len(group) for group in groups]


def _bbox(rect):
    return [round(v, 3) for v in rect]


def _grid(page, headings):
    """Require seven enclosed columns and six aligned WEEK rows."""
    vertical, horizontal = [], []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] != "l":
                continue
            a, b = item[1:3]
            if abs(a.x - b.x) < .5 and abs(a.y - b.y) > page.rect.height * .08:
                vertical.append(a.x)
            if (abs(a.y - b.y) < .5 and abs(a.x - b.x) > page.rect.width * .08
                    and any(min(a.x, b.x) < (word[0] + word[2]) / 2 < max(a.x, b.x)
                            for word in headings)):
                horizontal.append(a.y)
    xs = _clusters(vertical)
    columns = []
    for heading in headings:
        center = (heading[0] + heading[2]) / 2
        left = [x for x in xs if x < center]
        right = [x for x in xs if x > center]
        if not left or not right:
            return None
        columns.append((max(left), min(right)))
    if len(set(columns)) != 7 or any(b - a < page.rect.width * .04 for a, b in columns):
        return None
    if any(columns[i][1] > columns[i + 1][0] + 1 for i in range(6)):
        return None
    ys = [y for y in _clusters(horizontal) if y > max(w[3] for w in headings) + 1]
    if len(ys) != 7:
        return None
    heights = [ys[i + 1] - ys[i] for i in range(6)]
    if min(heights) < page.rect.height * .05 or max(heights) / min(heights) > 1.1:
        return None
    for row in range(6):
        strip = pymupdf.Rect(max(0, columns[0][0] - 40), ys[row], columns[0][0], ys[row + 1])
        labels = [word[4] for word in page.get_text("words", clip=strip)]
        if labels.count("WEEK") != 1 or labels.count(str(row + 1)) != 1:
            return None
    return columns, ys


def _dates_match(page, year, month, columns, ys):
    first_weekday, days = calendar.monthrange(year, month)
    for row in range(6):
        # A shallow date-label strip avoids repeatedly parsing a page per column.
        corner = pymupdf.Rect(columns[0][0] + 1, ys[row] + .5,
                              columns[-1][1], ys[row] + 15)
        blocks = page.get_text("dict", clip=corner,
                               flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]
        # A nearby event can share a PDF text line with the printed date.
        spans = [span for block in blocks for line in block.get("lines", []) for span in line["spans"]]
        for col, (left, right) in enumerate(columns):
            day = row * 7 + col - first_weekday + 1
            labels = []
            for span in spans:
                if left + 1 <= span["bbox"][0] <= left + 6 and span["bbox"][1] <= ys[row] + 5:
                    labels.append(span["text"].strip())
            expected = str(day) if 1 <= day <= days else ""
            if "".join(labels) != expected:
                return False
    return True


def _template_background(page):
    """Keep later overlays and cell-sized marks even if they cover an entire cell."""
    visual = page.get_bboxlog()
    full = page.rect + (page.rect.width * .05, page.rect.height * .05,
                        -page.rect.width * .05, -page.rect.height * .05)
    prefix = 0
    for kind, bounds in visual:
        if kind not in {"fill-path", "stroke-path", "fill-image"} or not pymupdf.Rect(bounds).contains(full):
            break
        prefix += 1
    return visual[prefix:]


def _date_decoration(kind, box, rect):
    # A thin paint mark below the reserved date number is template chrome.
    return (kind == "fill-path" and rect.x0 - 2 <= box.x0 <= rect.x0 + 8
            and rect.y0 - 2 <= box.y0 <= rect.y0 + 8
            and box.x1 <= rect.x0 + 19 and box.y1 <= rect.y0 + min(30, rect.height * .4))


def _cell(page, day, month, rect, visual, vacation_rects=()):
    spans = []
    text_size = 0
    visual = [(kind, bounds) for kind, bounds in visual
              if pymupdf.Rect(bounds).intersects(rect)]
    for block_number, block in enumerate(page.get_text("dict", clip=rect,
                              flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]):
        for line_number, line in enumerate(block.get("lines", [])):
            for span in line["spans"]:
                text_size += len(span["text"])
                if text_size > MAX_CELL_TEXT or len(spans) >= 256:
                    _fail()
                box = pymupdf.Rect(span["bbox"])
                visible = (span.get("alpha", 255) == 255
                           and span.get("color", 0) != 0xFFFFFF
                           and tuple(line.get("dir", (1, 0))) == (1, 0)
                           and bool(span.get("char_flags", 8) & 24)
                           and not span.get("char_flags", 0) & 1)
                # Rendering order matters: a later opaque mark may cover text.
                for index, (kind, bounds) in enumerate(visual):
                    if kind.endswith("text") and pymupdf.Rect(bounds).intersects(box):
                        if kind == "ignore-text":
                            visible = False
                        if any(later in ("fill-path", "fill-image", "fill-shade")
                               and pymupdf.Rect(area).intersects(box)
                               for later, area in visual[index + 1:]):
                            visible = False
                spans.append({"bbox": _bbox(box), "text": span["text"],
                              "block": block_number, "line": line_number,
                              "font": span.get("font"), "size": span.get("size"),
                              "color": span.get("color"), "visible": visible,
                              "struck": bool(span.get("char_flags", 0) & 1)})
    date_label = next((pymupdf.Rect(span["bbox"]) for span in spans
                       if span["visible"] and span["text"].strip() == str(day.day)
                       and span["bbox"][0] <= rect.x0 + 6 and span["bbox"][1] <= rect.y0 + 5), None)
    graphics = []
    vacation_sticker = False
    for index, (kind, bounds) in enumerate(visual):
        if kind.endswith("text"):
            continue
        box = pymupdf.Rect(bounds) & rect
        # Grid strokes sit at the edge; all interior marks remain evidence.
        if not box.intersects(rect + (2, 2, -2, -2)):
            continue
        if (date_label is not None and _date_decoration(kind, box, rect) and
                any(later.endswith("text") and pymupdf.Rect(area).intersects(date_label)
                    for later, area in visual[index + 1:])):
            continue
        if (kind == "fill-image" and tuple(bounds) in vacation_rects
                and rect.contains(pymupdf.Rect(bounds))
                and not any(pymupdf.Rect(area).intersects(box) for _, area in visual[index + 1:])):
            vacation_sticker = True
            continue
        mark = page.get_pixmap(matrix=pymupdf.Matrix(1, 1),
                               colorspace=pymupdf.csGRAY, alpha=False, clip=box)
        digest = hashlib.sha256()
        digest.update(f"{kind}:{mark.width}:{mark.height}:".encode())
        digest.update(mark.samples_mv)
        graphics.append({"kind": kind, "bbox": _bbox(box), "fingerprint": digest.hexdigest()})
        if len(graphics) > 256:
            _fail()
    for annotation in page.annots() or ():
        if annotation.rect.intersects(rect):
            graphics.append({"kind": "annotation", "bbox": _bbox(annotation.rect),
                             "fingerprint": hashlib.sha256(
                                 str(annotation.type[0]).encode()).hexdigest()})
            if len(graphics) > 256:
                _fail()
    # Fixed local resolution, grayscale and opaque: images never leave this process.
    pix = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), colorspace=pymupdf.csGRAY,
                          alpha=False, clip=rect)
    render_hash = hashlib.sha256()
    render_hash.update(f"{pix.width}:{pix.height}:".encode())
    render_hash.update(pix.samples_mv)
    result = {"date": day.isoformat(), "month": month, "page": page.number,
              "bbox": _bbox(rect), "spans": spans, "graphics": graphics,
              "evidence_version": 1,
              "text_fingerprint": hashlib.sha256(json.dumps(spans, ensure_ascii=False,
                  separators=(",", ":")).encode()).hexdigest(),
              "render_fingerprint": render_hash.hexdigest()}
    if vacation_sticker:
        result["vacation_sticker"] = True
    return result


def _analyze(path, horizon_start, horizon_end, reuse_ocr=None):
    if horizon_end < horizon_start or (horizon_end - horizon_start).days > 366:
        _fail()
    ocr = CellOCR()
    reuse_ocr = reuse_ocr if isinstance(reuse_ocr, dict) else {}
    with path.open("rb") as source:
        size = source.seek(0, 2)
        if size < 20 or size > pdf_max_bytes():
            _fail()
        source.seek(0)
        if not re.fullmatch(rb"%PDF-1\.[0-7]|%PDF-2\.0", source.read(8)):
            _fail()
        source.seek(max(0, size - 1024))
        if not source.read().rstrip().endswith(b"%%EOF"):
            _fail()
    with pymupdf.open(path) as document:
        if (not document.is_pdf or document.is_encrypted or document.needs_pass
                or document.metadata.get("encryption")
                or document.is_repaired or not 1 <= len(document) <= MAX_PAGES):
            _fail()
        result = {"page_count": len(document), "months": [], "cells": [],
                  "horizon_start": horizon_start.isoformat(), "horizon_end": horizon_end.isoformat(),
                  "status": "pending", "publication_allowed": False, "deletion_allowed": False}
        candidates = {}
        for page in document:
            if page.rect.is_empty or max(page.rect.width, page.rect.height) > MAX_PAGE_POINTS:
                _fail()
            if page.rotation:
                page.set_rotation(0)  # Normalize PDF display rotation in memory only.
            # Unrelated pages: just the shallow template heading, never their body.
            words = page.get_text("words", clip=pymupdf.Rect(0, 0, page.rect.width, page.rect.height * .10))
            headings = [word for word in words if word[4] in WEEKDAYS]
            if len(headings) != 7:
                continue
            headings.sort(key=lambda word: word[0])
            if tuple(word[4] for word in headings) != WEEKDAYS:
                continue
            if max(word[1] for word in headings) - min(word[1] for word in headings) > 2:
                continue
            header = page.get_text("words", clip=pymupdf.Rect(0, 0, headings[0][0], page.rect.height * .14))
            names = [word for word in header if word[4] in MONTHS]
            if len(names) != 1:
                continue
            name = names[0]
            years = [word for word in header if re.fullmatch(r"20\d{2}", word[4])
                     and abs((word[0] + word[2] - name[0] - name[2]) / 2) < 30
                     and abs(word[1] - name[1]) < 30]
            if len(years) != 1:
                continue
            year, month = int(years[0][4]), MONTHS.index(name[4]) + 1
            key = f"{year:04}-{month:02}"
            candidates.setdefault(key, []).append((page.number, year, month, headings))
        for key, pages in sorted(candidates.items()):
            index, year, month, headings = pages[0]
            if len(pages) > 1:
                result["months"].append({"month": key, "page": index, "status": "pending",
                                         "reason": "duplicate_month"})
                continue
            page = document[index]
            grid = _grid(page, headings)
            valid = grid is not None and _dates_match(page, year, month, *grid)
            result["months"].append({"month": key, "page": page.number,
                                     "status": "matched" if valid else "pending"})
            if not valid:
                continue
            if (year, month) < (horizon_start.year, horizon_start.month) or (
                year, month
            ) > (horizon_end.year, horizon_end.month):
                continue
            visual = _template_background(page)
            vacation_rects = _vacation_artwork_rects(page)
            columns, ys = grid
            for number in range(1, calendar.monthrange(year, month)[1] + 1):
                day = date(year, month, number)
                if not horizon_start <= day <= horizon_end:
                    continue
                row, col = divmod(number - 1 + date(year, month, 1).weekday(), 7)
                left, right = columns[col]
                cell = _cell(page, day, key,
                    pymupdf.Rect(left + .8, ys[row] + .8, right - .8, ys[row + 1] - .8), visual, vacation_rects)
                if ocr.enabled and cell["graphics"]:
                    cell["ocr_key"] = ocr_cell_key(cell, signature=ocr.signature)
                    reading = reusable_ocr(reuse_ocr.get(cell["ocr_key"]))
                    if reading is None:
                        reading = ocr.read(page, cell)
                    if reading is not None:
                        cell["ocr"] = reading
                result["cells"].append(cell)
        result["cells"].sort(key=lambda item: item["date"])
        if len(json.dumps(result, ensure_ascii=False).encode()) > MAX_OUTPUT_BYTES:
            _fail()
        return result


def analyze_pdf(path: Path, *, horizon_start: date, horizon_end: date,
                reuse_ocr: dict | None = None) -> dict:
    """Extract bounded private evidence; unsupported layouts stay pending.

    No dates outside the inclusive horizon are read beyond template labels.
    Duplicate monthly identities are isolated; damaged documents fail closed.
    """
    # Suppress MuPDF's native diagnostics: they may contain private PDF strings.
    old_errors = pymupdf.TOOLS.mupdf_display_errors()
    old_warnings = pymupdf.TOOLS.mupdf_display_warnings()
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    pymupdf.TOOLS.mupdf_warnings(reset=True)
    try:
        result = _analyze(path, horizon_start, horizon_end, reuse_ocr)
        if pymupdf.TOOLS.mupdf_warnings(reset=True):
            _fail()
        return result
    except ParserFailure:
        raise
    except Exception:
        raise ParserFailure("Planner PDF could not be safely analyzed") from None
    finally:
        pymupdf.TOOLS.mupdf_display_errors(old_errors)
        pymupdf.TOOLS.mupdf_display_warnings(old_warnings)
        pymupdf.TOOLS.mupdf_warnings(reset=True)


def main():
    try:
        if len(sys.argv) not in (4, 5) or (len(sys.argv) == 5 and sys.argv[4] != "--reuse-ocr"):
            _fail()
        reuse_ocr = None
        if len(sys.argv) == 5:
            encoded = sys.stdin.buffer.read(512 * 1024 + 1)
            if len(encoded) <= 512 * 1024:
                try:
                    reuse_ocr = json.loads(encoded)
                except (ValueError, UnicodeError):
                    pass  # Invalid optional reuse must never block a fresh import.
        result = analyze_pdf(Path(sys.argv[1]), horizon_start=date.fromisoformat(sys.argv[2]),
                             horizon_end=date.fromisoformat(sys.argv[3]), reuse_ocr=reuse_ocr)
        sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    except (ParserFailure, ValueError):
        sys.stderr.write("Planner PDF could not be safely analyzed\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
