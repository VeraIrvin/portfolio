import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.work_calendar import load_work_calendar


@pytest.mark.parametrize(
    ("year", "monthly_workdays", "short_days"),
    [
        (
            2026,
            [15, 19, 21, 22, 19, 21, 23, 21, 22, 22, 20, 22],
            {"2026-04-30", "2026-05-08", "2026-06-11", "2026-11-03"},
        ),
        (
            2027,
            [15, 19, 22, 22, 19, 21, 22, 22, 22, 21, 20, 22],
            {"2027-02-20", "2027-04-30", "2027-06-11", "2027-11-03"},
        ),
    ],
)
def test_verified_annual_workdays_and_short_days(
    year: int, monthly_workdays: list[int], short_days: set[str]
) -> None:
    calendar = load_work_calendar()
    counts = [0] * 12
    actual_short = set()
    nonworking = 0
    day = date(year, 1, 1)
    while day.year == year:
        kind = calendar.kind(day)
        assert kind is not None
        if kind == "nonworking":
            nonworking += 1
        else:
            counts[day.month - 1] += 1
        if calendar.is_short(day):
            actual_short.add(day.isoformat())
        day += timedelta(days=1)
    assert counts == monthly_workdays
    assert sum(counts) == 247
    assert nonworking == 118
    assert actual_short == short_days
    assert sum(counts) * 8 - len(actual_short) == 1972


@pytest.mark.parametrize(
    ("day", "kind"),
    [
        ("2026-01-03", "nonworking"),
        ("2026-01-04", "nonworking"),
        ("2026-01-09", "nonworking"),
        ("2026-01-12", "working"),
        ("2026-02-20", "working"),
        ("2026-02-23", "nonworking"),
        ("2026-03-09", "nonworking"),
        ("2026-05-08", "short"),
        ("2026-05-11", "nonworking"),
        ("2026-12-30", "working"),
        ("2026-12-31", "nonworking"),
        ("2027-01-02", "nonworking"),
        ("2027-01-03", "nonworking"),
        ("2027-01-11", "working"),
        ("2027-02-19", "working"),
        ("2027-02-20", "transferred"),
        ("2027-02-21", "nonworking"),
        ("2027-02-22", "nonworking"),
        ("2027-02-23", "nonworking"),
        ("2027-05-03", "nonworking"),
        ("2027-05-07", "working"),
        ("2027-05-10", "nonworking"),
        ("2027-06-14", "nonworking"),
        ("2027-11-03", "short"),
        ("2027-11-04", "nonworking"),
        ("2027-11-05", "nonworking"),
        ("2027-12-30", "working"),
        ("2027-12-31", "nonworking"),
    ],
)
def test_known_exceptions(day: str, kind: str) -> None:
    assert load_work_calendar().kind(date.fromisoformat(day)) == kind


def test_transferred_working_saturday_keeps_short_status() -> None:
    calendar = load_work_calendar()
    day = date(2027, 2, 20)
    assert calendar.kind(day) == "transferred"
    assert calendar.is_short(day) is True
    assert calendar.is_short(date(2027, 2, 22)) is False
    assert calendar.is_short(date(2027, 12, 30)) is False


@pytest.mark.parametrize("year", [2025, 2028])
def test_unverified_year_is_not_inferred_from_weekday(year: int) -> None:
    calendar = load_work_calendar()
    assert year not in calendar.years
    for offset in range(7):
        day = date(year, 1, 1) + timedelta(days=offset)
        assert calendar.kind(day) is None
        assert calendar.is_short(day) is None


def _record(year: int) -> dict:
    return {
        "year": year,
        "version": "synthetic-test",
        "sources": ["https://example.invalid/synthetic-calendar"],
        "nonworking": [],
        "short": [],
        "transferred": [],
    }


def _write_extra(path: Path, records: list[dict]) -> Path:
    path.write_text(json.dumps({"schema_version": 1, "years": records}), encoding="utf-8")
    return path


def test_extra_adds_future_year_and_replaces_only_specified_year(tmp_path: Path) -> None:
    replacement = _record(2026)
    replacement["nonworking"] = ["2026-07-01"]
    future = _record(2028)
    future["transferred"] = ["2028-01-08"]
    future["short"] = ["2028-01-08"]
    extra = _write_extra(tmp_path / "calendar.json", [replacement, future])
    calendar = load_work_calendar(extra)
    assert set(calendar.years) == {2026, 2027, 2028}
    assert calendar.kind(date(2026, 7, 1)) == "nonworking"
    # Replacement is annual, not an exception-level patch over bundled data.
    assert calendar.kind(date(2026, 1, 1)) == "working"
    assert calendar.kind(date(2027, 2, 20)) == "transferred"
    assert calendar.is_short(date(2027, 2, 20)) is True
    assert calendar.kind(date(2028, 1, 8)) == "transferred"
    assert calendar.is_short(date(2028, 1, 8)) is True
    assert calendar.kind(date(2028, 1, 9)) == "nonworking"
    assert calendar.kind(date(2028, 1, 10)) == "working"
    # Loading a local override must not mutate bundled calendars for other users.
    assert load_work_calendar().kind(date(2026, 7, 1)) == "working"
    assert load_work_calendar().kind(date(2028, 1, 8)) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("year", True),
        ("year", "2028"),
        ("year", 0),
        ("version", ""),
        ("sources", []),
        ("sources", ["file:///private/calendar"]),
        ("sources", [123]),
        ("nonworking", ["2027-01-01"]),
        ("nonworking", ["2028-02-30"]),
        ("nonworking", ["20280101"]),
        ("nonworking", ["2028-01-01", "2028-01-01"]),
        ("nonworking", "2028-01-01"),
        ("short", ["2028-01-08"]),
        ("transferred", ["2028-01-10"]),
    ],
)
def test_invalid_extra_year_is_rejected(tmp_path: Path, field: str, value: object) -> None:
    record = _record(2028)
    record[field] = value
    extra = _write_extra(tmp_path / "calendar.json", [record])
    with pytest.raises(ValueError):
        load_work_calendar(extra)


def test_conflicting_day_status_is_rejected(tmp_path: Path) -> None:
    record = _record(2028)
    record["nonworking"] = ["2028-01-08"]
    record["transferred"] = ["2028-01-08"]
    extra = _write_extra(tmp_path / "calendar.json", [record])
    with pytest.raises(ValueError, match="nonworking days cannot be working days"):
        load_work_calendar(extra)


def test_duplicate_years_are_rejected(tmp_path: Path) -> None:
    extra = _write_extra(tmp_path / "calendar.json", [_record(2028), _record(2028)])
    with pytest.raises(ValueError, match="unique integer"):
        load_work_calendar(extra)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"schema_version": 2, "years": [_record(2028)]},
        {"schema_version": True, "years": [_record(2028)]},
        {"schema_version": 1, "years": []},
        {"schema_version": 1, "years": [{"year": 2028}]},
    ],
)
def test_invalid_extra_document_is_rejected(tmp_path: Path, payload: object) -> None:
    extra = tmp_path / "calendar.json"
    extra.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        load_work_calendar(extra)


def test_missing_extra_file_does_not_silently_use_defaults(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_work_calendar(tmp_path / "missing.json")


def test_malformed_extra_json_is_rejected(tmp_path: Path) -> None:
    extra = tmp_path / "calendar.json"
    extra.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        load_work_calendar(extra)
