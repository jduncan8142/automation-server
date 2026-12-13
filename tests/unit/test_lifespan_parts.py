"""Lifespan helpers and small contracts: nightly backups, the hub's snapshot hook, page guards."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from automation_server.auth.elevation import ElevationStore
from automation_server.auth.guards import require_page_user
from automation_server.auth.permissions import Permission
from automation_server.auth.sessions import UserSession
from automation_server.clock import FakeClock
from automation_server.db.engine import Database
from automation_server.db.repo import Repo
from automation_server.lifespan import Background, _revoke_listener, housekeeping
from automation_server.live.hub import Hub
from automation_server.live.protocol import SnapshotMsg


async def test_nightly_backup_follows_the_newest_backup_not_uptime(
    db: Database, repo: Repo, tmp_path: Path
) -> None:
    clock = FakeClock()
    backups = tmp_path / "nightly"
    task = asyncio.create_task(housekeeping(repo, db, clock, backup_dir=backups, first_delay_s=60))
    try:
        await clock.advance(60)  # first pass shortly after start: no backup yet -> take one
        for _ in range(50):
            await asyncio.sleep(0.01)
            if list(backups.glob("app-*-nightly.db")):
                break
        made = list(backups.glob("app-*-nightly.db"))
        assert len(made) == 1
        # Pretend the process restarted: a recent backup on disk means no new one for 24 h.
        os.utime(made[0], (clock.time(), clock.time()))
        await clock.advance(3600)
        await asyncio.sleep(0.05)
        assert len(list(backups.glob("app-*-nightly.db"))) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_hub_keeps_the_snapshot_factory(fake_clock: FakeClock) -> None:
    hub = Hub(fake_clock)

    def snapshot() -> SnapshotMsg:
        return SnapshotMsg(build="b", now=1)

    conn = await hub.register(SimpleNamespace(), kind="panel", panel_slug="main", snapshot=snapshot)  # type: ignore[arg-type]
    assert conn.snapshot is snapshot and not conn.stale
    assert "snapshot" not in repr(conn)


def _request(svc: Any, session: dict[str, Any] | None = None) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/admin",
        "headers": [],
        "query_string": b"",
        "state": {"services": svc},
        "session": session or {},
    }
    return Request(scope)


def test_page_guard_policy() -> None:
    operator = UserSession("h", 1, "op", "operator", None, datetime.now(UTC), datetime.now(UTC))
    sessions = SimpleNamespace(resolve=lambda sid: operator if sid == "good" else None)
    svc = SimpleNamespace(auth=SimpleNamespace(sessions=sessions))
    anonymous = require_page_user(_request(svc), Permission.STATUS_VIEW)
    assert isinstance(anonymous, Response) and anonymous.status_code == 303
    assert anonymous.headers["location"] == "/login" and anonymous.headers["cache-control"] == "no-store"
    forbidden = require_page_user(_request(svc, {"sid": "good"}), Permission.CONFIG_EDIT)
    assert isinstance(forbidden, Response) and forbidden.status_code == 403
    assert require_page_user(_request(svc, {"sid": "good"}), Permission.STATUS_VIEW) is operator


async def test_revoked_panel_token_ends_its_elevations_and_closes_its_sockets(
    fake_clock: FakeClock,
) -> None:
    """Wave 2 integration: ``PanelAuth`` revoke listeners run in DB code (often a worker thread);
    the lifespan's listener hands off to the loop, ends that kiosk's elevations and closes its
    sockets (4401)."""
    elevations = ElevationStore(fake_clock)
    revoked_elev = elevations.start(1, "token:abc")
    kept_elev = elevations.start(1, "token:other")
    calls: list[tuple[str, str]] = []

    class FakeHub:
        def publish_elevation_end(self, elev_hash: str) -> None:
            calls.append(("elevation_end", elev_hash))

        async def close_token(self, token_id: str) -> int:
            calls.append(("close_token", token_id))
            return 1

    bg = Background()
    listener = _revoke_listener(SimpleNamespace(elevations=elevations), FakeHub(), bg)  # type: ignore[arg-type]
    await asyncio.to_thread(listener, "abc")
    for _ in range(20):
        await asyncio.sleep(0)
    await bg.cancel_all()
    assert [kind for kind, _ in calls] == ["elevation_end", "close_token"]
    assert calls[1] == ("close_token", "abc")
    assert elevations.check(revoked_elev, panel_id=1, holder="token:abc") is None
    assert elevations.check(kept_elev, panel_id=1, holder="token:other") is not None


async def test_shutdown_waits_for_a_housekeeping_step_running_in_a_worker_thread(
    db: Database, repo: Repo, tmp_path: Path, monkeypatch: Any
) -> None:
    """Wave 4 F18: cancelling housekeeping mid-pass must not return while its worker thread still
    holds a DB connection (the lifespan closes the database right after ``cancel_all``). The step in
    flight finishes, the rest of the pass is skipped, and the task ends cancelled."""
    import threading

    clock = FakeClock()
    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []
    real_get_setting = repo.get_setting

    def slow_get_setting(key: str) -> Any:
        calls.append(key)
        entered.set()
        release.wait(5)
        return real_get_setting(key)

    def purge(**_kwargs: Any) -> int:
        calls.append("purge")
        return 0

    monkeypatch.setattr(repo, "get_setting", slow_get_setting)
    monkeypatch.setattr(repo, "delete_expired_sessions", purge)
    bg = Background()
    task = bg.spawn(
        housekeeping(repo, db, clock, backup_dir=tmp_path / "nightly", first_delay_s=60), name="hk"
    )
    await clock.advance(60)
    for _ in range(500):
        if entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered.is_set()
    stopping = asyncio.create_task(bg.cancel_all())
    await asyncio.sleep(0.1)
    assert not stopping.done()  # still waiting for the worker thread
    release.set()
    await asyncio.wait_for(stopping, 5)
    assert task.cancelled()
    assert calls == ["audit.retention_days"]  # the in-flight step finished; nothing after it ran
    assert db.engine.pool.checkedout() == 0
