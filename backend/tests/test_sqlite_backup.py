import importlib.util
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from alembic import command

from app.migration import migration_config, upgrade_database

SCRIPT = Path(__file__).resolve().parents[2] / "infra" / "sqlite-backup.py"
SPEC = importlib.util.spec_from_file_location("schedule_sqlite_backup", SCRIPT)
backup_tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup_tool)


def run_tool(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True, text=True, timeout=15,
    )


def database(path: Path, *, wal=False):
    connection = sqlite3.connect(path)
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO sample VALUES (1, 'synthetic-only')")
    connection.commit()
    return connection


def private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def make_backup(source: Path, directory: Path, kind="daily") -> Path:
    result = run_tool("backup", "--database", source, "--directory", directory, "--kind", kind)
    assert result.returncode == 0, result.stderr
    name = result.stdout.strip()
    assert Path(name).name == name and name.startswith(f"schedule-{kind}-")
    assert result.stderr == ""
    return directory / name


def test_live_wal_backup_restores_committed_snapshot_without_stopping_writer(tmp_path):
    source = tmp_path / "source.sqlite3"
    with database(source, wal=True) as writer:
        assert Path(str(source) + "-wal").stat().st_size > 0
        writer.execute("INSERT INTO sample VALUES (2, 'not committed')")
        directory = tmp_path / "backups"
        saved = make_backup(source, directory)
        assert directory.stat().st_mode & 0o777 == 0o700
        assert saved.stat().st_mode & 0o777 == 0o600
        assert saved.stat().st_nlink == 1
        writer.rollback()
        writer.execute("INSERT INTO sample VALUES (3, 'later commit')")
        writer.commit()
        target = private_directory(tmp_path / "restored") / "restored.sqlite3"
        result = run_tool("restore", "--backup", saved, "--target", target)
        assert result.returncode == 0 and result.stdout == ""
        assert target.stat().st_mode & 0o777 == 0o600
        with sqlite3.connect(target) as restored:
            assert restored.execute("SELECT * FROM sample").fetchall() == [(1, "synthetic-only")]
            assert restored.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert run_tool("check", "--database", target).returncode == 0
        assert not list(directory.glob(".schedule-backup-*"))


@pytest.mark.parametrize("invalid", ["corrupt", "foreign-key"])
def test_invalid_databases_are_rejected_without_path_or_data_output(tmp_path, invalid):
    source = tmp_path / "private-synthetic-path.sqlite3"
    if invalid == "corrupt":
        source.write_bytes(b"synthetic-private-marker" * 100)
    else:
        with sqlite3.connect(source) as connection:
            connection.executescript(
                "CREATE TABLE parent (id INTEGER PRIMARY KEY);"
                "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id));"
                "INSERT INTO child VALUES (999);"
            )
    directory = tmp_path / "backups"
    result = run_tool("backup", "--database", source, "--directory", directory, "--kind", "daily")
    assert result.returncode == 1
    assert result.stdout == ""
    assert str(tmp_path) not in result.stderr and "synthetic-private-marker" not in result.stderr
    assert not list(directory.iterdir())
    assert run_tool("check", "--database", source).returncode == 1
    target = tmp_path / "restore.sqlite3"
    tmp_path.chmod(0o700)
    assert run_tool("restore", "--backup", source, "--target", target).returncode == 1
    assert not target.exists()


@pytest.mark.parametrize("occupied", ["file", "symlink", "-wal", "-shm", "-journal"])
def test_restore_never_replaces_target_or_sidecars(tmp_path, occupied):
    source = tmp_path / "source.sqlite3"
    database(source).close()
    saved = make_backup(source, tmp_path / "backups", "predeploy")
    target = private_directory(tmp_path / "restore") / "target.sqlite3"
    sentinel = tmp_path / "sentinel"
    sentinel.write_bytes(b"do not change")
    obstacle = target if occupied in ("file", "symlink") else Path(str(target) + occupied)
    if occupied == "symlink":
        obstacle.symlink_to(sentinel)
    else:
        obstacle.write_bytes(b"do not change")
    result = run_tool("restore", "--backup", saved, "--target", target)
    assert result.returncode == 1 and result.stdout == ""
    assert obstacle.read_bytes() == b"do not change"
    assert sentinel.read_bytes() == b"do not change"
    assert not list(target.parent.glob(".schedule-backup-*"))


