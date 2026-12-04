import datetime as dt
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "infra" / "consume-worker-release.py"
spec = importlib.util.spec_from_file_location("consume_worker_release", SCRIPT)
consumer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(consumer)
REVISION = "a" * 40


@pytest.fixture
def sandbox(tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    receiver_lock = tmp_path / "receive.lock"
    receiver_lock.touch(mode=0o600)
    key = tmp_path / "signing-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "allowed_signers"
    signers.write_text("schedule-worker-ci " + key.with_suffix(".pub").read_text())
    signers.chmod(0o600)
    calls = tmp_path / "calls.jsonl"
    activator = tmp_path / "activate.py"
    activator.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, hashlib, json, os, pathlib, sys\n"
        f"lock = open({str(receiver_lock)!r}, 'rb')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "artifact = pathlib.Path(sys.argv[3])\n"
        "assert artifact.is_absolute()\n"
        f"assert artifact.parent.parent == pathlib.Path({str(tmp_path / 'state')!r})\n"
        "assert artifact.parent.stat().st_mode & 0o077 == 0\n"
        "assert hashlib.sha256(artifact.read_bytes()).hexdigest() == sys.argv[2]\n"
        "if len(sys.argv) == 6:\n"
        "    image = pathlib.Path(sys.argv[5])\n"
        "    assert image.is_absolute() and image.parent == artifact.parent\n"
        "    assert hashlib.sha256(image.read_bytes()).hexdigest() == sys.argv[4]\n"
        f"with open({str(calls)!r}, 'a') as output:\n"
        "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"sys.exit(1 if pathlib.Path({str(tmp_path / 'fail')!r}).exists() else 0)\n"
    )
    activator.chmod(0o700)
    args = SimpleNamespace(incoming=str(incoming), receiver_lock=str(receiver_lock),
                           state_dir=str(tmp_path / "state"), allowed_signers=str(signers),
                           activator=str(activator), app_activator=None)
    return SimpleNamespace(root=tmp_path, incoming=incoming, key=key, args=args, calls=calls)


def bundle(sandbox, *, revision=REVISION, filename=None, run=1, attempt=1, age=0,
           manifest_changes=None, change=None, app=False):
    inner = b"sandbox worker artifact; never executed"
    image = b"sandbox image artifact; never loaded"
    timestamp = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age)
    manifest = {
        "kind": "schedule-worker-v1", "repo": "VeraIrvin/portfolio", "revision": revision,
        "run": run, "attempt": attempt, "created_at": timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sha256": hashlib.sha256(inner).hexdigest(),
    }
    if app:
        manifest.update(kind="schedule-app-v1", image_sha256=hashlib.sha256(image).hexdigest())
    manifest.update(manifest_changes or {})
    manifest_file = sandbox.root / "manifest.json"
    manifest_file.write_bytes(json.dumps(manifest).encode())
    signature = manifest_file.with_suffix(".json.sig")
    signature.unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", consumer.NAMESPACE,
                    "-f", str(sandbox.key), str(manifest_file)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    entries = [("manifest.json", manifest_file.read_bytes()),
               ("manifest.json.sig", signature.read_bytes()), ("worker.tar.gz", inner)]
    if app:
        entries.append(("image.tar", image))
    if change:
        entries = change(entries)
    path = sandbox.incoming / f"{filename or revision}.tar"
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


def calls(sandbox):
    if not sandbox.calls.exists():
        return []
    return [json.loads(line) for line in sandbox.calls.read_text().splitlines()]


def test_signed_intake_uses_private_inner_and_releases_receiver_lock(sandbox):
    upload = bundle(sandbox)
    assert consumer.consume(sandbox.args) == 0
    recorded = calls(sandbox)
    assert len(recorded) == 1
    assert recorded[0][0] == REVISION
    assert recorded[0][1] == hashlib.sha256(b"sandbox worker artifact; never executed").hexdigest()
    assert not Path(recorded[0][2]).exists()
    assert not upload.exists()
    assert not list(Path(sandbox.args.state_dir).glob("release-*"))
    assert json.loads((Path(sandbox.args.state_dir) / "state.json").read_text())["status"] == "completed"
    assert consumer.consume(sandbox.args) == 0
    assert len(calls(sandbox)) == 1


