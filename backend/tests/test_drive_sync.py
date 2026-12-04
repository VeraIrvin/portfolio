import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pymupdf
import pytest
from sqlalchemy import func, insert, select, update
from test_planner_parser import _month

from app.calendar_store import events
from app.db import Category
from app.drive_store import snapshots, state
from app.drive_sync import (
    RECOGNITION_VERSION,
    Rclone,
    SyncConfig,
    SyncFailure,
    SyncWorker,
    analyze,
    horizon,
    main,
    owner_lock,
    request_reprocess,
    sync_status,
)
from app.dropbox_transport import DropboxError
from app.migration import upgrade_database
from app.pdf_limits import pdf_max_bytes
from app.planner_recognition import sanitize_ocr
from app.planner_reconcile import pending, resolve_pending
from app.sync_notices import notices

TODAY = date(2026, 12, 3)
PDF_A = b"%PDF-1.7\nsynthetic-version-a\n%%EOF\n"
PDF_B = b"%PDF-1.7\nsynthetic-version-b\n%%EOF\n"


class Transport:
    def __init__(self):
        self.body = PDF_A
        self.identity = "synthetic-id-a"
        self.modified = "2026-12-01T10:00:00Z"
        self.downloads = 0
        self.stats = 0
        self.after_fetch = None
        self.offline = False

    def stat(self):
        self.stats += 1
        if self.offline:
            raise SyncFailure("transport")
        return {
            "size": len(self.body),
            "md5": hashlib.md5(self.body, usedforsecurity=False).hexdigest(),
            "mtime": self.modified,
            "id": self.identity,
        }

    def fetch(self, path):
        self.downloads += 1
        path.write_bytes(self.body)
        if self.after_fetch:
            callback, self.after_fetch = self.after_fetch, None
            callback()


class Parser:
    def __init__(self):
        self.calls = 0
        self.failing = False

    def __call__(self, path, *, horizon_start, horizon_end):
        self.calls += 1
        if self.failing:
            raise SyncFailure("parser")
        assert path.read_bytes().startswith(b"%PDF-")
        return {"page_count": 1, "months": [], "cells": [], "status": "pending",
                "publication_allowed": False, "deletion_allowed": False}


@pytest.fixture
def worker(tmp_path):
    database = tmp_path / "test.sqlite3"
    upgrade_database(database)
    config = SyncConfig(database, tmp_path / "accepted.pdf", "synthetic:one.pdf", tmp_path / "rclone.conf")
    result = SyncWorker(config, transport=Transport(), parser=Parser())
    try:
        yield result
    finally:
        result.close()


def count_snapshots(worker):
    with worker.engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(snapshots))


def test_unchanged_and_identical_replacement_do_not_download_or_reparse(worker):
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.run_once(today=TODAY) == "unchanged"
    worker.transport.identity = "replacement-id"
    assert worker.run_once(today=TODAY) == "unchanged"
    assert worker.transport.downloads == worker.parser.calls == 1
    assert count_snapshots(worker) == 1
    assert worker._read()["accepted"]["fingerprint"]["id"] == "replacement-id"


def test_new_recognition_version_reprocesses_cached_pdf_without_download(worker, monkeypatch):
    with monkeypatch.context() as previous:
        previous.setattr("app.drive_sync.RECOGNITION_VERSION", RECOGNITION_VERSION - 1)
        assert worker.run_once(today=TODAY) == "accepted"
    assert worker.run_once(today=TODAY) == "reprocessed"
    assert worker.run_once(today=TODAY) == "unchanged"
    assert worker.transport.downloads == 1
    assert worker.parser.calls == 2
    assert count_snapshots(worker) == 1


def test_existing_matching_destination_bootstraps_without_download(worker):
    worker.config.destination.write_bytes(PDF_A)
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.transport.downloads == 0
    assert worker.transport.stats == 2  # Resolve the current version and confirm it before acceptance.
    assert worker.parser.calls == 1
    assert worker.config.destination.stat().st_mode & 0o777 == 0o600


