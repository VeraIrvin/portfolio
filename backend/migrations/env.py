from alembic import context

from app import (  # noqa: F401 — shared metadata
    bot_jobs,
    drive_store,
    meeting_requests,
    owner_service,
    planner_reconcile,
    sync_notices,
)
from app.calendar_store import metadata
from app.config import Settings
from app.db import create_db_engine


def run_migrations() -> None:
    if context.is_offline_mode():
        context.configure(dialect_name="sqlite", target_metadata=metadata, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return

    database = context.config.attributes.get("database")
    if database is None:
        database = Settings.from_env().database
    engine = create_db_engine(database)
    try:
        with engine.connect() as connection:
            # Start an actual SQLite transaction before any DDL, not just SQLAlchemy autobegin.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            context.configure(connection=connection, target_metadata=metadata)
            with context.begin_transaction():
                context.run_migrations()
            connection.commit()
    finally:
        engine.dispose()


run_migrations()