def test_idle_and_manual_archives_are_silent_and_untouched(sandbox, capsys):
    assert consumer.consume(sandbox.args) == 0
    manual = sandbox.incoming / f"{REVISION}.tar"
    with tarfile.open(manual, "w") as archive:
        info = tarfile.TarInfo("backend/app/manual.py")
        archive.addfile(info, io.BytesIO())
    original = manual.read_bytes()
    for _ in range(2):
        assert consumer.consume(sandbox.args) == 0
        assert manual.read_bytes() == original
    assert capsys.readouterr().err == ""
    assert not calls(sandbox)


@pytest.mark.parametrize("mutation", [
    lambda entries: [(name, data + b"forged" if name == "manifest.json" else data) for name, data in entries],
    lambda entries: [(name, b"forged signature" if name.endswith(".sig") else data) for name, data in entries],
    lambda entries: [(name, b"different worker" if name == "worker.tar.gz" else data) for name, data in entries],
    lambda entries: entries + [("../escaped", b"payload")],
    lambda entries: entries + [entries[0]],
])
def test_untrusted_or_mismatched_archives_never_activate(sandbox, mutation, capsys):
    upload = bundle(sandbox, change=mutation)
    assert consumer.consume(sandbox.args) == 1
    assert not calls(sandbox)
    assert upload.exists()
    assert not (sandbox.root / "escaped").exists()
    assert capsys.readouterr().err == "Worker release rejected\n"
    assert not list(Path(sandbox.args.state_dir).glob("release-*"))


@pytest.mark.parametrize("options", [
    {"filename": "b" * 40}, {"age": 7 * 86400 + 60}, {"age": -600},
    {"manifest_changes": {"attempt": True}}, {"manifest_changes": {"repo": "other/repo"}},
    {"manifest_changes": {"extra": "not allowed"}},
])
def test_signed_but_out_of_contract_releases_do_not_activate(sandbox, options):
    upload = bundle(sandbox, **options)
    assert consumer.consume(sandbox.args) == 1
    assert upload.exists()
    assert not calls(sandbox)


def test_completed_runs_and_older_creation_times_cannot_replay(sandbox):
    bundle(sandbox, run=10)
    assert consumer.consume(sandbox.args) == 0
    bundle(sandbox, run=10, attempt=2)
    assert consumer.consume(sandbox.args) == 0
    bundle(sandbox, run=9)
    assert consumer.consume(sandbox.args) == 0
    bundle(sandbox, run=11, age=60)
    assert consumer.consume(sandbox.args) == 0
    assert len(calls(sandbox)) == 1
    bundle(sandbox, run=11)
    assert consumer.consume(sandbox.args) == 0
    assert len(calls(sandbox)) == 2


def test_failed_activation_is_durable_and_not_retried(sandbox, capsys):
    (sandbox.root / "fail").touch()
    bundle(sandbox, run=3)
    assert consumer.consume(sandbox.args) == 1
    assert capsys.readouterr().err == "Worker activation failed\n"
    state_file = Path(sandbox.args.state_dir) / "state.json"
    assert json.loads(state_file.read_text())["status"] == "failed"
    (sandbox.root / "fail").unlink()
    bundle(sandbox, run=3, attempt=2)
    assert consumer.consume(sandbox.args) == 0
    assert len(calls(sandbox)) == 1
    assert not list(Path(sandbox.args.state_dir).glob("release-*"))


def test_pending_state_after_crash_prevents_retry(sandbox):
    bundle(sandbox, run=5)
    state_dir = Path(sandbox.args.state_dir)
    state_dir.mkdir(mode=0o700)
    consumer.save_state(state_dir, {"run": 5, "revision": REVISION,
                                   "created_at": "2026-01-01T00:00:00Z"}, "pending")
    assert consumer.consume(sandbox.args) == 0
    assert not calls(sandbox)


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_nonregular_uploads_are_not_followed_or_opened_blocking(sandbox, kind):
    upload = sandbox.incoming / f"{REVISION}.tar"
    target = sandbox.root / "outside"
    target.write_bytes(b"outside data")
    if kind == "symlink":
        upload.symlink_to(target)
    else:
        os.mkfifo(upload)
    assert consumer.consume(sandbox.args) == 1
    assert target.read_bytes() == b"outside data"
    assert not calls(sandbox)


