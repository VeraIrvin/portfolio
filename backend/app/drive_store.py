"""Private import state; never included in public calendar projections."""

from sqlalchemy import Column, Integer, String, Table

from app.calendar_store import metadata

state = Table(
    "drive_sync_state", metadata,
    Column("id", Integer, primary_key=True),
    Column("data", String, nullable=False),
)
snapshots = Table(
    "planner_snapshots", metadata,
    Column("sha256", String, primary_key=True),
    Column("horizon_start", String, primary_key=True),
    Column("horizon_end", String, primary_key=True),
    Column("result", String),
    Column("analyzed_at", String, nullable=False),
)
