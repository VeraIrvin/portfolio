from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent
BASE_PATH = "/schedule"


@dataclass(frozen=True, slots=True)
class Settings:
    database: Path
    frontend: Path
    work_calendar: Path | None = None
    meeting_min_minutes: int = 5

    @classmethod
    def from_env(cls) -> Settings:
        work_calendar = os.environ.get("SCHEDULE_WORK_CALENDAR")
        try:
            meeting_minimum = int(os.environ.get("SCHEDULE_MEETING_MIN_MINUTES", "5"))
            if not 1 <= meeting_minimum <= 960:
                raise ValueError
        except ValueError:
            raise ValueError("Invalid meeting minimum duration") from None
        return cls(
            database=Path(
                os.environ.get("SCHEDULE_DB_PATH", PROJECT_ROOT / "data" / "schedule.sqlite3")
            ),
            frontend=PROJECT_ROOT / "frontend" / "dist",
            work_calendar=Path(work_calendar) if work_calendar else None,
            meeting_min_minutes=meeting_minimum,
        )
