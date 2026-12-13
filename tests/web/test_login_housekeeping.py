"""Housekeeping purges idle sessions, not only absolute-expired ones (``lifespan.housekeeping`` with
``sessions=``, which the app passes)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

from automation_server.auth.sessions import SessionService, hash_sid
from automation_server.clock import FakeClock
from automation_server.db.engine import Database
from automation_server.db.repo import Repo
from automation_server.lifespan import housekeeping


async def _settle(predicate: Callable[[], bool], attempts: int = 100) -> bool:
    for _ in range(attempts):
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_idle_sessions_are_purged(tmp_path: Path) -> None:
    clock = FakeClock()
    db = Database(tmp_path / "app.db")
    db.migrate(backup_dir=tmp_path / "backups")
    try:
        repo = Repo(db, clock=clock)
        sessions = SessionService(repo, clock, idle_minutes=30, absolute_hours=12)
        user = repo.create_user("alice", role="admin", pw_hash="x")
        idle_sid = sessions.create(user.id)
        await clock.advance(31 * 60)  # idle past 30 min, still far from the 12 h absolute limit
        fresh_sid = sessions.create(user.id)
        task = asyncio.create_task(
            housekeeping(repo, db, clock, backup_dir=tmp_path / "nightly", sessions=sessions, first_delay_s=1)
        )
        try:
            await clock.advance(1)
            assert await _settle(lambda: repo.get_session(hash_sid(idle_sid)) is None)
            assert repo.get_session(hash_sid(fresh_sid)) is not None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert sessions.idle == timedelta(minutes=30)
    finally:
        db.close()


async def test_without_a_session_service_only_absolute_expiry_counts(tmp_path: Path) -> None:
    clock = FakeClock()
    db = Database(tmp_path / "app.db")
    db.migrate(backup_dir=tmp_path / "backups")
    try:
        repo = Repo(db, clock=clock)
        sessions = SessionService(repo, clock)
        user = repo.create_user("alice", role="admin", pw_hash="x")
        sid = sessions.create(user.id)
        task = asyncio.create_task(
            housekeeping(repo, db, clock, backup_dir=tmp_path / "nightly", first_delay_s=31 * 60)
        )
        try:
            await clock.advance(31 * 60)
            await asyncio.sleep(0.2)
            assert repo.get_session(hash_sid(sid)) is not None  # idle, but the legacy purge keeps it
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    finally:
        db.close()
