"""On-demand, local previews of verified planner day cells."""
from __future__ import annotations

import hashlib
import json
import math
import os
import resource
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

MAX_PDF_BYTES = 512 * 1024 * 1024
MAX_PNG_BYTES = 2 * 1024 * 1024
MAX_PAGE_POINTS = 2000


def _stamp(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _open_pdf(root: Path, relative: str) -> int:
    # Walk with directory descriptors: neither parent nor final symlinks are followed.
    if not isinstance(relative, str) or "\\" in relative:
        raise ValueError
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                       dir_fd=directory)
    finally:
        os.close(directory)


def _frame(connection, item, key):
    row = connection.execute(
        "SELECT kind, proposal FROM planner_pending "
        "WHERE id=? AND key=? AND source='planner' AND state='pending'", (item, key),
    ).fetchone()
    if row is None or row[0] == "import_add":
        return None
    proposal = json.loads(row[1])
    if proposal.get("reason") in ("unknown_layout", "duplicate_month"):
        return None
    day = proposal.get("date") or proposal.get("start", "")[:10]
    if date.fromisoformat(day).isoformat() != day:
        return None
    state = connection.execute("SELECT data FROM drive_sync_state WHERE id=1").fetchone()
    if state is None:
        return None
    data = json.loads(state[0])
    if not data.get("source"):
        return None
    accepted = data["accepted"]
    first, last = accepted["horizon"]
    if not first <= day <= last:
        return None
    snapshot = connection.execute(
        "SELECT result FROM planner_snapshots WHERE sha256=? AND horizon_start=? AND horizon_end=?",
        (accepted["sha256"], first, last),
    ).fetchone()
    if snapshot is None or snapshot[0] is None:
        return None
    payload = json.loads(snapshot[0])
    if payload.get("horizon_start") != first or payload.get("horizon_end") != last:
        return None
    months = [month for month in payload["months"] if month["month"] == day[:7]]
    cells = [cell for cell in payload["cells"] if cell["date"] == day]
    if len(months) != 1 or months[0]["status"] != "matched" or len(cells) != 1:
        return None
    cell = cells[0]
    if cell["month"] != day[:7] or cell["page"] != months[0]["page"]:
        return None
    page = cell["page"]
    if type(page) is not int or not 0 <= page < payload["page_count"] <= 1000:
        return None
    box = cell["bbox"]
    if (len(box) != 4 or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)
            or not 0 <= box[0] < box[2] <= MAX_PAGE_POINTS
            or not 0 <= box[1] < box[3] <= MAX_PAGE_POINTS
            or box[2] - box[0] > 400 or box[3] - box[1] > 400):
        return None
    for other in payload["cells"]:
        if other is cell or other["page"] != page:
            continue
        left, top, right, bottom = other["bbox"]
        if max(left, box[0]) < min(right, box[2]) and max(top, box[1]) < min(bottom, box[3]):
            return None
    # Poll timestamps may change while rendering; bind only the approved evidence.
    identity = (row, accepted["sha256"], first, last, accepted["file_stamp"],
                accepted["pdf_path"], page, box, cell.get("render_fingerprint"))
    return identity, accepted, page, box


def _limits():
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    resource.setrlimit(resource.RLIMIT_AS, (1536 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _render(descriptor, sha, page, box):
    request = json.dumps([descriptor, sha, page, box]).encode()
    result = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve()), "--render"],
        input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        pass_fds=(descriptor,), timeout=12, check=True, umask=0o077,
        env={"PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
    ).stdout
    return result if len(result) <= MAX_PNG_BYTES and result.startswith(b"\x89PNG\r\n\x1a\n") else None


def review_preview(database: Path, item: int, key: str) -> bytes | None:
    """Return a small PNG only while the exact pending accepted frame stays current."""
    if type(item) is not int or item <= 0 or not isinstance(key, str):
        return None
    descriptor = None
    try:
        database = Path(database).absolute()
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
            frame = _frame(connection, item, key)
            if frame is None:
                return None
            identity, accepted, page, box = frame
            descriptor = _open_pdf(database.parent, accepted["pdf_path"])
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 20 <= info.st_size <= MAX_PDF_BYTES
                    or _stamp(info) != accepted["file_stamp"]):
                return None
            result = _render(descriptor, accepted["sha256"], page, box)
            if _stamp(os.fstat(descriptor)) != accepted["file_stamp"]:
                return None
            # A rename may leave the pinned descriptor valid but no longer current.
            current = _open_pdf(database.parent, accepted["pdf_path"])
            try:
                if _stamp(os.fstat(current)) != accepted["file_stamp"]:
                    return None
            finally:
                os.close(current)
            latest = _frame(connection, item, key)
            return result if latest is not None and latest[0] == identity else None
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            sqlite3.Error, subprocess.SubprocessError):
        return None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _worker():
    _limits()
    import pymupdf

    descriptor, sha, index, box = json.loads(sys.stdin.buffer.read(4096))
    with os.fdopen(descriptor, "rb", closefd=False) as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != sha:
            return 1
    with pymupdf.open(f"/proc/self/fd/{descriptor}", filetype="pdf") as document:
        if (not document.is_pdf or document.is_encrypted or document.needs_pass
                or document.is_repaired or not 1 <= len(document) <= 1000):
            return 1
        page = document[index]
        if (page.rect.is_empty or max(page.rect.width, page.rect.height) > MAX_PAGE_POINTS):
            return 1
        page.set_rotation(0)
        rect = pymupdf.Rect(box)
        if not page.rect.contains(rect):
            return 1
        # Round inward at the chosen resolution: never include a neighboring pixel.
        rect = pymupdf.Rect(math.ceil(rect.x0 * 2) / 2, math.ceil(rect.y0 * 2) / 2,
                            math.floor(rect.x1 * 2) / 2, math.floor(rect.y1 * 2) / 2)
        if rect.is_empty:
            return 1
        pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=rect,
                              colorspace=pymupdf.csRGB, alpha=False, annots=True)
        if pix.width > 800 or pix.height > 800:
            return 1
        png = pix.tobytes("png")
        if len(png) > MAX_PNG_BYTES:
            return 1
        sys.stdout.buffer.write(png)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_worker())
    except Exception:
        raise SystemExit(1) from None
