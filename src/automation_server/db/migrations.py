"""Schema migrations with ``PRAGMA user_version`` (architecture §8.5).

- ``user_version == 0`` (new file): create the current schema with ``metadata.create_all`` and stamp
  it with :data:`SCHEMA_VERSION`.
- Older version: take an online backup into ``backups/app-<utc>-v<N>.db``, then apply every pending
  step **in one transaction** and stamp the new version.
- Newer version than the code: refuse to start (:class:`SchemaTooNew`); never touch the file.

Alembic is deferred until the schema churns. A step is ``(target_version, fn)`` where ``fn`` receives
a SQLAlchemy ``Connection`` already inside the migration transaction.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.engine import Connection

from automation_server.db import tables

if TYPE_CHECKING:
    from automation_server.db.engine import Database

__all__ = ["MIGRATIONS", "SCHEMA_VERSION", "MigrationResult", "SchemaTooNew", "migrate", "refuse_newer"]

log = logging.getLogger(__name__)

SCHEMA_VERSION = 3

Migration = Callable[[Connection], None]


def _v2_placement_options(conn: Connection) -> None:
    """v2: a placement's look filter (``panel_controls.options``, JSON option keys; NULL = all)."""
    conn.exec_driver_sql("ALTER TABLE panel_controls ADD COLUMN options TEXT")


def _v3_schedules(conn: Connection) -> None:
    """v3: timed looks and on/off actions (``schedules``)."""
    tables.ScheduleRow.__table__.create(conn)  # type: ignore[attr-defined]


MIGRATIONS: list[tuple[int, Migration]] = [(2, _v2_placement_options), (3, _v3_schedules)]
"""Upgrade steps for versions above 1, in ascending order."""


class SchemaTooNew(RuntimeError):
    """The database was written by a newer version of the server.

    The message starts with "database schema is vN, this server expects vM" — the text
    ``docs/runbooks/operations.md`` tells operators to look for (CLI output and journal alike)."""


def refuse_newer(db: Database, *, target: int | None = None) -> int:
    """Raise :class:`SchemaTooNew` when ``db`` is newer than ``target`` (default
    :data:`SCHEMA_VERSION`); otherwise return its version. Reads only, never writes."""
    target = SCHEMA_VERSION if target is None else target
    current = db.user_version()
    if current > target:
        raise SchemaTooNew(
            f"database schema is v{current}, this server expects v{target} ({db.path} was written by a "
            "newer server); upgrade the server or restore a backup"
        )
    return current


@dataclass(frozen=True, slots=True)
class MigrationResult:
    from_version: int
    to_version: int
    created: bool = False
    backup_path: Path | None = None

    @property
    def changed(self) -> bool:
        return self.created or self.from_version != self.to_version


def migrate(
    db: Database,
    *,
    backup_dir: Path | None = None,
    steps: Sequence[tuple[int, Migration]] | None = None,
    target: int | None = None,
    now: Callable[[], datetime] | None = None,
) -> MigrationResult:
    """Bring ``db`` to ``target`` (default :data:`SCHEMA_VERSION`). See the module docstring."""
    steps = list(MIGRATIONS if steps is None else steps)
    target = SCHEMA_VERSION if target is None else target
    _check_steps(steps, target)
    current = refuse_newer(db, target=target)
    if current == 0:
        with db.connect() as conn:
            tables.metadata.create_all(conn)
            _set_version(conn, target)
        log.info("created database schema v%d at %s", target, db.path)
        return MigrationResult(0, target, created=True)
    if current == target:
        return MigrationResult(current, current)

    backup_path = None
    if backup_dir is not None:
        stamp = (now or (lambda: datetime.now(UTC)))().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_path = db.backup_to(Path(backup_dir) / f"app-{stamp}-v{current}.db")
    pending = [(version, fn) for version, fn in steps if current < version <= target]
    with db.connect() as conn:
        for version, fn in pending:
            log.info("migrating %s: v%d -> v%d", db.path, current, version)
            fn(conn)
        _set_version(conn, target)
    return MigrationResult(current, target, backup_path=backup_path)


def _check_steps(steps: Sequence[tuple[int, Migration]], target: int) -> None:
    versions = [v for v, _ in steps]
    if versions != list(range(2, target + 1)):
        raise ValueError(
            f"migration steps must cover versions 2..{target} exactly once, in order: {versions}"
        )


def _set_version(conn: Connection, version: int) -> None:
    conn.exec_driver_sql(f"PRAGMA user_version = {int(version)}")