def test_dropbox_link_preserves_drive_snapshot_until_verified_pdf_is_imported(worker, monkeypatch):
    assert worker.run_once(today=TODAY) == "accepted"
    original = worker._read()
    link = {"id": "test-link", "app_key": "test-app", "path": "/test/example.pdf",
            "verifier": "dummy-verifier", "code": "dummy-code"}
    finished = []

    class DropboxFixture:
        downloads = 0
        available = False

        def stat(self):
            return {"size": len(PDF_B), "content_hash": hashlib.sha256(hashlib.sha256(PDF_B).digest()).hexdigest(),
                    "mtime": "2026-12-03T08:00:00Z", "id": "synthetic-dropbox", "rev": "test-revision"}

        def fetch(self, target):
            self.downloads += 1
            if not self.available:
                raise DropboxError("dropbox_auth")
            target.write_bytes(PDF_B)

    transport = DropboxFixture()
    monkeypatch.setattr("app.drive_sync.Rclone", lambda _: worker.transport)
    monkeypatch.setattr("app.drive_sync.Dropbox", lambda *_: transport)
    monkeypatch.setattr("app.drive_sync.exchange_code", lambda *_: ("synthetic-refresh", "synthetic-account"))
    monkeypatch.setattr("app.drive_sync.read_link_job", lambda _: None if finished else link)
    monkeypatch.setattr("app.drive_sync.finish_link_job", lambda _, ident, result: finished.append((ident, result)))

    config = worker.config
    with closing(SyncWorker(config, parser=worker.parser)) as switched:
        assert switched.run_once(today=TODAY) == "unavailable: dropbox_auth"
        assert config.destination.read_bytes() == PDF_A
        assert switched._read()["source"] == original["source"]
        private_file = config.rclone_config.parent / "schedule-dropbox.key"
        assert private_file.stat().st_mode & 0o777 == 0o600
        assert "synthetic-refresh" not in json.dumps(switched._read())
    assert finished == [("test-link", "connected")]

    transport.available = True
    with closing(SyncWorker(config, parser=worker.parser)) as restarted:
        assert restarted.run_once(today=TODAY) == "accepted"
        assert config.destination.read_bytes() == PDF_B
        assert restarted._read()["source"] != original["source"]
        assert "Планер (Dropbox)" in sync_status(config.database)
        assert restarted.run_once(today=TODAY) == "unchanged"
        assert transport.downloads == 2
        assert worker.parser.calls == 2


def test_failure_retains_good_file_and_pending_retries_without_download(worker):
    worker.run_once(today=TODAY)
    worker.transport.body = PDF_B
    worker.transport.modified = "2026-12-02T10:00:00Z"
    worker.parser.failing = True
    assert worker.run_once(today=TODAY) == "unavailable: parser"
    assert worker.config.destination.read_bytes() == PDF_A
    assert count_snapshots(worker) == 1
    first_outage = worker._read()["failure_since"]
    assert "недоступен с" in sync_status(worker.config.database)
    assert worker.run_once(today=TODAY) == "unavailable: parser"
    assert worker._read()["failure_since"] == first_outage
    assert worker.transport.downloads == 2
    worker.parser.failing = False
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.transport.downloads == 2
    assert worker.config.destination.read_bytes() == PDF_B
    assert "сбоев не зарегистрировано" in sync_status(worker.config.database)


def test_rejects_older_revision_even_after_failed_newer_revision(worker):
    worker.run_once(today=TODAY)
    worker.transport.modified = "2026-12-02T10:00:00Z"
    worker.transport.body = PDF_B
    worker.parser.failing = True
    worker.run_once(today=TODAY)
    worker.transport.modified = "2026-12-01T10:00:00Z"
    worker.transport.body = PDF_A
    assert worker.run_once(today=TODAY) == "unavailable: older_revision"
    assert worker.config.destination.read_bytes() == PDF_A


def test_source_changes_during_fetch_retries_instead_of_accepting_old_bytes(worker):
    def change():
        worker.transport.body = PDF_B
        worker.transport.modified = "2026-12-02T10:00:00Z"
        worker.transport.identity = "replacement"
    worker.transport.after_fetch = change
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.transport.downloads == 2
    assert worker.config.destination.read_bytes() == PDF_B
    assert worker.parser.calls == 1


def test_stable_drive_version_is_the_only_one_reconciled(worker):
    decoration = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 12, 12), False)
    decoration.clear_with(190)

    def pdf(text):
        with pymupdf.open() as document:
            page = _month(document)
            page.insert_text((490, 112), text, fontsize=9)
            page.insert_image(pymupdf.Rect(556, 103, 570, 117), pixmap=decoration)
            return document.tobytes()

    with worker.engine.begin() as connection:
        connection.execute(insert(Category.__table__).values(
            slug="synthetic", name="Synthetic", public_color="#123456", blocking=True,
            duration=30, before=0, after=0,
        ))
    worker.transport.body = pdf("09:00 Synthetic")
    newer = pdf("11:00 Synthetic")

    def parse(path, **window):
        worker.transport.body = newer
        worker.transport.modified = "2026-12-02T10:00:00Z"
        return analyze(path, **window)

    worker.parser = parse
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.run_once(today=TODAY) == "unchanged"
    assert worker.transport.downloads == 2
    with worker.engine.connect() as connection:
        rows = connection.execute(select(events.c.event_start)).scalars().all()
        assert [(start.date(), start.hour) for start in rows] == [(date(2027, 1, 1), 8)]
        assert connection.scalar(select(func.count()).select_from(pending).where(
            pending.c.kind == "ocr_add")) == 0
        assert connection.scalar(select(func.count()).select_from(notices).where(
            notices.c.key.like("sync-accepted:%"))) == 1