def test_atomic_publication_does_not_overwrite_racing_file(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    database(source).close()
    tmp_path.chmod(0o700)
    target = tmp_path / "restore.sqlite3"
    real_link = os.link

    def race_link(source_path, target_path, **kwargs):
        Path(target_path).write_bytes(b"racing occupant")
        return real_link(source_path, target_path, **kwargs)

    monkeypatch.setattr(backup_tool.os, "link", race_link)
    assert backup_tool.main(["restore", "--backup", str(source), "--target", str(target)]) == 1
    assert target.read_bytes() == b"racing occupant"
    assert not list(tmp_path.glob(".schedule-backup-*"))


def test_contention_has_bounded_deadline_and_leaves_no_partial_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    connection = database(source)
    try:
        connection.execute("BEGIN EXCLUSIVE")
        monkeypatch.setattr(backup_tool, "TIMEOUT_SECONDS", 0.2)
        started = time.monotonic()
        assert backup_tool.main([
            "backup", "--database", str(source), "--directory", str(tmp_path / "backups"), "--kind", "daily",
        ]) == 1
        assert time.monotonic() - started < 2
        assert not list((tmp_path / "backups").iterdir())
    finally:
        connection.close()


def test_daily_retention_is_scoped_and_predeploy_does_not_rotate(tmp_path):
    source = tmp_path / "source.sqlite3"
    database(source).close()
    directory = tmp_path / "backups"
    old_daily = make_backup(source, directory)
    old_predeploy = make_backup(source, directory, "predeploy")
    old = time.time() - 15 * 86400
    os.utime(old_daily, (old, old))
    os.utime(old_predeploy, (old, old))
    unrelated = directory / "other.sqlite3"
    unrelated.write_bytes(b"keep")
    symlink = directory / ("schedule-daily-20000101T000000000000Z-" + "a" * 32 + ".sqlite3")
    symlink.symlink_to(unrelated)
    hardlink = directory / ("schedule-daily-20000101T000000000000Z-" + "b" * 32 + ".sqlite3")
    os.link(unrelated, hardlink)
    nested = directory / ("schedule-daily-20000101T000000000000Z-" + "c" * 32 + ".sqlite3")
    nested.mkdir(mode=0o700)
    broad_mode = directory / ("schedule-daily-20000101T000000000000Z-" + "d" * 32 + ".sqlite3")
    broad_mode.write_bytes(b"not ours")
    broad_mode.chmod(0o644)
    for path in (unrelated, hardlink, nested, broad_mode):
        os.utime(path, (old, old))
    make_backup(source, directory, "predeploy")
    assert old_daily.exists()
    fresh = make_backup(source, directory)
    assert not old_daily.exists()
    assert fresh.exists() and old_predeploy.exists()
    assert unrelated.read_bytes() == hardlink.read_bytes() == b"keep"
    assert symlink.is_symlink() and nested.is_dir() and broad_mode.exists()


def test_restore_retains_old_schema_until_explicit_synthetic_migration(tmp_path):
    source = tmp_path / "synthetic-old.sqlite3"
    config = migration_config()
    config.attributes["database"] = source
    command.upgrade(config, "0001_categories")
    with sqlite3.connect(source) as connection:
        connection.execute(
            "INSERT INTO categories (slug, name, public_color) VALUES ('demo', 'Synthetic', '#CCCCCC')"
        )
    saved = make_backup(source, tmp_path / "backups", "predeploy")
    target = private_directory(tmp_path / "migration-test") / "restored.sqlite3"
    assert run_tool("restore", "--backup", saved, "--target", target).returncode == 0
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0001_categories",)
    # Explicit migration is confined to this synthetic restored copy, never the backup tool.
    upgrade_database(target)
    assert run_tool("check", "--database", target).returncode == 0
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT name FROM categories WHERE slug='demo'").fetchone() == ("Synthetic",)
    with sqlite3.connect(saved) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0001_categories",)


def test_source_and_destination_symlinks_and_public_directories_are_rejected(tmp_path):
    source = tmp_path / "source.sqlite3"
    database(source).close()
    alias = tmp_path / "alias.sqlite3"
    alias.symlink_to(source)
    assert run_tool("check", "--database", alias).returncode == 1
    directory = tmp_path / "public"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    assert run_tool("backup", "--database", source, "--directory", directory, "--kind", "daily").returncode == 1
    assert not list(directory.iterdir())
    private = private_directory(tmp_path / "private")
    directory_alias = tmp_path / "directory-alias"
    directory_alias.symlink_to(private, target_is_directory=True)
    assert run_tool("backup", "--database", source, "--directory", directory_alias, "--kind", "daily").returncode == 1
    assert not list(private.iterdir())


def test_invalid_cli_arguments_do_not_echo_private_paths(tmp_path):
    result = run_tool("backup", "--database", tmp_path / "private", "--kind", str(tmp_path))
    assert result.returncode == 2 and result.stdout == ""
    assert str(tmp_path) not in result.stderr
