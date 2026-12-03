from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.config import BACKEND_ROOT


def migration_config() -> Config:
    return Config(BACKEND_ROOT / "alembic.ini")


def current_head() -> str:
    head = ScriptDirectory.from_config(migration_config()).get_current_head()
    if head is None:
        raise RuntimeError("No migration head configured")
    return head


def upgrade_database(database: Path) -> None:
    config = migration_config()
    config.attributes["database"] = database
    command.upgrade(config, "head")