def test_consumer_lock_allows_only_one_tick(sandbox):
    bundle(sandbox)
    state_dir = Path(sandbox.args.state_dir)
    state_dir.mkdir(mode=0o700)
    with (state_dir / "consume.lock").open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert consumer.consume(sandbox.args) == 0
    assert not calls(sandbox)
    assert consumer.consume(sandbox.args) == 0
    assert len(calls(sandbox)) == 1


def test_corrupt_state_fails_closed(sandbox):
    bundle(sandbox)
    state_dir = Path(sandbox.args.state_dir)
    state_dir.mkdir(mode=0o700)
    (state_dir / "state.json").write_text("not JSON")
    with pytest.raises(ValueError):
        consumer.consume(sandbox.args)
    assert not calls(sandbox)


def test_source_replacement_during_verification_is_not_deleted(sandbox, monkeypatch):
    upload = bundle(sandbox)
    original_verify = consumer.verify

    def replace_source(stage, revision, signers):
        manifest = original_verify(stage, revision, signers)
        replacement = sandbox.incoming / "replacement"
        replacement.write_bytes(b"replacement must survive")
        replacement.replace(upload)
        return manifest

    monkeypatch.setattr(consumer, "verify", replace_source)
    assert consumer.consume(sandbox.args) == 1
    assert upload.read_bytes() == b"replacement must survive"
    assert not calls(sandbox)


def test_oversized_metadata_is_rejected_without_activation(sandbox):
    bundle(sandbox, change=lambda entries: [
        (name, b"x" * 4097 if name == "manifest.json" else data) for name, data in entries
    ])
    assert consumer.consume(sandbox.args) == 1
    assert not calls(sandbox)


def test_durable_reservation_precedes_process_launch(sandbox, monkeypatch):
    bundle(sandbox, run=7)
    original_run = consumer.subprocess.run

    def launch(command, **kwargs):
        if command[0] == sandbox.args.activator:
            state = json.loads((Path(sandbox.args.state_dir) / "state.json").read_text())
            assert state["run"] == 7 and state["status"] == "pending"
            raise OSError("sandbox launch failure")
        return original_run(command, **kwargs)

    monkeypatch.setattr(consumer.subprocess, "run", launch)
    assert consumer.consume(sandbox.args) == 1
    bundle(sandbox, run=7, attempt=2)
    assert consumer.consume(sandbox.args) == 0
    assert not calls(sandbox)


def test_signed_app_uses_only_configured_app_activator(sandbox):
    sandbox.args.app_activator = sandbox.args.activator
    sandbox.args.activator = str(sandbox.root / "must-not-run-worker")
    upload = bundle(sandbox, app=True, run=12)
    assert consumer.consume(sandbox.args) == 0
    recorded = calls(sandbox)
    assert len(recorded) == 1
    assert recorded[0][:2] == [
        REVISION, hashlib.sha256(b"sandbox worker artifact; never executed").hexdigest()
    ]
    assert recorded[0][3] == hashlib.sha256(b"sandbox image artifact; never loaded").hexdigest()
    assert Path(recorded[0][2]).name == "worker.tar.gz"
    assert Path(recorded[0][4]).name == "image.tar"
    assert not Path(recorded[0][2]).exists()
    assert not Path(recorded[0][4]).exists()
    assert not upload.exists()
    state = json.loads((Path(sandbox.args.state_dir) / "state.json").read_text())
    assert state["run"] == 12 and state["revision"] == REVISION and state["status"] == "completed"


def test_app_disabled_never_falls_back_to_worker(sandbox):
    upload = bundle(sandbox, app=True, run=10)
    assert consumer.consume(sandbox.args) == 1
    assert upload.exists()
    assert not calls(sandbox)
    assert not (Path(sandbox.args.state_dir) / "state.json").exists()
    bundle(sandbox, run=1)
    assert consumer.consume(sandbox.args) == 0
    assert len(calls(sandbox)) == 1


