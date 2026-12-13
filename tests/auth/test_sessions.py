"""Server-side sessions: rotation, idle/absolute expiry, revocation, socket re-check (architecture §9.2)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from automation_server.auth.sessions import (
    SESSION_SID_KEY,
    SessionService,
    end_session,
    hash_sid,
    session_sid,
    session_watchdog,
    start_session,
)
from automation_server.clock import FakeClock
from automation_server.db.repo import Repo, UserRecord

Tick = Callable[[float], None]


@pytest.fixture
def user(repo: Repo) -> UserRecord:
    return repo.create_user("alice", role="admin", pw_hash="unused")


@pytest.fixture
def sessions(repo: Repo, fake_clock: FakeClock) -> SessionService:
    return SessionService(repo, fake_clock, idle_minutes=30, absolute_hours=12)


def test_create_stores_only_the_hash(sessions: SessionService, repo: Repo, user: UserRecord) -> None:
    sid = sessions.create(user.id, ip="10.0.0.5", user_agent="UA")
    assert len(sid) >= 43
    record = repo.get_session(hash_sid(sid))
    assert record is not None and record.ip == "10.0.0.5" and record.user_agent == "UA"
    assert repo.get_session(sid) is None  # the raw sid is never a key
    live = sessions.resolve(sid)
    assert live is not None and live.username == "alice" and live.role == "admin"
    assert live.sid_hash == hash_sid(sid)


def test_unknown_or_empty_sid(sessions: SessionService) -> None:
    assert sessions.resolve(None) is None
    assert sessions.resolve("") is None
    assert sessions.resolve("not-a-session") is None


def test_rotation_deletes_the_old_session(sessions: SessionService, repo: Repo, user: UserRecord) -> None:
    old = sessions.create(user.id)
    new = sessions.rotate(old, user.id)
    assert new != old
    assert sessions.resolve(old) is None and repo.get_session(hash_sid(old)) is None
    assert sessions.resolve(new) is not None


def test_idle_timeout(sessions: SessionService, repo: Repo, user: UserRecord, tick: Tick) -> None:
    sid = sessions.create(user.id)
    tick(29 * 60)
    assert sessions.resolve(sid) is not None  # touches last_seen
    tick(29 * 60)
    assert sessions.resolve(sid) is not None  # still within 30 min of the last touch
    tick(30 * 60)
    assert sessions.resolve(sid) is None
    assert repo.get_session(hash_sid(sid)) is None  # expired rows are deleted when seen


def test_absolute_timeout_despite_activity(sessions: SessionService, user: UserRecord, tick: Tick) -> None:
    sid = sessions.create(user.id)
    for _ in range(12 * 4 - 1):  # active every 15 min for 11 h 45 min
        tick(15 * 60)
        assert sessions.resolve(sid) is not None
    tick(15 * 60)
    assert sessions.resolve(sid) is None


def test_last_seen_written_at_most_once_a_minute(
    sessions: SessionService, repo: Repo, user: UserRecord, tick: Tick
) -> None:
    sid = sessions.create(user.id)
    first = repo.get_session(hash_sid(sid))
    assert first is not None
    tick(30)
    sessions.resolve(sid)
    assert repo.get_session(hash_sid(sid)).last_seen_at == first.last_seen_at  # type: ignore[union-attr]
    tick(31)
    sessions.resolve(sid)
    assert repo.get_session(hash_sid(sid)).last_seen_at > first.last_seen_at  # type: ignore[union-attr]


def test_resolve_hash_does_not_extend_idle_by_default(
    sessions: SessionService, user: UserRecord, tick: Tick
) -> None:
    sid = sessions.create(user.id)
    for _ in range(2):
        tick(10 * 60)
        assert sessions.resolve_hash(hash_sid(sid)) is not None  # socket re-check: no touch
    tick(10 * 60)  # 30 min after the last real activity (creation)
    assert sessions.resolve_hash(hash_sid(sid)) is None


def test_logout_and_admin_kill(sessions: SessionService, user: UserRecord) -> None:
    a, b = sessions.create(user.id), sessions.create(user.id)
    assert sessions.revoke(a) and sessions.resolve(a) is None
    assert not sessions.revoke(a) and not sessions.revoke("")
    assert [s.sid_hash for s in sessions.list_sessions(user.id)] == [hash_sid(b)]
    assert sessions.revoke_hash(hash_sid(b)) and sessions.resolve(b) is None


def test_password_change_keeps_only_the_current_session(sessions: SessionService, user: UserRecord) -> None:
    current, other1, other2 = (sessions.create(user.id) for _ in range(3))
    assert sessions.revoke_user(user.id, except_sid_hash=hash_sid(current)) == 2
    assert sessions.resolve(current) is not None
    assert sessions.resolve(other1) is None and sessions.resolve(other2) is None


def test_disabled_or_deleted_user_loses_sessions(
    sessions: SessionService, repo: Repo, user: UserRecord
) -> None:
    sid = sessions.create(user.id)
    repo.update_user(user.id, active=False)
    assert sessions.resolve(sid) is None
    assert repo.get_session(hash_sid(sid)) is None
    bob = repo.create_user("bob", role="operator", pw_hash="unused")
    sid2 = sessions.create(bob.id)
    repo.delete_user(bob.id)  # cascades
    assert sessions.resolve(sid2) is None


def test_purge_expired(sessions: SessionService, user: UserRecord, tick: Tick) -> None:
    old = sessions.create(user.id)
    tick(31 * 60)
    fresh = sessions.create(user.id)
    assert sessions.purge_expired() == 1
    assert sessions.resolve(fresh) is not None and sessions.resolve(old) is None


def test_cookie_session_helpers() -> None:
    cookie_session: dict[str, object] = {"stale": 1, SESSION_SID_KEY: "old"}
    start_session(cookie_session, "new")
    assert cookie_session == {SESSION_SID_KEY: "new"}
    assert session_sid(cookie_session) == "new"
    assert session_sid({SESSION_SID_KEY: 7}) is None and session_sid(None) is None
    end_session(cookie_session)
    assert cookie_session == {}


async def test_session_watchdog_returns_when_revoked(
    sessions: SessionService, user: UserRecord, fake_clock: FakeClock
) -> None:
    sid = sessions.create(user.id)
    task = asyncio.create_task(session_watchdog(sessions, hash_sid(sid), fake_clock))
    for _ in range(3):
        await fake_clock.advance(60, wait_threads=True)  # each re-check hops to a thread
        assert not task.done()
    sessions.revoke(sid)
    await fake_clock.advance(60, wait_threads=True)
    assert task.done()
    await task


async def test_session_watchdog_notices_idle_expiry(
    sessions: SessionService, user: UserRecord, fake_clock: FakeClock
) -> None:
    sid = sessions.create(user.id)
    task = asyncio.create_task(session_watchdog(sessions, hash_sid(sid), fake_clock, interval_s=60))
    await fake_clock.advance(29 * 60, wait_threads=True)  # each re-check hops to a thread
    assert not task.done()
    await fake_clock.advance(2 * 60, wait_threads=True)  # 31 idle minutes
    assert task.done()
    await task
