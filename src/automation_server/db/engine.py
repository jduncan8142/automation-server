"""SQLite engine: WAL, foreign keys on every connection, correct transactions, online backups.

All calls are synchronous. Async code must run them off the event loop
(``await anyio.to_thread.run_sync(...)``); FastAPI ``def`` routes and FastHTML sync handlers already
run in a threadpool (architecture §8.5).

Transactions follow SQLAlchemy's documented pysqlite recipe: the driver's implicit transaction
handling is disabled and the transaction is begun explicitly, so DDL in migrations is transactional
too. Every transaction is ``BEGIN IMMEDIATE``: it takes the write lock up front, so concurrent
read-then-write transactions (``record_login_failure``, ``set_settings``, the upserts) queue on
``busy_timeout`` instead of failing with ``SQLITE_BUSY`` ("database is locked") when another
connection commits between their read and their write — a deferred transaction cannot be retried by
the busy handler. The workload is tiny and every transaction short, so serialising them costs nothing.

Files are owner-only: the DB holds password, PIN and token hashes and the audit log. ``app.db`` and
its ``-wal``/``-shm`` files are tightened to 0600 after :meth:`Database.migrate` (SQLite creates WAL
files with the main file's mode), backups are written 0600, and a new parent directory is 0700.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, event
from sqlalchemy.engine import Connection
from sqlmodel import Session, create_engine

from automation_server.db import migrations

__all__ = ["DB_FILE_MODE", "Database", "backup_database", "secure_directory", "secure_file"]

log = logging.getLogger(__name__)

BUSY_TIMEOUT_MS = 5000
DB_FILE_MODE = 0o600
DIR_MODE = 0o700


def secure_file(path: Path, mode: int = DB_FILE_MODE) -> None:
    """Best-effort ``chmod`` to ``mode`` (owner-only); missing files are ignored."""
    try:
        if stat.S_IMODE(path.stat().st_mode) != mode:
            path.chmod(mode)
    except FileNotFoundError:
        pass
    except PermissionError:
        log.warning("cannot restrict permissions of %s (not the owner?)", path)


def secure_directory(path: Path) -> None:
    """Best-effort ``chmod 0700`` of a directory that holds the DB, backups or secrets."""
    if path.is_dir():
        secure_file(path, DIR_MODE)


def _on_connect(dbapi_connection: sqlite3.Connection, _record: Any) -> None:
    # Autocommit at the driver level; SQLAlchemy's "begin" hook below issues BEGIN itself.
    dbapi_connection.isolation_level = None
    with closing(dbapi_connection.cursor()) as cur:
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")


def _on_begin(conn: Connection) -> None:
    conn.exec_driver_sql("BEGIN IMMEDIATE")


class Database:
    """Owns the SQLAlchemy engine for ``app.db``."""

    def __init__(self, path: Path | str, *, echo: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        self.engine: Engine = create_engine(
            f"sqlite:///{self.path}",
            echo=echo,
            connect_args={"check_same_thread": False, "timeout": BUSY_TIMEOUT_MS / 1000},
        )
        self._closed = False
        event.listen(self.engine, "connect", _on_connect)
        event.listen(self.engine, "begin", _on_begin)
        event.listen(self.engine, "checkin", self._on_checkin)

    def __repr__(self) -> str:
        return f"<Database {self.path}>"

    @contextmanager
    def session(self) -> Iterator[Session]:
        """A unit of work: commits on success, rolls back on error."""
        with Session(self.engine, expire_on_commit=False) as session:
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        """A Core connection inside one transaction (commits on success)."""
        with self.engine.begin() as conn:
            yield conn

    def pragma(self, name: str) -> Any:
        if not name.isidentifier():
            raise ValueError(f"invalid pragma name {name!r}")
        with self.engine.connect() as conn:
            return conn.exec_driver_sql(f"PRAGMA {name}").scalar()

    def user_version(self) -> int:
        return int(self.pragma("user_version") or 0)

    def migrate(self, *, backup_dir: Path | None = None) -> migrations.MigrationResult:
        """Create or upgrade the schema (see :mod:`automation_server.db.migrations`), then make the
        database files owner-only."""
        result = migrations.migrate(self, backup_dir=backup_dir)
        self.secure_files()
        return result

    def secure_files(self) -> None:
        """``chmod 0600`` ``app.db``, ``app.db-wal`` and ``app.db-shm`` (best effort)."""
        for suffix in ("", "-wal", "-shm"):
            secure_file(self.path.with_name(self.path.name + suffix))

    def backup_to(self, dest: Path | str) -> Path:
        """Consistent online copy of the database (safe while the server runs)."""
        return backup_database(self.path, Path(dest))

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Close every pooled connection. A connection still checked out (a worker thread finishing a
        step) is closed when it is returned, instead of being parked in the discarded pool until
        garbage collection finds it unclosed. The lifespan waits for its DB work first anyway."""
        self._closed = True
        self.engine.dispose()

    def _on_checkin(self, dbapi_connection: sqlite3.Connection | None, record: Any) -> None:
        if self._closed and dbapi_connection is not None:
            record.invalidate()  # closes the DBAPI connection; a later checkout would reconnect


def backup_database(src: Path, dest: Path) -> Path:
    """Copy ``src`` to ``dest`` with SQLite's online backup API (WAL-safe). ``dest`` is overwritten.

    The copy is written to an unpredictable 0600 temp file in ``dest``'s directory, then renamed."""
    dest.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".partial")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with (
            closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(tmp)) as target,
        ):
            source.backup(target)
        secure_file(tmp)
        tmp.replace(dest)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    log.info("database backup written to %s", dest)
    return dest
