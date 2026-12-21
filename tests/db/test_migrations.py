"""PRAGMA user_version migrations: fresh, re-open, upgrade with backup, refuse newer."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from automation_server.db.engine import Database
from automation_server.db.migrations import SCHEMA_VERSION, SchemaTooNew, migrate

EXPECTED_TABLES = {
    "users",
    "sessions",
    "devices",
    "controls",
    "control_options",
    "bindings",
    "panels",
    "panel_controls",
    "panel_tokens",
    "pairing_codes",
    "pins",
    "settings",
    "control_memory",
    "audit_log",
    "api_tokens",
    "schedules",
}


def v1_database(path: Path) -> Database:
    """A database exactly as a v1 server left it: the current tables minus what later versions added
    (v2: ``panel_controls.options``, v3: ``schedules``), stamped ``user_version = 1``."""
    db = Database(path)
    migrate(db, steps=[], target=1)
    with db.connect() as conn:
        conn.exec_driver_sql("ALTER TABLE panel_controls DROP COLUMN options")
        conn.exec_driver_sql("DROP TABLE schedules")
    return db


def columns(path: Path, table: str) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def tables(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_fresh_database_gets_full_schema(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    result = db.migrate(backup_dir=tmp_path / "backups")
    assert result.created and result.to_version == SCHEMA_VERSION == 3
    assert db.user_version() == 3
    assert tables(db.path) >= EXPECTED_TABLES
    assert db.pragma("journal_mode") == "wal"
    assert db.pragma("foreign_keys") == 1
    with closing(sqlite3.connect(db.path)) as conn:
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        user_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='users'").fetchone()[0]
    assert "audit_ts" in indexes
    assert "NOCASE" in user_sql and "CHECK (role IN ('admin','operator'))" in user_sql
    assert not (tmp_path / "backups").exists()  # nothing to back up on create
    db.close()


def test_reopen_is_a_noop(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.migrate()
    db.close()
    again = Database(tmp_path / "app.db")
    result = again.migrate(backup_dir=tmp_path / "backups")
    assert not result.changed and result.from_version == 3
    again.close()


def test_refuses_newer_schema(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.migrate()
    with db.connect() as conn:
        conn.exec_driver_sql("PRAGMA user_version = 99")
    with pytest.raises(SchemaTooNew, match="99"):
        db.migrate(backup_dir=tmp_path / "backups")
    assert db.user_version() == 99  # untouched
    db.close()


def test_upgrade_backs_up_then_applies_steps_in_one_transaction(tmp_path: Path) -> None:
    db = v1_database(tmp_path / "app.db")
    with db.connect() as conn:
        conn.exec_driver_sql("INSERT INTO settings (key, value, updated_at) VALUES ('k', '1', 'now')")

    def add_column(conn) -> None:  # type: ignore[no-untyped-def]
        conn.exec_driver_sql("ALTER TABLE settings ADD COLUMN note TEXT")

    stamp = datetime(2026, 10, 18, 3, 0, tzinfo=UTC)
    result = migrate(
        db, backup_dir=tmp_path / "backups", steps=[(2, add_column)], target=2, now=lambda: stamp
    )
    assert result.from_version == 1 and result.to_version == 2
    assert result.backup_path == tmp_path / "backups" / "app-20261018T030000Z-v1.db"
    assert result.backup_path.exists()
    with closing(sqlite3.connect(result.backup_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT value FROM settings WHERE key='k'").fetchone()[0] == "1"
    assert db.user_version() == 2
    db.close()


def test_failed_step_rolls_back(tmp_path: Path) -> None:
    db = v1_database(tmp_path / "app.db")

    def good(conn) -> None:  # type: ignore[no-untyped-def]
        conn.exec_driver_sql("CREATE TABLE scratch (x INTEGER)")

    def bad(conn) -> None:  # type: ignore[no-untyped-def]
        raise RuntimeError("step failed")

    with pytest.raises(RuntimeError):
        migrate(db, steps=[(2, good), (3, bad)], target=3)
    assert db.user_version() == 1
    assert "scratch" not in tables(db.path)  # DDL rolled back too
    db.close()


def test_v2_adds_the_placement_look_filter_column(tmp_path: Path) -> None:
    """A v1 database (before issue #13) upgrades in place: placements keep their rows and read back
    with no look filter (NULL = every option)."""
    from automation_server.core.model import Control, ControlKind, Option, Panel, Placement, SiteConfig
    from automation_server.db.repo import Repo

    db = v1_database(tmp_path / "app.db")
    assert "options" not in columns(db.path, "panel_controls")
    with db.connect() as conn:
        conn.exec_driver_sql(
            "INSERT INTO controls (id, kind, label, params, created_at, updated_at) "
            "VALUES ('room.lights', 'scene_group', 'Lights', '{}', 'now', 'now')"
        )
        conn.exec_driver_sql(
            "INSERT INTO panels (slug, name, theme, allowed_cidrs, settings, created_at, updated_at) "
            "VALUES ('main', 'Main', 'dark', '[]', '{}', 'now', 'now')"
        )
        conn.exec_driver_sql(
            "INSERT INTO panel_controls (panel_id, control_id, section, position) "
            "VALUES ((SELECT id FROM panels WHERE slug = 'main'), 'room.lights', 'main', 0)"
        )
    result = db.migrate(backup_dir=tmp_path / "backups")
    assert (result.from_version, result.to_version) == (1, SCHEMA_VERSION) and result.backup_path is not None
    assert "options" in columns(db.path, "panel_controls")
    assert "options" not in columns(result.backup_path, "panel_controls")
    repo = Repo(db)
    (panel,) = repo.load_site().panels
    assert panel.placements == (Placement(control="room.lights"),)
    looks = (Option(key="a", label="A"), Option(key="b", label="B"))
    site = SiteConfig(
        controls=(Control(id="room.lights", kind=ControlKind.SCENE_GROUP, label="Lights", options=looks),),
        panels=(
            Panel(slug="main", name="Main", placements=(Placement(control="room.lights", options=("b",)),)),
        ),
    )
    repo.replace_site(site)
    assert repo.load_site().panels[0].placements[0].options == ("b",)
    db.close()


def test_v3_adds_the_schedules_table(tmp_path: Path) -> None:
    """A v2 database gains an empty ``schedules`` table; existing rows are untouched."""
    from datetime import time

    from automation_server.db.repo import Repo, ScheduleFields

    db = Database(tmp_path / "app.db")
    migrate(db, steps=[(2, lambda conn: None)], target=2)
    with db.connect() as conn:
        conn.exec_driver_sql("DROP TABLE schedules")
    assert "schedules" not in tables(db.path)
    result = db.migrate(backup_dir=tmp_path / "backups")
    assert (result.from_version, result.to_version) == (2, 3) and result.backup_path is not None
    assert "schedules" in tables(db.path) and "schedules" not in tables(result.backup_path)
    repo = Repo(db)
    fields = ScheduleFields(
        name="Tree", enabled=True, control_id="decor.tree", value="on", repeat="weekly", at_time=time(17, 0),
        days=frozenset({0, 6}),
    )  # fmt: skip
    created = repo.create_schedule(fields)
    assert repo.list_schedules() == [created] and created.days == frozenset({0, 6})
    db.close()


def test_step_list_must_be_contiguous(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    with pytest.raises(ValueError):
        migrate(db, steps=[(3, lambda c: None)], target=3)
    with pytest.raises(ValueError):
        migrate(db, steps=[], target=2)
    db.close()


def test_foreign_keys_are_enforced(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.migrate()
    with pytest.raises(IntegrityError), db.connect() as conn:
        conn.exec_driver_sql(
            "INSERT INTO sessions (sid_hash, user_id, created_at, last_seen_at, expires_at) "
            "VALUES ('h', 12345, 'a', 'a', 'a')"
        )
    db.close()


def test_backup_to(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.migrate()
    path = db.backup_to(tmp_path / "copy" / "app.db")
    assert path.exists() and tables(path) >= EXPECTED_TABLES
    db.close()


def test_close_never_strands_a_connection_that_is_still_checked_out(tmp_path: Path) -> None:
    """Wave 4 F18: ``close()`` while a worker thread still holds a pooled connection. That connection
    comes back after ``engine.dispose()``; it must be closed then, not parked in the discarded pool
    until garbage collection (Python 3.13 reports that as an unclosed database: a ResourceWarning,
    which this suite turns into an error in whatever test happens to collect it)."""
    import gc
    import warnings

    db = Database(tmp_path / "app.db")
    db.migrate()
    conn = db.engine.connect()
    conn.exec_driver_sql("SELECT 1")  # a real DBAPI connection is checked out now
    db.close()
    assert db.closed
    conn.close()  # the late check-in (the worker finished after shutdown began)
    del conn
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]