def test_each_actionable_review_is_notified_once_and_blank_cells_are_not(worker):
    with worker.engine.begin() as connection:
        connection.execute(insert(Category.__table__).values(
            slug="synthetic", name="Synthetic", public_color="#123456", blocking=True,
            duration=30, before=0, after=0,
        ))

    def parse(path, **window):
        cells = [
            {"date": "2027-01-01", "bbox": [0, 0, 200, 200], "spans": [],
             "ocr": sanitize_ocr(["09:00 Synthetic"])},
            {"date": "2027-01-02", "bbox": [0, 0, 200, 200],
             "spans": [{"text": "Unclear", "bbox": [10, 30, 140, 40], "visible": True}]},
            {"date": "2027-01-03", "bbox": [0, 0, 200, 200], "spans": [],
             "ocr": sanitize_ocr(["11:00 Synthetic"])},
            {"date": "2027-01-04", "bbox": [0, 0, 200, 200],
             "spans": [{"text": "10:30 Synthetic", "bbox": [10, 30, 140, 40], "visible": True}],
             "graphics": [{"kind": "fill-image", "bbox": [150, 30, 164, 44],
                           "fingerprint": "synthetic-decoration"}]},
            {"date": "2027-01-05", "bbox": [0, 0, 200, 200], "spans": [],
             "ocr": {"status": "uncertain"}},
        ]
        return {"cells": cells, "months": [], "page_count": 1}

    worker.parser = parse
    assert worker.run_once(today=TODAY) == "accepted"
    request_reprocess(worker.config.database)
    assert worker.run_once(today=TODAY) == "reprocessed"
    with worker.engine.connect() as connection:
        actionable = list(connection.scalars(select(pending.c.id).where(
            pending.c.kind == "ocr_add",
        )))
        note, = connection.scalars(select(pending.c.id).where(
            func.json_extract(pending.c.proposal, "$.reason") == "unresolved_native_note",
        ))
        assert len(actionable) == 2
        assert set(connection.scalars(select(notices.c.key).where(
            notices.c.key.like("planner-review:%"),
        ))) == {f"planner-review:{item}:{item}" for item in [*actionable, note]}
        start = connection.scalar(select(events.c.event_start))
        assert start == datetime(2027, 1, 4, 7, 30)


def test_matching_verified_pdf_backfills_scoped_preview_path_without_parsing(worker):
    assert worker.run_once(today=TODAY) == "accepted"
    with worker.engine.begin() as connection:
        data = json.loads(connection.scalar(select(state.c.data).where(state.c.id == 1)))
        del data["accepted"]["pdf_path"]
        connection.execute(update(state).where(state.c.id == 1).values(data=json.dumps(data)))
    assert worker.run_once(today=TODAY) == "unchanged"
    assert worker._read()["accepted"]["pdf_path"] == worker.config.destination.name
    assert worker.parser.calls == worker.transport.downloads == 1


def test_requested_reprocess_survives_failure_and_reuses_local_file(worker):
    assert worker.run_once(today=TODAY) == "accepted"
    assert "запрошен" in request_reprocess(worker.config.database)
    worker.parser.failing = True
    assert worker.run_once(today=TODAY) == "unavailable: parser"
    worker.parser.failing = False
    assert worker.run_once(today=TODAY) == "reprocessed"
    assert worker.run_once(today=TODAY) == "unchanged"
    assert worker.transport.downloads == 1
    assert worker.parser.calls == 3


def test_ocr_continue_reuses_only_definitive_results_and_new_config_bypasses_cache(worker, monkeypatch):
    settings = "ocr-a"
    monkeypatch.setattr("app.drive_sync.runtime_signature", lambda: settings)
    calls = []
    complete = {"status": "uncertain"}

    def parse(path, *, horizon_start, horizon_end, reuse_ocr=None):
        calls.append(reuse_ocr)
        unfinished = {"status": "deferred"} if len(calls) == 1 else complete
        return {"cells": [
            {"date": "2026-12-10", "ocr_key": "stable", "ocr": complete},
            {"date": "2026-12-11", "ocr_key": "later", "ocr": unfinished},
        ]}

    worker.parser = parse
    assert worker.run_once(today=TODAY) == "accepted"
    request_reprocess(worker.config.database)
    assert worker.run_once(today=TODAY) == "reprocessed"
    assert worker.run_once(today=TODAY) == "unchanged"
    settings = "ocr-b"
    assert worker.run_once(today=TODAY) == "reprocessed"
    assert worker.run_once(today=TODAY) == "unchanged"
    assert calls == [None, {"stable": complete}, None]
    assert worker.transport.downloads == 1

    worker.transport.body = PDF_B
    worker.transport.modified = "2026-12-02T10:00:00Z"
    assert worker.run_once(today=TODAY) == "accepted"
    assert calls[-1] == {"stable": complete, "later": complete}
    assert worker.run_once(today=TODAY) == "unchanged"
    assert len(calls) == 4 and worker.transport.downloads == 2


