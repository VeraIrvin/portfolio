import hashlib
import json
import sqlite3
from datetime import date

import pymupdf
import pytest
from test_planner_parser import _month

from app import planner_preview as preview
from app.migration import upgrade_database
from app.planner_parser import analyze_pdf


@pytest.fixture
def frame(tmp_path):
    database = tmp_path / "synthetic.sqlite3"
    upgrade_database(database)
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as document:
        page = _month(document, year=2097)
        # The selected day is Tuesday, with bright red and blue neighbors.
        weekday = date(2097, 1, 1).weekday()
        left = 125 + weekday * 90
        page.draw_rect((left + 1, 90, left + 89, 148), color=None, fill=(0, 1, 0))
        page.draw_rect((left - 89, 90, left - 1, 148), color=None, fill=(1, 0, 0))
        page.draw_rect((left + 91, 90, left + 179, 148), color=None, fill=(0, 0, 1))
        document.save(path)
    path.chmod(0o600)
    payload = analyze_pdf(path, horizon_start=date(2097, 1, 1), horizon_end=date(2097, 1, 31))
    info = path.stat()
    accepted = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "horizon": ["2097-01-01", "2097-01-31"], "pdf_path": path.name,
                "file_stamp": preview._stamp(info)}
    state = {"source": "synthetic:planner.pdf", "accepted": accepted}
    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO drive_sync_state(id,data) VALUES(1,?)", (json.dumps(state),))
        connection.execute("INSERT INTO planner_snapshots VALUES(?,?,?,?,?)",
                           (accepted["sha256"], *accepted["horizon"], json.dumps(payload), "synthetic"))
        connection.execute(
            "INSERT INTO planner_pending(id,source,key,kind,proposal,state) VALUES(1,'planner','synthetic-key','review',?,'pending')",
            (json.dumps({"date": "2097-01-01", "reason": "ocr_uncertain"}),),
        )
    return database, path, state, payload


def _save_state(frame):
    database, _, state, payload = frame
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE drive_sync_state SET data=? WHERE id=1", (json.dumps(state),))
        connection.execute("UPDATE planner_snapshots SET result=?", (json.dumps(payload),))


def test_preview_contains_only_selected_cell_and_scrubs_environment(frame, monkeypatch):
    database, _, _, payload = frame
    monkeypatch.setenv("SYNTHETIC_SECRET", "not-for-the-renderer")
    run = preview.subprocess.run

    def isolated(*args, **kwargs):
        assert "SYNTHETIC_SECRET" not in kwargs["env"]
        assert "HOME" not in kwargs["env"]
        assert kwargs["timeout"] <= 12
        assert kwargs["pass_fds"]
        return run(*args, **kwargs)

    monkeypatch.setattr(preview.subprocess, "run", isolated)
    png = preview.review_preview(database, 1, "synthetic-key")
    assert png is not None
    pix = pymupdf.Pixmap(png)
    box = payload["cells"][0]["bbox"]
    assert pix.width <= (box[2] - box[0]) * 2
    assert pix.height <= (box[3] - box[1]) * 2
    colors = set(zip(*[iter(pix.samples)] * 3))
    assert (0, 255, 0) in colors
    assert (255, 0, 0) not in colors
    assert (0, 0, 255) not in colors
    assert sorted(p.name for p in database.parent.glob("*.png")) == []


@pytest.mark.parametrize("problem", ["key", "resolved", "source", "import", "date", "diagnostic",
                                     "unknown", "duplicate_month", "duplicate_cell", "overlap",
                                     "page", "horizon", "geometry"])
