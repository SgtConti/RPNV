"""SQLite database access."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


def _sqlite_pragmas(dbapi_conn, _record) -> None:
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


# Data fixes for rows that existed before a column was added.
_AFTER_ADDING: dict[tuple[str, str], tuple[str, ...]] = {
    # Services created before channels existed used Gotify.
    ("services", "channel"): ("UPDATE services SET channel = 'gotify' WHERE gotify_token <> ''",),
    # Before steps were chosen per service, every service used the admin's step (stored as a JSON number).
    ("services", "delay_step"): (
        "UPDATE services SET delay_step = (SELECT CAST(value AS INTEGER) FROM settings "
        "WHERE key = 'renotify_step_minutes') WHERE EXISTS (SELECT 1 FROM settings WHERE key = 'renotify_step_minutes')",
    ),
}


class Database:
    def __init__(self, url: str) -> None:
        self.engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})
        event.listen(self.engine, "connect", _sqlite_pragmas)
        self._sessionmaker = sessionmaker(self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        from . import models  # noqa: F401  (registers the tables)

        Base.metadata.create_all(self.engine)
        self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """Minimal migration: add columns that newer versions introduced to existing tables."""
        inspector = inspect(self.engine)
        with self.engine.begin() as conn:
            for table in Base.metadata.sorted_tables:
                existing = {column["name"] for column in inspector.get_columns(table.name)}
                for column in table.columns:
                    if column.name in existing:
                        continue
                    ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {column.type.compile(self.engine.dialect)}'
                    default = column.default.arg if column.default is not None else None
                    if isinstance(default, bool | int):
                        ddl += f" NOT NULL DEFAULT {int(default)}"
                    elif isinstance(default, str):
                        ddl += " NOT NULL DEFAULT '{}'".format(default.replace("'", "''"))
                    conn.exec_driver_sql(ddl)
                    for statement in _AFTER_ADDING.get((table.name, column.name), ()):
                        conn.exec_driver_sql(statement)

    @contextmanager
    def session(self) -> Iterator[Session]:
        """A unit of work: commits on success, rolls back on error."""
        db = self._sessionmaker()
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def dispose(self) -> None:
        self.engine.dispose()
