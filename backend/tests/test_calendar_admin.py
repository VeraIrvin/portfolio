from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from app import calendar_api
from app.calendar_admin import InitialCalendar, initialize, warn_unverified_years
from app.calendar_store import read_settings
from app.config import Settings
from app.db import Category, create_db_engine
from app.migration import upgrade_database


def test_invalid_provisioning_rolls_back_and_does_not_overwrite(tmp_path: Path) -> None:
    database = tmp_path / "test.sqlite3"
    upgrade_database(database)
    engine = create_db_engine(database)
    catalog = [{"key": "sample", "name": "Synthetic", "color": "#ABCDEF", "before": 15, "after": None}]
    try:
        bad = InitialCalendar.model_validate({
            "categories": catalog,
            "routines": [{"key": "rule", "category": "missing", "weekdays": [0], "start": "11:30", "end": "17:15"}],
        })
        with engine.connect() as connection, pytest.raises(KeyError):
            initialize(connection, bad)
        with engine.connect() as connection:
            assert connection.scalar(select(Category.id)) is None
            assert read_settings(connection) is None
            initialize(connection, InitialCalendar.model_validate({"categories": catalog}))
            assert not read_settings(connection).published
            category = connection.execute(select(Category)).one()
            assert category.before == category.after == 0
        with engine.connect() as connection, pytest.raises(ValueError, match="already initialized"):
            initialize(connection, InitialCalendar.model_validate({"categories": catalog}))
    finally:
        engine.dispose()


def test_warns_owner_about_unverified_year_in_horizon(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(calendar_api, "utc_now", lambda: datetime.fromisoformat("2027-12-01T10:00+03:00"))
    warn_unverified_years(Settings(tmp_path / "test.sqlite3", tmp_path))
    assert capsys.readouterr().err == "Warning: production calendar not verified for 2028.\n"