@pytest.mark.parametrize("options", [
    {"change": lambda entries: [(n, b"wrong image" if n == "image.tar" else d) for n, d in entries]},
    {"change": lambda entries: [(n, b"wrong worker" if n == "worker.tar.gz" else d) for n, d in entries]},
    {"change": lambda entries: [(n, b"wrong signature" if n.endswith(".sig") else d) for n, d in entries]},
    {"change": lambda entries: entries[:-1]},
    {"change": lambda entries: entries + [("REVISION", REVISION.encode())]},
    {"change": lambda entries: entries + [entries[-1]]},
    {"change": lambda entries: entries[:2] + entries[2:][::-1]},
    {"manifest_changes": {"kind": "schedule-worker-v1"}},
    {"manifest_changes": {"image_sha256": "0" * 64}},
    {"manifest_changes": {"image_sha256": True}},
    {"manifest_changes": {"extra": "not allowed"}},
    {"filename": "b" * 40},
])
def test_invalid_full_releases_never_activate(sandbox, options):
    sandbox.args.app_activator = sandbox.args.activator
    upload = bundle(sandbox, app=True, **options)
    assert consumer.consume(sandbox.args) == 1
    assert upload.exists()
    assert not calls(sandbox)
    assert not (Path(sandbox.args.state_dir) / "state.json").exists()
    assert not list(Path(sandbox.args.state_dir).glob("release-*"))


def test_worker_manifest_cannot_smuggle_image(sandbox):
    sandbox.args.app_activator = sandbox.args.activator
    upload = bundle(sandbox, change=lambda entries: entries + [("image.tar", b"unbound image")])
    assert consumer.consume(sandbox.args) == 1
    assert upload.exists()
    assert not calls(sandbox)


@pytest.mark.parametrize("bound", ["image", "total"])
def test_full_release_size_limits_reject_without_activation(sandbox, monkeypatch, bound):
    sandbox.args.app_activator = sandbox.args.activator
    upload = bundle(sandbox, app=True)
    if bound == "image":
        monkeypatch.setitem(consumer.LIMITS, "image.tar", 1)
    else:
        monkeypatch.setattr(consumer, "MAX_OUTER", upload.stat().st_size - 1)
    assert consumer.consume(sandbox.args) == (1 if bound == "image" else 0)
    assert upload.exists()
    assert not calls(sandbox)
    assert not (Path(sandbox.args.state_dir) / "state.json").exists()


def test_worker_and_app_share_monotonic_replay_ledger(sandbox):
    sandbox.args.app_activator = sandbox.args.activator
    bundle(sandbox, run=10)
    assert consumer.consume(sandbox.args) == 0
    for options in ({"run": 10, "attempt": 2}, {"run": 9}, {"run": 11, "age": 60}):
        bundle(sandbox, app=True, **options)
        assert consumer.consume(sandbox.args) == 0
    assert len(calls(sandbox)) == 1
    bundle(sandbox, app=True, run=11)
    assert consumer.consume(sandbox.args) == 0
    bundle(sandbox, run=11, attempt=3)
    assert consumer.consume(sandbox.args) == 0
    assert [len(call) for call in calls(sandbox)] == [3, 5]


def test_failed_app_activation_is_committed_before_launch_and_not_retried(sandbox, monkeypatch):
    sandbox.args.app_activator = sandbox.args.activator
    bundle(sandbox, app=True, run=17)
    original_run = consumer.subprocess.run

    def launch(command, **kwargs):
        if command[0] == sandbox.args.app_activator:
            state = json.loads((Path(sandbox.args.state_dir) / "state.json").read_text())
            assert state["run"] == 17 and state["revision"] == REVISION and state["status"] == "pending"
            assert len(command) == 6
            raise OSError("sandbox app launch failure")
        return original_run(command, **kwargs)

    monkeypatch.setattr(consumer.subprocess, "run", launch)
    assert consumer.consume(sandbox.args) == 1
    bundle(sandbox, app=True, run=17, attempt=2)
    assert consumer.consume(sandbox.args) == 0
    bundle(sandbox, run=17, attempt=3)
    assert consumer.consume(sandbox.args) == 0
    assert not calls(sandbox)
