from pathlib import Path

from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.db import Category, create_db_engine
from app.main import create_app
from app.migration import migration_config, upgrade_database


def test_readiness_distinguishes_db_states(tmp_path: Path) -> None:
    database = tmp_path / "schedule.sqlite3"
    with TestClient(create_app(Settings(database, tmp_path / "dist"))) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").status_code == 503
        assert not database.exists()
        database.write_bytes(b"not a SQLite database")
        invalid = client.get("/readyz")
        assert invalid.status_code == 503
        assert invalid.json() == {"status": "unavailable"}
        database.unlink()
        upgrade_database(database)
        assert client.get("/readyz").json() == {"status": "ready"}
        engine = create_db_engine(database)
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("UPDATE alembic_version SET version_num = 'other_revision'")
        finally:
            engine.dispose()
        assert client.get("/readyz").status_code == 503
        assert client.get("/healthz").status_code == 200


def test_idempotent_upgrade_preserves_synthetic_category(tmp_path: Path) -> None:
    database = tmp_path / "database with spaces.sqlite3"
    config = migration_config()
    config.attributes["database"] = database
    command.upgrade(config, "0001_categories")
    engine = create_db_engine(database)
    try:
        with engine.begin() as connection:
            assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5_000
            connection.exec_driver_sql(
                "INSERT INTO categories (slug, name, public_color) VALUES ('demo', 'Demo', '#CCCCCC')"
            )
        upgrade_database(database)
        command.check(config)
        with engine.connect() as connection:
            assert connection.execute(select(Category.slug)).scalar_one() == "demo"
    finally:
        engine.dispose()


def test_missing_build_is_not_a_free_calendar(tmp_path: Path) -> None:
    with TestClient(create_app(Settings(tmp_path / "data.sqlite3", tmp_path / "dist"))) as client:
        response = client.get("/schedule/")
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"detail": "Schedule unavailable"}