@pytest.mark.skipif(not os.environ.get("SCHEDULE_TEST_TESSERACT"), reason="Local Tesseract smoke not enabled")
def test_real_tesseract_sticker_only_changes_schedule_after_approval(worker, monkeypatch):
    monkeypatch.setenv("SCHEDULE_PLANNER_OCR", "1")
    monkeypatch.setenv("SCHEDULE_PLANNER_OCR_LANGUAGES", "eng")
    monkeypatch.setenv("SCHEDULE_PLANNER_TESSERACT", os.environ["SCHEDULE_TEST_TESSERACT"])
    if tessdata := os.environ.get("SCHEDULE_TEST_TESSDATA"):
        monkeypatch.setenv("SCHEDULE_PLANNER_TESSDATA", tessdata)
    with pymupdf.open() as graphic:
        page = graphic.new_page(width=145, height=38)
        page.insert_text((7, 27), "09:30 Lesson", fontsize=21, fontname="hebo")
        png = page.get_pixmap(matrix=pymupdf.Matrix(3, 3), colorspace=pymupdf.csGRAY).tobytes("png")
    with pymupdf.open() as document:
        _month(document).insert_image(pymupdf.Rect(490, 101, 565, 125), stream=png)
        worker.transport.body = document.tobytes()
    with worker.engine.begin() as connection:
        connection.execute(insert(Category.__table__).values(
            slug="lesson", name="Lesson", public_color="#123456", blocking=True,
            duration=30, before=0, after=0,
        ))
    worker.parser = analyze
    assert worker.run_once(today=TODAY) == "accepted"
    with worker.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(events)) == 0
        item = connection.scalar(select(pending.c.id).where(pending.c.kind == "ocr_add"))
        raw = connection.scalar(select(snapshots.c.result))
        assert "09:30 Lesson" not in raw
    assert item is not None
    resolve_pending(worker.config.database, item, "approve")
    assert worker.run_once(today=TODAY) == "unchanged"
    with worker.engine.connect() as connection:
        start = connection.scalar(select(events.c.event_start))
        assert (start.date(), start.hour, start.minute) == (date(2027, 1, 1), 6, 30)


def test_rename_before_state_commit_recovers_without_reprocessing(worker, monkeypatch):
    original = worker._save

    def crash(data, notice=None, **kwargs):
        if notice and notice[0].startswith("sync-accepted:"):
            raise OSError("synthetic crash")
        original(data, notice, **kwargs)

    monkeypatch.setattr(worker, "_save", crash)
    assert worker.run_once(today=TODAY) == "unavailable: storage"
    assert worker.config.destination.read_bytes() == PDF_A
    monkeypatch.setattr(worker, "_save", original)
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.transport.downloads == worker.parser.calls == 1


def test_horizon_rollover_reuses_pdf_but_creates_new_private_snapshot(worker):
    worker.run_once(today=TODAY)
    assert worker.run_once(today=date(2027, 1, 1)) == "accepted"
    assert worker.transport.downloads == 1
    assert worker.parser.calls == count_snapshots(worker) == 2
    assert horizon(TODAY) == (date(2026, 12, 1), date(2027, 2, 28))
    with worker.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(notices).where(
            notices.c.key.like("sync-accepted:%"))) == 1


def test_lock_isolated_by_database_and_manual_never_changes_drive_state(worker, tmp_path):
    with owner_lock(worker.config.database):
        assert worker.run_once(today=TODAY) == "unavailable: locked"
        with owner_lock(tmp_path / "other.sqlite3"):
            pass
    worker.run_once(today=TODAY)
    previous = worker._read()
    local = tmp_path / "manual.pdf"
    local.write_bytes(PDF_B)
    assert worker.run_once(today=TODAY, local=local) == "local snapshot accepted"
    assert worker._read() == previous
    assert worker.config.destination.read_bytes() == PDF_A
    assert count_snapshots(worker) == 2


def test_invalid_and_partial_exports_never_replace_good_file(worker):
    worker.run_once(today=TODAY)
    worker.transport.modified = "2026-12-02T10:00:00Z"
    worker.transport.body = b"not-a-pdf"
    assert worker.run_once(today=TODAY) == "unavailable: pdf"
    assert worker.config.destination.read_bytes() == PDF_A
    worker.transport.body = PDF_B

    def partial(path):
        path.write_bytes(PDF_B[:-5])
    worker.transport.fetch = partial
    assert worker.run_once(today=TODAY) == "unavailable: hash"
    assert worker.config.destination.read_bytes() == PDF_A


