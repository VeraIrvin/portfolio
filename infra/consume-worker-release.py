#!/usr/bin/env python3
"""Consume signed worker and app releases; installed independently of uploaded code."""

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_INNER = 256 * 1024 * 1024
MAX_IMAGE = 1200 * 1024 * 1024
MAX_OUTER = 2 * 1024 * 1024 * 1024
LIMITS = {"manifest.json": 4096, "manifest.json.sig": 16384,
          "worker.tar.gz": MAX_INNER, "image.tar": MAX_IMAGE}
ENTRY_ORDER = tuple(LIMITS)
DIGEST = re.compile(r"[0-9a-f]{64}")
NAMESPACE = "schedule-worker-release-v1"


class Rejected(Exception):
    pass


def open_regular(path, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Rejected()
    return os.fdopen(fd, "rb")


def trusted_file(path):
    stream = open_regular(path)
    info = os.fstat(stream.fileno())
    if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
        stream.close()
        raise Rejected()
    return stream


def copy_bounded(source, target, limit):
    total = 0
    while chunk := source.read(min(1024 * 1024, limit - total + 1)):
        total += len(chunk)
        if total > limit:
            raise Rejected()
        target.write(chunk)


def octal(raw):
    value = raw.rstrip(b"\0 ").lstrip(b" ")
    if not value or any(c not in b"01234567" for c in value):
        raise Rejected()
    return int(value, 8)


def unpack(source, stage):
    """Write only fixed, bounded regular entries into private staging."""
    seen = set()
    while True:
        header = source.read(512)
        if header == bytes(512):
            if source.read(512) != bytes(512) or any(source.read(65536)) or source.read(1):
                raise Rejected()
            break
        if len(header) != 512:
            raise Rejected()
        name_bytes = header[:100].split(b"\0", 1)[0]
        # Manual bootstrap archives are not this channel. Leave them alone.
        if not seen and name_bytes != b"manifest.json":
            return False
        try:
            name = name_bytes.decode("ascii")
        except UnicodeError:
            raise Rejected() from None
        if (len(seen) >= len(ENTRY_ORDER) or name != ENTRY_ORDER[len(seen)]
                or header[156:157] not in (b"0", b"\0")
                or header[257:265] != b"ustar\0" + b"00"
                or any(header[157:257]) or any(header[345:500])):
            raise Rejected()
        if octal(header[148:156]) != sum(header[:148]) + 256 + sum(header[156:]):
            raise Rejected()
        size = octal(header[124:136])
        if size > LIMITS[name]:
            raise Rejected()
        with (stage / name).open("xb") as target:
            remaining = size
            while remaining:
                chunk = source.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise Rejected()
                target.write(chunk)
                remaining -= len(chunk)
        padding = source.read((-size) % 512)
        if len(padding) != (-size) % 512 or any(padding):
            raise Rejected()
        seen.add(name)
    if "manifest.json" not in seen:
        return False
    if seen not in (set(ENTRY_ORDER[:3]), set(ENTRY_ORDER)):
        raise Rejected()
    return True


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Rejected()
        result[key] = value
    return result


def verify(stage, revision, signers):
    manifest_bytes = (stage / "manifest.json").read_bytes()
    with trusted_file(signers) as source, (stage / "allowed_signers").open("xb") as target:
        copy_bounded(source, target, 65536)
    result = subprocess.run(
        ["ssh-keygen", "-Y", "verify", "-f", str(stage / "allowed_signers"),
         "-I", "schedule-worker-ci", "-n", NAMESPACE, "-s", str(stage / "manifest.json.sig")],
        input=manifest_bytes, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=30, check=False,
    )
    if result.returncode:
        raise Rejected()
    manifest = json.loads(manifest_bytes, object_pairs_hook=unique_object)
    if not isinstance(manifest, dict):
        raise Rejected()
    app = manifest.get("kind") == "schedule-app-v1"
    fields = {"kind", "repo", "revision", "run", "attempt", "created_at", "sha256"}
    if app:
        fields.add("image_sha256")
    if set(manifest) != fields or (stage / "image.tar").exists() != app:
        raise Rejected()
    if (manifest["kind"] not in ("schedule-worker-v1", "schedule-app-v1")
            or manifest["repo"] != "VeraIrvin/portfolio"
            or manifest["revision"] != revision
            or any(type(manifest[k]) is not int or manifest[k] <= 0 for k in ("run", "attempt"))
            or any(not isinstance(manifest[k], str) or not DIGEST.fullmatch(manifest[k])
                   for k in (("sha256", "image_sha256") if app else ("sha256",)))):
        raise Rejected()
    timestamp = manifest["created_at"]
    if not isinstance(timestamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", timestamp):
        raise Rejected()
    created = dt.datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    age = (dt.datetime.now(dt.UTC) - created).total_seconds()
    if age < -300 or age > 7 * 86400:
        raise Rejected()
    artifacts = [("worker.tar.gz", "sha256")]
    if app:
        artifacts.append(("image.tar", "image_sha256"))
    for name, field in artifacts:
        with (stage / name).open("rb") as artifact:
            digest = hashlib.file_digest(artifact, "sha256").hexdigest()
        if digest != manifest[field]:
            raise Rejected()
    return manifest


def save_state(directory, manifest, status):
    state = {k: manifest[k] for k in ("run", "created_at", "revision")}
    state["status"] = status
    temporary = directory / "state.next"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, directory / "state.json")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return state


def load_state(directory):
    try:
        with open_regular(directory / "state.json") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise Rejected()
        state = json.loads(raw)
        if (not isinstance(state, dict)
                or set(state) != {"run", "created_at", "revision", "status"}
                or type(state["run"]) is not int or state["run"] <= 0
                or not isinstance(state["created_at"], str)
                or state["status"] not in ("pending", "completed", "failed")):
            raise Rejected()
        return state
    except FileNotFoundError:
        return None


def consume(args):
    directory = Path(args.state_dir).absolute()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Rejected()
    lock_fd = os.open(directory / "consume.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "wb") as consumer_lock:
        if not stat.S_ISREG(os.fstat(consumer_lock.fileno()).st_mode):
            raise Rejected()
        try:
            fcntl.flock(consumer_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        state = load_state(directory)
        incoming_fd = os.open(args.incoming, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        failed = False
        try:
            names = sorted(n for n in os.listdir(incoming_fd) if re.fullmatch(r"[0-9a-f]{40}\.tar", n))
            for name in names:
                with tempfile.TemporaryDirectory(prefix="release-", dir=directory) as temporary:
                    stage = Path(temporary)
                    try:
                        with open_regular(args.receiver_lock) as receiver_lock:
                            fcntl.flock(receiver_lock, fcntl.LOCK_EX)
                            with open_regular(name, dir_fd=incoming_fd) as source:
                                original = os.fstat(source.fileno())
                                if original.st_size > MAX_OUTER:
                                    continue
                                if not unpack(source, stage):
                                    continue
                            manifest = verify(stage, name[:-4], args.allowed_signers)
                            app = manifest["kind"] == "schedule-app-v1"
                            if app and not args.app_activator:
                                raise Rejected()
                            # Remove only the inode copied while holding the receiver's publication lock.
                            current = os.stat(name, dir_fd=incoming_fd, follow_symlinks=False)
                            if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                                raise Rejected()
                            os.unlink(name, dir_fd=incoming_fd)
                        if state and (manifest["run"] <= state["run"]
                                      or manifest["created_at"] < state["created_at"]):
                            continue
                        activator = Path(args.app_activator if app else args.activator).absolute()
                        with trusted_file(activator) as trusted:
                            if not os.fstat(trusted.fileno()).st_mode & 0o111:
                                raise Rejected()
                        command = [str(activator), manifest["revision"], manifest["sha256"],
                                   str(stage / "worker.tar.gz")]
                        if app:
                            command.extend([manifest["image_sha256"], str(stage / "image.tar")])
                        # Commit before invocation: crash/failure must never retry this run.
                        state = save_state(directory, manifest, "pending")
                        result = subprocess.run(
                            command, check=False,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
                        state = save_state(directory, manifest, "completed" if result.returncode == 0 else "failed")
                        if result.returncode:
                            failed = True
                            print(("App" if app else "Worker") + " activation failed", file=sys.stderr)
                        else:
                            print(("App" if app else "Worker") + " activation completed: " + manifest["revision"])
                    except (Rejected, OSError, ValueError, RecursionError, subprocess.SubprocessError):
                        failed = True
                        print("Worker release rejected", file=sys.stderr)
        finally:
            os.close(incoming_fd)
        return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incoming", default="/var/lib/schedule-upload/incoming")
    parser.add_argument("--receiver-lock", default="/var/lib/schedule-upload/ops/receive.lock")
    parser.add_argument("--state-dir", default="/opt/schedule/runtime/ops/worker-auto-state")
    parser.add_argument("--allowed-signers", default="/opt/schedule/runtime/ops/worker-auto/allowed_signers")
    parser.add_argument("--activator", default="/opt/schedule/runtime/ops/worker-auto/activate-worker.sh")
    parser.add_argument("--app-activator", help="Trusted preinstalled full app activator (disabled by default)")
    try:
        return consume(parser.parse_args())
    except (Rejected, OSError, ValueError, RecursionError):
        print("Worker consumer unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
