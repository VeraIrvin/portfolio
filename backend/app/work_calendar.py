"""Offline Russian federal calendars for a five-day, Monday–Friday workweek."""

import json
from collections.abc import KeysView, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

DayKind = Literal["working", "nonworking", "short", "transferred"]


@dataclass(frozen=True)
class _YearCalendar:
    nonworking: frozenset[date]
    short: frozenset[date]
    transferred: frozenset[date]


class WorkCalendar:
    def __init__(self, calendars: Mapping[int, _YearCalendar]) -> None:
        self._calendars = MappingProxyType(dict(calendars))

    @property
    def years(self) -> KeysView[int]:
        return self._calendars.keys()

    def kind(self, day: date) -> DayKind | None:
        """Return None outside verified years; transferred means a working day."""
        year = self._calendars.get(day.year)
        if year is None:
            return None
        if day in year.nonworking:
            return "nonworking"
        if day in year.transferred:
            return "transferred"
        if day in year.short:
            return "short"
        return "nonworking" if day.weekday() >= 5 else "working"

    def is_short(self, day: date) -> bool | None:
        """Preserve shortened status even when kind() is 'transferred'."""
        year = self._calendars.get(day.year)
        return None if year is None else day in year.short


def _dates(value: object, year: int, field: str) -> frozenset[date]:
    if not isinstance(value, list):
        raise ValueError(f"Calendar {year}: {field} must be a date list")
    days: set[date] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"Calendar {year}: {field} dates must be ISO strings")
        day = date.fromisoformat(item)
        if day.isoformat() != item or day.year != year or day in days:
            raise ValueError(f"Calendar {year}: invalid or duplicate {field} date")
        days.add(day)
    return frozenset(days)


def _read_calendars(path: Path) -> dict[int, _YearCalendar]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "years"}
        or type(payload["schema_version"]) is not int
        or payload["schema_version"] != 1
        or not isinstance(payload["years"], list)
        or not payload["years"]
    ):
        raise ValueError(f"Invalid work calendar document: {path}")
    calendars: dict[int, _YearCalendar] = {}
    fields = {"year", "version", "sources", "nonworking", "short", "transferred"}
    for record in payload["years"]:
        if not isinstance(record, dict) or set(record) != fields:
            raise ValueError("Calendar years must contain exactly the documented fields")
        year = record["year"]
        if type(year) is not int or not 1 <= year <= 9999 or year in calendars:
            raise ValueError("Calendar year must be a unique integer from 1 to 9999")
        if not isinstance(record["version"], str) or not record["version"].strip():
            raise ValueError(f"Calendar {year}: version is required")
        sources = record["sources"]
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"Calendar {year}: public source URLs are required")
        for source in sources:
            if not isinstance(source, str):
                raise ValueError(f"Calendar {year}: sources must be public HTTP(S) URLs")
            url = urlsplit(source)
            if url.scheme not in {"http", "https"} or not url.netloc:
                raise ValueError(f"Calendar {year}: sources must be public HTTP(S) URLs")
        nonworking = _dates(record["nonworking"], year, "nonworking")
        short = _dates(record["short"], year, "short")
        transferred = _dates(record["transferred"], year, "transferred")
        if nonworking & (short | transferred):
            raise ValueError(f"Calendar {year}: nonworking days cannot be working days")
        if any(day.weekday() < 5 for day in transferred):
            raise ValueError(f"Calendar {year}: transferred working days must be weekends")
        if any(day.weekday() >= 5 and day not in transferred for day in short):
            raise ValueError(f"Calendar {year}: shortened weekends must also be transferred")
        calendars[year] = _YearCalendar(nonworking, short, transferred)
    return calendars


def load_work_calendar(extra: Path | None = None) -> WorkCalendar:
    """Load bundled calendars, replacing whole years supplied by an optional file.

    JSON schema: {"schema_version": 1, "years": [{"year": 2028,
    "version": "review identifier", "sources": ["https://public/source"],
    "nonworking": ["2028-01-03"], "short": [], "transferred": []}]}.
    Dates are explicit annual exceptions to the normal Monday–Friday workweek;
    nonworking includes holidays and observed/transferred days off. Short and
    transferred may overlap. Each supplied year must be complete, not a patch.
    Unmentioned bundled years remain available. No network requests are made.
    Invalid data raises ValueError; unreadable files raise OSError.
    """
    calendars: dict[int, _YearCalendar] = {}
    for path in sorted(Path(__file__).with_name("work_calendars").glob("*.json")):
        for year, calendar in _read_calendars(path).items():
            if year in calendars:
                raise ValueError(f"Duplicate bundled calendar year: {year}")
            calendars[year] = calendar
    if extra is not None:
        calendars.update(_read_calendars(extra))
    return WorkCalendar(calendars)