@pytest.mark.parametrize(("hashes", "expected"), [
    ({"MD5": "a" * 32}, "a" * 32),
    ({"md5": "A" * 32}, "a" * 32),
    ({"MD5": "a" * 32, "md5": "A" * 32}, "a" * 32),
    ({"MD5": "a" * 32, "md5": "b" * 32}, None),
    ({"sha1": "a" * 40}, None),
])
def test_rclone_uses_exact_single_object_and_suppresses_stderr(worker, tmp_path, capsys, hashes, expected):
    executable = tmp_path / "fake-rclone"
    executable.write_text(
        "#!/usr/bin/env python3\nimport json,sys\n"
        "assert sys.argv[1:3] == ['--config', sys.argv[2]]\n"
        "assert sys.argv[3:7] == ['lsjson','synthetic:one.pdf','--stat','--hash']\n"
        "assert sys.argv[7:] == ['--contimeout','5s','--timeout','15s','--retries','1','--low-level-retries','1',"
        "'--tpslimit','2','--tpslimit-burst','1','--use-json-log']\n"
        "print('SYNTHETIC PRIVATE STDERR', file=sys.stderr)\n"
        f"print(json.dumps({{'Size': 12, 'Hashes': {hashes!r}, 'ModTime': '2026-12-01T10:00:00Z', 'ID': 'id'}}))\n"
    )
    executable.chmod(0o700)
    config = SyncConfig(worker.config.database, worker.config.destination, "synthetic:one.pdf",
                        tmp_path / "isolated.conf", str(executable))
    if expected is None:
        with pytest.raises(SyncFailure, match="^metadata$"):
            Rclone(config).stat()
    else:
        metadata = Rclone(config).stat()
        assert (metadata["size"], metadata["md5"]) == (12, expected)
    assert "PRIVATE" not in repr(capsys.readouterr())


