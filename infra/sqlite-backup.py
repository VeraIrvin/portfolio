#!/usr/bin/env python3
"""Offline restore and WAL-safe online snapshots; never run application migrations."""

import argparse
import hashlib
import os
import re
import signal
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

TIMEOUT_SECONDS = 10
DAILY_NAME = re.compile(r"schedule-daily-\d{8}T\d{12}Z-[0-9a-f]{32}\.sqlite3\Z")
SIDECARS = ("-wal", "-shm", "-journal")


def plain_path(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    for component in (path, *path.parents):
        if component.is_symlink():
            raise ValueError("symlink")
    return path


def source_path(path: Path) -> Path:
    path = plain_path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size < 100:
        raise ValueError("not a database")
    for suffix in SIDECARS:
        sidecar = Path(str(path) + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
            raise ValueError("invalid sidecar")
    return path


def private_directory(path: Path, *, create: bool) -> Path:
    path = plain_path(path)
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("directory must be private")
    return path


def absent_target(path: Path) -> None:
    for candidate in (path, *(Path(str(path) + suffix) for suffix in SIDECARS)):
        if os.path.lexists(candidate):
            raise FileExistsError("target occupied")


def tick(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("deadline")


@contextmanager
def bounded():
    def expired(_signum, _frame):
        raise TimeoutError("deadline")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT_SECONDS)
    try:
        yield time.monotonic() + TIMEOUT_SECONDS
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def connect_readonly(path: Path, deadline: float) -> sqlite3.Connection:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    return connection


def verify(connection: sqlite3.Connection, deadline: float) -> None:
    tick(deadline)
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("integrity")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("foreign keys")
    tick(deadline)


def schema_fingerprint(connection: sqlite3.Connection) -> str:
    definitions = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    versions = (
        connection.execute("SELECT version_num FROM alembic_version ORDER BY version_num").fetchall()
        if any(row[:2] == ("table", "alembic_version") for row in definitions) else []
    )
    return hashlib.sha256(repr((definitions, versions)).encode()).hexdigest()


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot(source: Path, target: Path, deadline: float, *, verify_source: bool) -> None:
    absent_target(target)
    fd, temporary_name = tempfile.mkstemp(prefix=".schedule-backup-", dir=target.parent)
    temporary = Path(temporary_name)
    os.close(fd)
    try:
        with closing(connect_readonly(source, deadline)) as reader:
            if verify_source:
                verify(reader, deadline)
            with closing(sqlite3.connect(temporary, timeout=0.1)) as writer:
                writer.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                reader.backup(writer, pages=128, progress=lambda *_: tick(deadline), sleep=0.05)
                writer.execute("PRAGMA journal_mode=DELETE")
                verify(writer, deadline)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        tick(deadline)
        absent_target(target)
        # Hard-link publication is atomic and refuses an existing file or symlink.
        os.link(temporary, target, follow_symlinks=False)
        temporary.unlink()
        sync_directory(target.parent)
    finally:
        temporary.unlink(missing_ok=True)
        for suffix in SIDECARS:
            Path(str(temporary) + suffix).unlink(missing_ok=True)


def rotate_daily(directory: Path, keep_days: int, deadline: float) -> None:
    cutoff = time.time() - keep_days * 86400
    with os.scandir(directory) as entries:
        for entry in entries:
            tick(deadline)
            if not DAILY_NAME.fullmatch(entry.name):
                continue
            info = entry.stat(follow_symlinks=False)
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                    and info.st_mtime < cutoff):
                os.unlink(entry.path)
    sync_directory(directory)


def positive_days(value: str) -> int:
    days = int(value)
    if days < 1:
        raise argparse.ArgumentTypeError("keep-days must be positive")
    return days


class PrivateParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "Invalid backup arguments.\n")


def main(argv=None) -> int:
    parser = PrivateParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=PrivateParser)
    backup = commands.add_parser("backup")
    backup.add_argument("--database", type=Path, required=True)
    backup.add_argument("--directory", type=Path, required=True)
    backup.add_argument("--kind", choices=("daily", "predeploy"), required=True)
    backup.add_argument("--keep-days", type=positive_days, default=14)
    restore = commands.add_parser("restore")
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--target", type=Path, required=True)
    check = commands.add_parser("check")
    check.add_argument("--database", type=Path, required=True)
    schema = commands.add_parser("schema")
    schema.add_argument("--database", type=Path, required=True)
    args = parser.parse_args(argv)
    previous_umask = os.umask(0o077)
    try:
        with bounded() as deadline:
            if args.command == "backup":
                source = source_path(args.database)
                directory = private_directory(args.directory, create=True)
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                name = f"schedule-{args.kind}-{stamp}-{uuid.uuid4().hex}.sqlite3"
                snapshot(source, directory / name, deadline, verify_source=False)
                if args.kind == "daily":
                    rotate_daily(directory, args.keep_days, deadline)
                print(name)
            elif args.command == "restore":
                source = source_path(args.backup)
                target = plain_path(args.target)
                private_directory(target.parent, create=False)
                snapshot(source, target, deadline, verify_source=True)
            else:
                with closing(connect_readonly(source_path(args.database), deadline)) as connection:
                    if args.command == "schema":
                        print(schema_fingerprint(connection))
                    else:
                        verify(connection, deadline)
    except (OSError, sqlite3.Error, ValueError, TimeoutError):
        print("SQLite operation failed; no database details logged.", file=sys.stderr)
        return 1
    finally:
        os.umask(previous_umask)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
