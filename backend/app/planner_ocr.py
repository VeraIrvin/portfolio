"""Opt-in, private cell-only Tesseract recognition; never writes image files."""

import csv
import glob
import hashlib
import io
import json
import math
import os
import re
import selectors
import shutil
import subprocess
import time
from pathlib import Path

SAFE_PATH = "/usr/bin:/bin"
LANGUAGES = frozenset({"eng", "rus", "fra"})
MAX_PIXELS = 1_000_000
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 128 * 1024
MAX_CELLS = 24
TOTAL_SECONDS = 12.0
CELL_SECONDS = 2.0
MIN_CONFIDENCE = 85.0


def _configuration():
    enabled = os.environ.get("SCHEDULE_PLANNER_OCR") == "1"
    binary = os.environ.get("SCHEDULE_PLANNER_TESSERACT") or shutil.which("tesseract", path=SAFE_PATH)
    tessdata = os.environ.get("SCHEDULE_PLANNER_TESSDATA") or None
    languages = os.environ.get("SCHEDULE_PLANNER_OCR_LANGUAGES", "eng+rus+fra").split("+")
    valid = (binary is not None and Path(binary).is_absolute()
             and (tessdata is None or Path(tessdata).is_absolute())
             and 1 <= len(languages) <= 3 and len(set(languages)) == len(languages)
             and all(language in LANGUAGES for language in languages))
    return enabled, binary, tessdata, languages, valid


def _identity(path):
    try:
        stat = Path(path).stat()
        return [str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
    except OSError:
        return [str(path), None]


def runtime_signature():
    """Opaque cache identity, including config, executable and traineddata metadata."""
    enabled, binary, tessdata, languages, valid = _configuration()
    if not enabled:
        return None
    directories = [tessdata] if tessdata else sorted(set(
        glob.glob("/usr/share/tesseract-ocr/*/tessdata")[:16]
        + ["/usr/share/tessdata", "/usr/local/share/tessdata"]
        + ([str(Path(binary).parent.parent / "share/tessdata")] if binary else [])))
    value = ["planner-ocr-v1", enabled, valid, languages,
             _identity(binary) if binary else None,
             [_identity(Path(directory) / (language + ".traineddata"))
              for directory in directories for language in languages if language in LANGUAGES]]
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def ocr_cell_key(cell, *, signature=None):
    """Bind reusable sanitized evidence to visual/text geometry and local runtime."""
    value = [runtime_signature() if signature is None else signature,
             cell.get("bbox"), cell.get("text_fingerprint"),
             cell.get("render_fingerprint"), cell.get("graphics"), cell.get("evidence_version")]
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _crop(page, rect, text_cache=None):
    import pymupdf

    rect = pymupdf.Rect(rect)
    # Render only the cell interior: never a page/PDF raster or an image on disk.
    clip = (pymupdf.Rect(rect) + (2, 2, -2, -2)) & page.rect
    if clip.is_empty or not all(math.isfinite(v) for v in clip):
        return None
    annotations = [annotation for annotation in (page.annots() or ())
                   if annotation.rect.intersects(clip)]
    if any(annotation.type[0] != pymupdf.PDF_ANNOT_INK for annotation in annotations):
        return None  # Unknown appearances can contain printed or concealed text.
    scale = min(3.0, math.sqrt(MAX_PIXELS / ((clip.width + 2) * (clip.height + 2))))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip,
                          colorspace=pymupdf.csGRAY, alpha=False, annots=bool(annotations))
    if pix.width * pix.height > MAX_PIXELS:
        return None
    # Mask all PDF text, including invisible, clipped and subsequently covered text.
    # The reserved date corner is masked independently of extracted date labels.
    masks = [pymupdf.Rect(rect.x0, rect.y0, rect.x0 + 26, rect.y0 + 24)]
    if text_cache is None:
        boxes = [bounds for kind, bounds in page.get_bboxlog() if kind.endswith("text")]
    else:
        if text_cache.get("page") != page.number:
            text_cache["page"] = page.number
            text_cache["boxes"] = [bounds for kind, bounds in page.get_bboxlog()
                                   if kind.endswith("text")]
        boxes = text_cache["boxes"]
    masks.extend(pymupdf.Rect(bounds) + (-2, -2, 2, 2) for bounds in boxes)
    for mask in masks:
        intersection = mask & clip
        if not intersection.is_empty:
            pixels = (intersection * pymupdf.Matrix(scale, scale)).irect
            pix.set_rect(pixels & pix.irect, (255,))
    image = pix.tobytes("png")
    return image if len(image) <= MAX_IMAGE_BYTES else None