@pytest.mark.parametrize(("error", "code"), [
    ("googleapi: Error 403: Synthetic quota message, rateLimitExceeded", "rate_limited"),
    ("googleapi: Error 403: Synthetic quota message, userRateLimitExceeded", "rate_limited"),
    ("googleapi: Error 429: Synthetic text", "rate_limited"),
    ("googleapi: Error 403: Synthetic denial, insufficientPermissions", "drive_scope"),
    ("googleapi: Error 403: Synthetic permission, appNotAuthorizedToFile", "drive_file_permission"),
    ("googleapi: Error 403: Synthetic policy, domainPolicy", "drive_policy"),
    ("googleapi: Error 403: Synthetic API, SERVICE_DISABLED", "drive_api_disabled"),
    ("googleapi: Error 403: Synthetic quota, RESOURCE_EXHAUSTED", "rate_limited"),
    ("googleapi: Error 403: Synthetic quota, dailyLimitExceeded", "rate_limited"),
    ("googleapi: Error 403: Synthetic quota has been exceeded.", "rate_limited"),
    ("googleapi: Error 403: Synthetic quota\nReason: rateLimitExceeded, Message: Synthetic", "rate_limited"),
    ("token refresh failed: invalid_grant", "drive_auth"),
    ("googleapi: Error 503: Synthetic upstream unavailable", "drive_unavailable"),
    ("read response: context deadline exceeded", "drive_timeout"),
    ("network error 403; rate limit", None),
    ("unable to read response: connection reset by peer", "drive_network"),
    ("Get synthetic URL: x509: certificate signed by unknown authority", "drive_tls"),
    ("error: directory not found", "drive_not_found"),
    ("config file not found", "rclone_config"),
])
def test_rclone_classifies_quota_without_exposing_diagnostics(worker, tmp_path, capfd, error, code):
    executable = tmp_path / "fake-rclone"
    executable.write_text(
        "#!/usr/bin/env python3\nimport sys\n"
        f"print({json.dumps({'level': 'error', 'msg': 'PRIVATE SYNTHETIC ' + error})!r}, file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    executable.chmod(0o700)
    config = SyncConfig(worker.config.database, worker.config.destination, "synthetic:one.pdf",
                        tmp_path / "isolated.conf", str(executable))
    for operation, fallback in ((Rclone(config).stat, "drive_lookup_failed"),
                                (lambda: Rclone(config).fetch(tmp_path / "input.pdf"), "drive_download_failed")):
        with pytest.raises(SyncFailure, match=f"^{code or fallback}$"):
            operation()
    assert capfd.readouterr() == ("", "")


def test_rclone_streams_only_the_literal_pdf_to_staging(worker, tmp_path, capfd):
    executable = tmp_path / "fake-rclone"
    executable.write_text(
        "#!/usr/bin/env python3\nimport sys\n"
        "assert sys.argv[3:8] == ['cat', 'synthetic:', '--files-from-raw', '-', '--no-traverse']\n"
        "assert sys.stdin.buffer.read() == b'folder/one file.pdf\\n'\n"
        f"sys.stdout.buffer.write({PDF_A!r})\n"
        "print('PRIVATE SYNTHETIC', file=sys.stderr)\n"
    )
    executable.chmod(0o700)
    config = SyncConfig(worker.config.database, worker.config.destination, "synthetic:folder/one file.pdf",
                        tmp_path / "isolated.conf", str(executable))
    stage = tmp_path / "stage.pdf"
    Rclone(config).fetch(stage)
    assert stage.read_bytes() == PDF_A
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize(("remote_settings", "env_override", "uses_alias"), [
    ("type = drive\nscope = drive.readonly\n", None, True),
    ("type = drive\nroot_folder_id = synthetic\n", None, False),
    ("type = drive\nteam_drive = synthetic\n", None, False),
    ("type = drive\nresource_key = synthetic\n", None, False),
    ("type = drive\n", "RCLONE_CONFIG_SAMPLE_ROOT_FOLDER_ID", False),
    ("type = drive\n", "RCLONE_DRIVE_TEAM_DRIVE", False),
    ("type = local\n", None, False),
])
def test_drive_root_alias_avoids_api_lookup_without_overriding_scoped_remotes(
    worker, tmp_path, monkeypatch, remote_settings, env_override, uses_alias,
):
    profile = tmp_path / "synthetic.conf"
    profile.write_text("[sample]\n" + remote_settings)
    if env_override:
        monkeypatch.setenv(env_override, "synthetic")
    config = SyncConfig(worker.config.database, worker.config.destination, "sample:folder/one.pdf", profile)
    options = []

    def metadata(argv, **kwargs):
        assert argv[3:7] == ("lsjson", config.source, "--stat", "--hash")
        options.append(tuple(argv[argv.index("--use-json-log") + 1:]))
        return json.dumps({"Size": 5, "Hashes": {"MD5": "1" * 32}, "ID": "synthetic",
                           "ModTime": "2026-01-01T00:00:00Z"}).encode()

    monkeypatch.setattr("app.drive_sync._run", metadata)
    Rclone(config).stat()
    assert options == [("--drive-root-folder-id", "root") if uses_alias else ()]


@pytest.mark.parametrize("error", ["drive_not_found", "rate_limited", "drive_access"])
def test_root_alias_falls_back_only_on_missing_path(worker, tmp_path, monkeypatch, error):
    profile = tmp_path / "synthetic.conf"
    profile.write_text("[sample]\ntype = drive\n")
    config = SyncConfig(worker.config.database, worker.config.destination, "sample:folder/one.pdf", profile)
    modes = []

    def metadata(argv, **kwargs):
        alias = "--drive-root-folder-id" in argv
        modes.append(alias)
        if alias:
            raise SyncFailure(error)
        return json.dumps({"Size": 5, "Hashes": {"MD5": "1" * 32}, "ID": "synthetic",
                           "ModTime": "2026-01-01T00:00:00Z"}).encode()

    monkeypatch.setattr("app.drive_sync._run", metadata)
    transport = Rclone(config)
    if error == "drive_not_found":
        assert transport.stat()["id"] == transport.stat()["id"] == "synthetic"
        assert modes == [True, False, False]
    else:
        with pytest.raises(SyncFailure, match=f"^{error}$"):
            transport.stat()
        assert modes == [True]


@pytest.mark.parametrize(("code", "reason"), [
    ("rate_limited", "Google Drive ограничил запросы"),
    ("drive_access", "Google отклонил запрос"),
])
def test_drive_backoff_respects_persisted_retry_and_recovers_without_redownload(worker, monkeypatch, code, reason):
    clock = datetime(2030, 1, 1, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr("app.drive_sync.datetime", FrozenDateTime)
    assert worker.run_once(today=TODAY) == "accepted"
    real_stat = worker.transport.stat
    calls = 0

    def throttled():
        nonlocal calls
        calls += 1
        raise SyncFailure(code)

    monkeypatch.setattr(worker.transport, "stat", throttled)
    for count, delay in enumerate((120, 240, 480, 900, 900), start=1):
        assert worker.run_once(today=TODAY) == f"unavailable: {code}"
        clock += timedelta(seconds=delay - 1)
        with closing(SyncWorker(worker.config, transport=worker.transport)) as restarted:
            assert restarted.run_once(today=TODAY) == f"deferred: {code}"
        assert calls == count
        assert worker.config.destination.read_bytes() == PDF_A
        clock += timedelta(seconds=1)
    assert reason in sync_status(worker.config.database)
    with worker.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(notices).where(
            notices.c.key.like("sync-failure:%"))) == 1
    monkeypatch.setattr(worker.transport, "stat", real_stat)
    assert worker.run_once(today=TODAY) == "unchanged"
    assert "сбоев не зарегистрировано" in sync_status(worker.config.database)
    assert worker.transport.downloads == worker.parser.calls == 1


def test_parser_subprocess_rejects_truncated_pdf_and_accepts_real_synthetic_pdf(tmp_path):
    fitz = pytest.importorskip("pymupdf")
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "Synthetic non-calendar document")
    path = tmp_path / "synthetic.pdf"
    document.save(path)
    document.close()
    result = analyze(path, horizon_start=TODAY, horizon_end=date(2027, 2, 28))
    assert result["page_count"] == 1
    assert result["publication_allowed"] is False
    path.write_bytes(b"%PDF-1.7\ntruncated")
    with pytest.raises(SyncFailure, match="^parser$"):
        analyze(path, horizon_start=TODAY, horizon_end=date(2027, 2, 28))