def test_unverified_frames_never_start_renderer(frame, monkeypatch, problem):
    database, _, state, payload = frame
    key = "synthetic-key"
    with sqlite3.connect(database) as connection:
        if problem == "key":
            key = "obsolete-key"
        elif problem == "resolved":
            connection.execute("UPDATE planner_pending SET state='superseded'")
        elif problem == "source":
            connection.execute("UPDATE planner_pending SET source='manual'")
        elif problem == "import":
            connection.execute("UPDATE planner_pending SET kind='import_add'")
        elif problem == "date":
            connection.execute("UPDATE planner_pending SET proposal=?", (json.dumps({"date": "2097-02-01"}),))
        elif problem == "diagnostic":
            connection.execute("UPDATE planner_pending SET proposal=?", (json.dumps({"date": "2097-01-01", "reason": "unknown_layout"}),))
    if problem == "unknown":
        payload["months"][0]["status"] = "pending"
    elif problem == "duplicate_month":
        payload["months"].append(dict(payload["months"][0]))
    elif problem == "duplicate_cell":
        payload["cells"].append(dict(payload["cells"][0]))
    elif problem == "overlap":
        payload["cells"][1]["bbox"] = payload["cells"][0]["bbox"]
    elif problem == "page":
        payload["cells"][0]["page"] = 1
    elif problem == "horizon":
        state["accepted"]["horizon"] = ["2097-02-01", "2097-02-28"]
    elif problem == "geometry":
        payload["cells"][0]["bbox"] = [0, 0, 2001, 600]
    _save_state(frame)

    def forbidden(*args):
        pytest.fail("unverified frame reached renderer")

    monkeypatch.setattr(preview, "_render", forbidden)
    assert preview.review_preview(database, 1, key) is None


@pytest.mark.parametrize("problem", ["tamper", "hash", "symlink", "parent_symlink", "traversal", "absolute"])
def test_unpinned_files_are_not_disclosed(frame, problem):
    database, path, state, _ = frame
    if problem == "tamper":
        with path.open("ab") as stream:
            stream.write(b"synthetic mutation")
    elif problem == "hash":
        state["accepted"]["sha256"] = "0" * 64
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE planner_snapshots SET sha256=?", ("0" * 64,))
    elif problem == "symlink":
        moved = path.with_name("moved.pdf")
        path.rename(moved)
        path.symlink_to(moved.name)
    elif problem == "parent_symlink":
        directory = path.parent / "link"
        directory.symlink_to(path.parent, target_is_directory=True)
        state["accepted"]["pdf_path"] = "link/" + path.name
    elif problem == "traversal":
        state["accepted"]["pdf_path"] = "../" + path.parent.name + "/" + path.name
    elif problem == "absolute":
        state["accepted"]["pdf_path"] = str(path)
    _save_state(frame)
    assert preview.review_preview(database, 1, "synthetic-key") is None


@pytest.mark.parametrize("change", ["decision", "snapshot", "replacement"])
def test_frame_changed_during_render_is_discarded(frame, monkeypatch, change):
    database, path, _, _ = frame
    render = preview._render

    def changed(*args):
        result = render(*args)
        assert result is not None
        if change == "replacement":
            replacement = path.with_name("replacement.pdf")
            replacement.write_bytes(path.read_bytes())
            replacement.chmod(0o600)
            replacement.replace(path)
        else:
            with sqlite3.connect(database) as connection:
                if change == "decision":
                    connection.execute("UPDATE planner_pending SET state='dismissed'")
                else:
                    connection.execute("UPDATE planner_snapshots SET result=NULL")
        return result

    monkeypatch.setattr(preview, "_render", changed)
    assert preview.review_preview(database, 1, "synthetic-key") is None


def test_unchanged_drive_poll_during_render_preserves_current_fragment(frame, monkeypatch):
    database, _, state, _ = frame
    render = preview._render

    def poll(*args):
        image = render(*args)
        state["last_success"] = "2031-02-04T06:00:00Z"
        _save_state(frame)
        return image

    monkeypatch.setattr(preview, "_render", poll)
    assert preview.review_preview(database, 1, "synthetic-key") is not None


def test_display_rotation_uses_parser_normalized_coordinates(frame):
    database, path, state, _ = frame
    original = preview.review_preview(database, 1, "synthetic-key")
    assert original is not None
    with pymupdf.open(path) as document:
        document[0].set_rotation(90)
        document.saveIncr()
    state["accepted"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    state["accepted"]["file_stamp"] = preview._stamp(path.stat())
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE planner_snapshots SET sha256=?", (state["accepted"]["sha256"],))
    _save_state(frame)
    assert preview.review_preview(database, 1, "synthetic-key") == original


def test_renderer_failure_degrades_without_private_output(frame, monkeypatch, capsys):
    def failure(*args, **kwargs):
        raise preview.subprocess.TimeoutExpired("synthetic-renderer", 12)

    monkeypatch.setattr(preview.subprocess, "run", failure)
    assert preview.review_preview(frame[0], 1, "synthetic-key") is None
    assert capsys.readouterr() == ("", "")
