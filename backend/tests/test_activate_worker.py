import hashlib
import json
import os
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest

ACTIVATOR = Path(__file__).resolve().parents[2] / "infra/activate-worker.sh"
REVISION = "a" * 40


@pytest.mark.parametrize("mini_ready", [True, False])
def test_worker_cutover_preserves_live_web_and_restores_worker_on_failed_smoke(tmp_path, mini_ready):
    runtime = tmp_path / "runtime"
    ops = runtime / "ops"
    releases = runtime / "worker-releases"
    data = runtime / "data"
    previous = releases / "previous"
    bins = tmp_path / "bin"
    packed = tmp_path / "packed"
    for path in (ops, data, previous / "worker/bin", bins, packed / "worker/bin", packed / "backend"):
        path.mkdir(parents=True, exist_ok=True)
    for path in (previous / "worker/bin/drive-worker", packed / "worker/bin/drive-worker"):
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
    (releases / "current").symlink_to("previous")
    (packed / "REVISION").write_text(REVISION + "\n")
    (ops / "check-worker-host.py").write_text("pass\n")
    (ops / "sqlite-backup.py").write_text(
        'print("schedule-daily-20260101T000000000000Z-00000000000000000000000000000000.sqlite3")\n',
    )
    database = data / "schedule.sqlite3"
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE drive_sync_state(id INTEGER PRIMARY KEY,data);
            CREATE TABLE planner_snapshots(sha256,horizon_start,horizon_end,result);
            CREATE TABLE calendar_settings(id,published);
            INSERT INTO calendar_settings VALUES(1,1);
        """)
        lo, hi = "2031-02-01", "2031-04-30"
        state = {"accepted": {"recognition_version": 3, "sha256": "synthetic", "horizon": [lo, hi]}}
        db.execute("INSERT INTO drive_sync_state VALUES(1,?)", (json.dumps(state),))
        payload = {"recognition_input_version": 3, "cells": [{"month": "2031-02"}]}
        db.execute("INSERT INTO planner_snapshots VALUES(?,?,?,?)", ("synthetic", lo, hi, json.dumps(payload)))
    trace = tmp_path / "trace"
    trace.touch()
    commands = r'''#!/bin/bash
set -eu
case ${0##*/} in
  systemctl)
    echo "${1:-}:${2:-}" >> "$TRACE"
    if [[ $1 == start ]]; then
      python3 -c 'import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute("DELETE FROM drive_sync_state WHERE id=2"); db.commit()' "$DB"
    fi;;
  docker) printf 'web true original\nbot true original\nrelay true original\n';;
  curl) case "$*" in */api/owner/calendar) printf 401;; */mini/) printf '%s' "$MINI_STATUS";; *) printf 200;; esac;;
  setpriv) shift 3; exec "$@";;
  chown) :;;
  install) out=(); while (($#)); do case "$1" in -o|-g) shift 2;; *) out+=("$1"); shift;; esac; done; exec /usr/bin/install "${out[@]}";;
esac
'''
    for name in ("systemctl", "docker", "curl", "setpriv", "chown", "install"):
        path = bins / name
        path.write_text(commands)
        path.chmod(0o700)
    archive = tmp_path / "worker.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("REVISION", "worker", "backend"):
            tar.add(packed / name, arcname=name)
    script = (ACTIVATOR.read_text().replace("base=/opt/schedule/runtime", f"base='{runtime}'")
              .replace("$EUID == 0", "1 == 1"))
    result = subprocess.run(
        ["bash", "-c", script, "test", REVISION, hashlib.sha256(archive.read_bytes()).hexdigest(), str(archive)],
        env=dict(os.environ, PATH=f"{bins}:{os.environ['PATH']}", TRACE=str(trace), DB=str(database),
                 MINI_STATUS="200" if mini_ready else "503"),
        capture_output=True, timeout=8, check=False,
    )
    assert (result.returncode == 0) is mini_ready, result.stderr
    assert os.readlink(releases / "current") == (REVISION if mini_ready else "previous")
    mutations = [line for line in trace.read_text().splitlines() if line.startswith(("stop:", "start:"))]
    assert mutations == ["stop:schedule-drive.service", "start:schedule-drive.service"] * (1 if mini_ready else 2)
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT published FROM calendar_settings").fetchone() == (1,)
        assert db.execute("SELECT id FROM drive_sync_state").fetchall() == [(1,)]