def test_oversize_local_pdf_is_rejected_without_touching_tracking(worker, tmp_path):
    local = tmp_path / "oversize.pdf"
    with local.open("wb") as stream:
        stream.write(b"%PDF-")
        stream.truncate(pdf_max_bytes() + 1)
    assert worker.run_once(today=TODAY, local=local) == "unavailable: size"
    assert worker._read() == {}


def test_post_fetch_outage_reuses_pending_bytes(worker):
    worker.transport.after_fetch = lambda: setattr(worker.transport, "offline", True)
    assert worker.run_once(today=TODAY) == "unavailable: transport"
    worker.transport.offline = False
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.transport.downloads == worker.parser.calls == 1


def test_failure_notices_once_per_outage_and_recovery(worker):
    worker.transport.offline = True
    worker.run_once(today=TODAY)
    worker.run_once(today=TODAY)
    with worker.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(notices)) == 1
    worker.transport.offline = False
    worker.run_once(today=TODAY)
    worker.transport.offline = True
    worker.run_once(today=TODAY)
    with worker.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(notices).where(
            notices.c.key.like("sync-failure:%"))) == 2


def test_old_payloads_pruned_but_current_snapshot_and_hash_history_retained(worker, tmp_path):
    worker.run_once(today=TODAY)
    local = tmp_path / "manual.pdf"
    local.write_bytes(PDF_B)
    worker.run_once(today=TODAY, local=local)
    with worker.engine.begin() as connection:
        connection.execute(update(snapshots).values(analyzed_at="2020-01-01T00:00:00+00:00"))
    worker.run_once(today=TODAY)
    with worker.engine.connect() as connection:
        rows = connection.execute(select(snapshots.c.sha256, snapshots.c.result)).all()
    by_hash = dict(rows)
    assert by_hash[hashlib.sha256(PDF_A).hexdigest()] is not None
    assert by_hash[hashlib.sha256(PDF_B).hexdigest()] is None
    assert count_snapshots(worker) == 2


def test_unchanged_poll_never_reads_pdf_and_clears_outage(worker, monkeypatch):
    worker.run_once(today=TODAY)
    worker.transport.offline = True
    worker.run_once(today=TODAY)
    worker.transport.offline = False
    calls = worker.transport.stats

    def forbidden_read(_path):
        pytest.fail("unchanged protected PDF must not be rehashed")
    monkeypatch.setattr("app.drive_sync._hashes", forbidden_read)
    assert worker.run_once(today=TODAY) == "unchanged"
    assert worker.transport.stats == calls + 1
    assert worker._read()["failure_since"] is None


def test_changed_local_file_stamp_forces_content_verification(worker):
    worker.run_once(today=TODAY)
    worker.config.destination.write_bytes(PDF_B)
    assert worker.run_once(today=TODAY) == "unchanged"
    assert worker.config.destination.read_bytes() == PDF_A
    assert worker.transport.downloads == 2
    assert worker.parser.calls == 1


@pytest.mark.parametrize("source", [
    "--config:one.pdf", "synthetic:../one.pdf", "synthetic:folder/../one.pdf",
    "synthetic:folder//one.pdf", "synthetic:one.txt", "synthetic:folder/",
    "synthetic:*.pdf", "synthetic:--flag.pdf", ":one.pdf", "one.pdf",
    "synthetic:one.pdf\\nprivate", "synthetic:folder\\\\one.pdf",
])
def test_invalid_source_fails_before_transport(worker, source):
    config = SyncConfig(worker.config.database, worker.config.destination, source,
                        worker.config.rclone_config)
    other = SyncWorker(config, transport=worker.transport, parser=worker.parser)
    try:
        assert other.run_once(today=TODAY) == "unavailable: configuration"
        assert worker.transport.stats == worker.transport.downloads == 0
    finally:
        other.close()