def _invoke(command, image, timeout):
    """Drain bounded stdout while feeding stdin, with no inherited secrets/logs."""
    environment = {"PATH": SAFE_PATH, "LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "1"}
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=environment, close_fds=True) as process:
        try:
            os.set_blocking(process.stdin.fileno(), False)
            os.set_blocking(process.stdout.fileno(), False)
            output = bytearray()
            offset = 0
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdin, selectors.EVENT_WRITE)
                selector.register(process.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    for key, _ in selector.select(remaining):
                        if key.fileobj is process.stdin:
                            count = os.write(process.stdin.fileno(), memoryview(image)[offset:offset + 65536])
                            offset += count
                            if offset == len(image):
                                selector.unregister(process.stdin)
                                process.stdin.close()
                        else:
                            chunk = os.read(process.stdout.fileno(), 16384)
                            if not chunk:
                                selector.unregister(process.stdout)
                            else:
                                output.extend(chunk)
                                if len(output) > MAX_OUTPUT_BYTES:
                                    raise ValueError
            if process.wait(timeout=max(.001, deadline - time.monotonic())) != 0:
                raise ValueError
            return bytes(output)
        except BaseException:
            process.kill()
            process.wait()
            raise


def _tsv_lines(output):
    rows = csv.DictReader(io.StringIO(output.decode("utf-8")), delimiter="\t")
    required = {"level", "page_num", "block_num", "par_num", "line_num", "conf", "text"}
    if not rows.fieldnames or not required.issubset(rows.fieldnames):
        raise ValueError
    lines = {}
    count = 0
    for row in rows:
        if any(not isinstance(row.get(name), str) for name in required) or None in row:
            raise ValueError
        if row.get("level") != "5":
            continue
        text = row["text"].strip()
        if not text:
            continue
        confidence = float(row["conf"])
        if not math.isfinite(confidence) or confidence < MIN_CONFIDENCE or len(text) > 256:
            return None
        count += 1
        if count > 128:
            return None
        key = tuple(row[name] for name in ("page_num", "block_num", "par_num", "line_num"))
        lines.setdefault(key, []).append(text)
    return [" ".join(words) for words in lines.values()] or None


def reusable_ocr(value):
    """Accept only the bounded, privacy-safe persisted OCR schema."""
    if not isinstance(value, dict):
        return None
    if value == {"status": "uncertain"}:
        return value
    if set(value) != {"status", "entries"} or value["status"] != "read":
        return None
    entries = value["entries"]
    if not isinstance(entries, list) or len(entries) > 128:
        return None
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {"label_hash", "start", "end"}
                or not isinstance(entry["label_hash"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", entry["label_hash"])):
            return None
        for name in ("start", "end"):
            clock = entry[name]
            if clock is not None and (not isinstance(clock, str)
                    or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock)):
                return None
    return value


class CellOCR:
    """One finite budget shared by the parser invocation; failures stay per-cell."""

    def __init__(self):
        self.enabled, self.binary, self.tessdata, self.languages, self.valid = _configuration()
        self.signature = runtime_signature()
        self.deadline = None
        self.text_cache = {}
        self.attempts = 0

    def read(self, page, cell):
        if not self.enabled or not cell.get("graphics"):
            return None
        if not self.valid:
            return {"status": "unavailable"}
        if self.deadline is None:
            self.deadline = time.monotonic() + TOTAL_SECONDS
        if self.attempts >= MAX_CELLS or time.monotonic() >= self.deadline:
            return {"status": "deferred"}
        self.attempts += 1
        try:
            image = _crop(page, cell["bbox"], self.text_cache)
            if image is None:
                return {"status": "unavailable"}
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "deferred"}
            command = [self.binary, "stdin", "stdout", "-l", "+".join(self.languages), "--psm", "6"]
            if self.tessdata:
                command.extend(["--tessdata-dir", self.tessdata])
            command.append("tsv")
            lines = _tsv_lines(_invoke(command, image, min(CELL_SECONDS, remaining)))
            if not lines:
                return {"status": "uncertain"}
            # Imported here to avoid loading recognition dependencies when OCR is off.
            from app.planner_recognition import sanitize_ocr
            return sanitize_ocr(lines)
        except (OSError, ValueError, KeyError, UnicodeError, csv.Error, RuntimeError,
                TimeoutError, subprocess.SubprocessError):
            return {"status": "unavailable"}
