from pathlib import Path

from sqlalchemy import URL, Engine, create_engine, event, true
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SQLITE_BUSY_TIMEOUT_MS = 5_000


class Base(DeclarativeBase):
    pass


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    public_color: Mapped[str]
    blocking: Mapped[bool] = mapped_column(server_default=true())
    duration: Mapped[int | None]
    before: Mapped[int | None]
    after: Mapped[int | None]


def create_db_engine(database: Path) -> Engine:
    engine = create_engine(URL.create("sqlite+pysqlite", database=str(database.resolve())), hide_parameters=True)

    @event.listens_for(engine, "connect")
    def configure_sqlite(connection, _record) -> None:
        with connection:
            connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}").close()
            connection.execute("PRAGMA foreign_keys = ON").close()
            connection.execute("PRAGMA journal_mode = WAL").close()

    return engine