def test_worker_real_parser_is_private_and_child_gets_only_allowed_environment(worker, monkeypatch, capsys):
    fitz = pytest.importorskip("pymupdf")
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "SYNTHETIC PRIVATE CONTENT")
    worker.transport.body = document.tobytes()
    document.close()
    worker.parser = analyze
    monkeypatch.setenv("SYNTHETIC_SECRET", "not-for-parser")
    monkeypatch.setenv("PYTHONPATH", str(Path.cwd()))
    monkeypatch.setenv("SCHEDULE_PLANNER_OCR", "1")
    monkeypatch.setenv("SCHEDULE_PLANNER_OCR_LANGUAGES", "eng")
    monkeypatch.setenv("SCHEDULE_PLANNER_TESSERACT", "/synthetic/missing-ocr")
    monkeypatch.setenv("SCHEDULE_PLANNER_OCR_UNKNOWN", "not-for-parser")
    original = subprocess.run
    environments = []

    def capture(*args, **kwargs):
        environments.append(kwargs["env"])
        return original(*args, **kwargs)
    monkeypatch.setattr("app.drive_sync.subprocess.run", capture)
    assert worker.run_once(today=TODAY) == "accepted"
    assert worker.transport.downloads == 1
    with worker.engine.connect() as connection:
        result = json.loads(connection.scalar(select(snapshots.c.result)))
    assert result["status"] == "pending"
    assert result["publication_allowed"] is result["deletion_allowed"] is False
    assert environments[0]["PYTHONPATH"] == os.environ["PYTHONPATH"]
    assert environments[0]["SCHEDULE_PDF_MAX_BYTES"] == str(pdf_max_bytes())
    assert "SYNTHETIC_SECRET" not in environments[0]
    assert environments[0]["SCHEDULE_PLANNER_OCR_LANGUAGES"] == "eng"
    assert environments[0]["SCHEDULE_PLANNER_TESSERACT"] == "/synthetic/missing-ocr"
    assert "SCHEDULE_PLANNER_OCR_UNKNOWN" not in environments[0]
    assert "SYNTHETIC PRIVATE CONTENT" not in repr(capsys.readouterr())


def test_cli_configuration_error_never_echoes_source_or_path(worker, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["drive_sync", "--once"])
    monkeypatch.setenv("SCHEDULE_RCLONE_SOURCE", "--SYNTHETIC-SECRET:one.pdf")
    monkeypatch.setenv("SCHEDULE_RCLONE_CONFIG", "SYNTHETIC-PRIVATE-CONFIG")
    monkeypatch.setenv("SCHEDULE_IMPORT_PDF", str(worker.config.destination))
    assert main() == 1
    captured = capsys.readouterr()
    assert "SYNTHETIC" not in captured.out + captured.err
    assert captured.err == "Planner sync unavailable: configuration\n"


def test_manual_cli_initializes_a_fresh_database_without_contacting_drive(tmp_path, monkeypatch):
    fitz = pytest.importorskip("pymupdf")
    file = tmp_path / "synthetic.pdf"
    with fitz.open() as document:
        document.new_page()
        document.save(file)
    database = tmp_path / "isolated" / "sample.sqlite3"
    monkeypatch.setenv("SCHEDULE_DB_PATH", str(database))
    for name in ("SCHEDULE_RCLONE_SOURCE", "SCHEDULE_RCLONE_CONFIG", "SCHEDULE_IMPORT_PDF"):
        monkeypatch.delenv(name, raising=False)
    result = subprocess.run(
        [sys.executable, "-m", "app.drive_sync", "--local", str(file)],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM planner_snapshots").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM drive_notices").fetchone() == (0,)


def test_polling_measures_sixty_seconds_from_start_of_check(worker, monkeypatch):
    remaining = []

    def sleep(seconds):
        remaining.append(seconds)
        raise KeyboardInterrupt

    marks = iter((1.0, 4.0))
    monkeypatch.setattr("app.drive_sync.time", type("Clock", (), {
        "monotonic": staticmethod(lambda: next(marks)),
        "sleep": staticmethod(sleep),
    }))
    monkeypatch.setattr("app.drive_sync.SyncConfig.from_env", lambda: worker.config)
    monkeypatch.setattr("app.drive_sync.SyncWorker", lambda config: worker)
    monkeypatch.setattr(worker, "run_once", lambda **kwargs: "unchanged")
    monkeypatch.setattr(sys, "argv", ["drive_sync"])
    assert main() == 0
    assert remaining == [57.0]
