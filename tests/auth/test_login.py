"""The login flow (architecture §9.1): generic errors, throttle 401→429, hard disable at 100, rehash,
session rotation — as a unit and end to end through ``create_app`` with test-only routes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from automation_server.app import create_app
from automation_server.auth.guards import client_ip, current_user, session_sid_of
from automation_server.auth.passwords import Passwords
from automation_server.auth.sessions import SessionService, authenticate, end_session, hash_sid, start_session
from automation_server.auth.throttle import Throttle, retry_after_header
from automation_server.clock import FakeClock
from automation_server.db.repo import Repo
from automation_server.services import Services, services
from automation_server.settings import Settings

PASSWORD = "the river runs deep at midnight"
SAME_ORIGIN = {"origin": "http://testserver"}


# --------------------------------------------------------------------------- unit
@pytest.fixture
def sessions(repo: Repo, fake_clock: FakeClock) -> SessionService:
    return SessionService(repo, fake_clock)


@pytest.fixture
def alice(repo: Repo, fast_passwords: Passwords) -> int:
    return repo.create_user("alice", role="admin", pw_hash=fast_passwords.hash(PASSWORD)).id


async def _login(
    repo: Repo,
    passwords: Passwords,
    throttle: Throttle,
    sessions: SessionService,
    password: str,
    **kwargs: Any,
) -> Any:
    kwargs.setdefault("username", "alice")
    kwargs.setdefault("ip", "10.0.0.5")
    return await authenticate(repo, passwords, throttle, sessions, password=password, **kwargs)


async def test_login_ok_rotates_and_records(
    repo: Repo,
    fast_passwords: Passwords,
    sessions: SessionService,
    fake_clock: FakeClock,
    alice: int,
    audit: Any,
) -> None:
    throttle = Throttle(fake_clock)
    old_sid = sessions.create(alice)
    result = await _login(
        repo, fast_passwords, throttle, sessions, PASSWORD, username=" Alice ", old_sid=old_sid, audit=audit
    )
    assert result.ok and result.sid and result.user.id == alice
    assert repo.get_session(hash_sid(old_sid)) is None  # rotated
    assert sessions.resolve(result.sid) is not None
    assert repo.get_user(alice).last_login_at is not None  # type: ignore[union-attr]
    assert audit.actions() == ["login_ok"]


async def test_unknown_user_and_wrong_password_look_the_same(
    repo: Repo,
    fast_passwords: Passwords,
    sessions: SessionService,
    fake_clock: FakeClock,
    alice: int,
    audit: Any,
) -> None:
    throttle = Throttle(fake_clock)
    wrong = await _login(repo, fast_passwords, throttle, sessions, "not the password at all", audit=audit)
    unknown = await _login(
        repo, fast_passwords, throttle, sessions, PASSWORD, username="mallory", audit=audit
    )
    for result in (wrong, unknown):
        assert not result.ok and result.sid is None and result.user is None and not result.throttled
    assert repo.get_user(alice).consecutive_failures == 1  # type: ignore[union-attr]
    assert [r["detail"]["reason"] for r in audit.rows] == ["bad_password", "unknown_user"]


async def test_throttle_math_401_then_429(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)
    waits = []
    for _ in range(5):
        result = await _login(repo, fast_passwords, throttle, sessions, "wrong password, try again")
        assert not result.ok and not result.throttled  # 401
        waits.append(result.retry_after)
    assert waits == [0, 0, 0, 0, 1.0]
    refused = await _login(repo, fast_passwords, throttle, sessions, PASSWORD)
    assert refused.throttled and refused.retry_after == pytest.approx(
        1.0
    )  # 429, even with the right password
    assert retry_after_header(refused.retry_after) == "1"
    await fake_clock.advance(1.0)
    assert (await _login(repo, fast_passwords, throttle, sessions, "still wrong, sadly")).retry_after == 2.0
    await fake_clock.advance(2.0)
    ok = await _login(repo, fast_passwords, throttle, sessions, PASSWORD)
    assert ok.ok
    assert throttle.wait("u:alice") == 0 and throttle.wait("ip:10.0.0.5") == 0  # success resets
    assert throttle.failures("ip:10.0.0.5") == 0  # every failure on the address was alice's own


async def test_parallel_login_burst_is_throttled(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)
    results = await asyncio.gather(
        *(_login(repo, fast_passwords, throttle, sessions, f"guess number {n} is wrong") for n in range(20))
    )
    assert sum(not r.throttled for r in results) == 5
    assert repo.get_user(alice).consecutive_failures == 5  # type: ignore[union-attr]


async def test_throttle_is_per_username_and_per_ip(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    throttle = Throttle(fake_clock, free=0)
    await _login(repo, fast_passwords, throttle, sessions, "wrong", ip="10.0.0.66")
    from_elsewhere = await _login(repo, fast_passwords, throttle, sessions, PASSWORD, ip="10.0.0.7")
    assert from_elsewhere.throttled  # u:alice is locked wherever the attempt comes from
    other_user = await _login(
        repo, fast_passwords, throttle, sessions, PASSWORD, username="bob", ip="10.0.0.66"
    )
    assert other_user.throttled  # ip:10.0.0.66 is locked for every username


async def test_hard_disable_at_one_hundred(
    repo: Repo,
    fast_passwords: Passwords,
    sessions: SessionService,
    fake_clock: FakeClock,
    alice: int,
    audit: Any,
) -> None:
    throttle = Throttle(fake_clock, free=1_000)  # backoff is tested above; here only the DB counter
    sessions.create(alice)  # alice is logged in somewhere while the attack runs
    for n in range(1, 100):
        result = await _login(repo, fast_passwords, throttle, sessions, f"wrong guess number {n}")
        assert not result.disabled
    assert repo.get_user(alice).active  # type: ignore[union-attr]
    hundredth = await _login(repo, fast_passwords, throttle, sessions, "wrong guess number 100", audit=audit)
    assert (
        hundredth.disabled and hundredth.user is not None and hundredth.user.id == alice
    )  # → hub.close_user
    user = repo.get_user(alice)
    assert user is not None and not user.active and user.consecutive_failures == 100
    assert "user_disabled" in audit.actions()
    assert sessions.list_sessions(alice) == []  # the live session died with the disable, not lazily
    # Disabled: even the right password fails, with the same generic answer.
    assert not (await _login(repo, fast_passwords, throttle, sessions, PASSWORD)).ok
    repo.unlock_user(alice)
    assert (await _login(repo, fast_passwords, throttle, sessions, PASSWORD)).ok


async def test_success_resets_the_failure_counter(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    throttle = Throttle(fake_clock, free=100)
    for _ in range(3):
        await _login(repo, fast_passwords, throttle, sessions, "nope nope nope nope")
    assert (await _login(repo, fast_passwords, throttle, sessions, PASSWORD)).ok
    assert repo.get_user(alice).consecutive_failures == 0  # type: ignore[union-attr]


async def test_profile_change_rehashes_transparently(
    repo: Repo, sessions: SessionService, fake_clock: FakeClock
) -> None:
    owasp = Passwords("owasp")
    user = repo.create_user("carol", role="operator", pw_hash=owasp.hash(PASSWORD))
    changed_at = user.password_changed_at
    result = await authenticate(
        repo,
        Passwords("recommended"),
        Throttle(fake_clock),
        sessions,
        username="carol",
        password=PASSWORD,
        ip=None,
    )
    assert result.ok
    stored = repo.get_user(user.id)
    assert stored is not None and "m=65536" in stored.pw_hash
    assert stored.password_changed_at == changed_at  # an upgrade is not a password change


async def test_failure_alerts_before_the_hard_disable(
    repo: Repo,
    fast_passwords: Passwords,
    sessions: SessionService,
    fake_clock: FakeClock,
    alice: int,
    audit: Any,
) -> None:
    throttle = Throttle(fake_clock, free=1_000)
    for n in range(55):
        await _login(repo, fast_passwords, throttle, sessions, f"wrong guess {n}", audit=audit)
    alerts = [row["detail"]["failures"] for row in audit.rows if row["action"] == "login_failures_alert"]
    assert alerts == [10, 50]


async def test_overlong_usernames_are_unknown_and_share_one_key(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, audit: Any
) -> None:
    """Gate finding: a 5 MB username became a 5 MB throttle key kept for 24 h."""
    throttle = Throttle(fake_clock, free=100)
    for n in range(5):
        result = await _login(
            repo,
            fast_passwords,
            throttle,
            sessions,
            PASSWORD,
            username=f"{n}" * 1_000_000,
            ip=f"fd00::{n}",
            audit=audit,
        )
        assert not result.ok and not result.throttled
    keys = set(throttle._entries)
    assert "u:#overlong" in keys and max(len(k) for k in keys) < 100
    assert throttle.failures("u:#overlong") == 5
    assert all(len(row["actor_id"] or "") <= 64 for row in audit.rows)


async def test_blank_stored_hash_is_never_a_login(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock
) -> None:
    """Gate finding: ``pw_hash = ''`` (e.g. blanked in SQLite to lock an account) logged in with the
    dummy-hash literal."""
    repo.create_user("blank", role="admin", pw_hash="")
    for guess in ("dummy-password-for-timing-equalization", "", PASSWORD):
        result = await _login(repo, fast_passwords, Throttle(fake_clock), sessions, guess, username="blank")
        assert not result.ok and result.sid is None


async def test_a_login_does_not_clear_the_address_after_username_spraying(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    """Gate finding: an insider could spray usernames and then reset ``ip:`` with their own login."""
    throttle = Throttle(fake_clock, free=10)
    for n in range(4):
        await _login(repo, fast_passwords, throttle, sessions, "guess", username=f"victim{n}", ip="10.0.0.66")
    assert (await _login(repo, fast_passwords, throttle, sessions, PASSWORD, ip="10.0.0.66")).ok
    assert throttle.failures("ip:10.0.0.66") == 4  # the sprayed failures stay (alice's own is refunded)
    assert throttle.failures("u:alice") == 0


async def test_a_remembered_device_is_not_locked_out_by_an_attacker_elsewhere(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    """Gate finding (lockout DoS): an attacker rotating addresses held ``u:alice`` locked so the real
    admin was refused 95 of 95 times and disabled within a day."""
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)
    first = await _login(repo, fast_passwords, throttle, sessions, PASSWORD, ip="10.0.0.5")  # her desk
    assert first.ok and first.device_cookie
    for n in range(30):  # the attacker retries from fresh addresses each time u:alice unlocks
        await fake_clock.advance(throttle.wait("u:alice"))
        await _login(repo, fast_passwords, throttle, sessions, f"guess {n}", ip=f"10.66.0.{n}")
    stranger = await _login(repo, fast_passwords, throttle, sessions, PASSWORD, ip="10.77.0.1")
    assert stranger.throttled  # a browser that never signed in is still held by the global key
    assert repo.get_user(alice).consecutive_failures > 0  # type: ignore[union-attr]
    desk = await _login(
        repo, fast_passwords, throttle, sessions, PASSWORD, ip="10.0.0.99", device=first.device_cookie
    )
    assert desk.ok  # her browser has its own u:alice@device:<id> key (even on a new DHCP address)
    assert repo.get_user(alice).consecutive_failures == 0  # type: ignore[union-attr]  # disable postponed
    assert throttle.wait("u:alice") > 0  # and the attacker gets no fresh free guesses from her login


async def test_remembered_devices_survive_a_restart(
    repo: Repo, fast_passwords: Passwords, fake_clock: FakeClock, alice: int
) -> None:
    """Wave 4 F05: known clients were remembered in memory, so after a restart every client was a
    stranger again and an attacker's guesses locked the real admin's own desk out."""
    key = b"k" * 32  # secrets/session_key → SecretStore.login_key: the same across restarts
    before = SessionService(repo, fake_clock, key=key)
    first = await _login(repo, fast_passwords, Throttle(fake_clock), before, PASSWORD)
    assert first.ok and first.device_cookie

    after, throttle = SessionService(repo, fake_clock, key=key), Throttle(fake_clock)  # restart
    for n in range(9):  # an attacker on another machine, honouring Retry-After
        await fake_clock.advance(throttle.wait("u:alice"))
        await _login(repo, fast_passwords, throttle, after, f"guess {n}", ip="10.66.0.1")
    assert throttle.wait("u:alice") > 0
    desk = await _login(repo, fast_passwords, throttle, after, PASSWORD, device=first.device_cookie)
    assert desk.ok and not desk.throttled
    assert repo.get_user(alice).consecutive_failures == 0  # type: ignore[union-attr]


async def test_a_device_cookie_only_counts_for_the_account_it_remembers(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    repo.create_user("bob", role="operator", pw_hash=fast_passwords.hash(PASSWORD))
    throttle = Throttle(fake_clock, free=0)
    bobs = await _login(repo, fast_passwords, throttle, sessions, PASSWORD, username="bob")
    assert bobs.ok and bobs.device_cookie
    await _login(repo, fast_passwords, throttle, sessions, "wrong", ip="10.66.0.1")  # locks u:alice
    for cookie in (
        bobs.device_cookie,  # bob's browser is no remembered device of alice
        "A" * 22 + "." + "B" * 16,  # a made-up tag
        SessionService(repo, fake_clock).remember_device(None, repo.get_user(alice)),  # type: ignore[arg-type]
    ):  # (the last one is a real tag under another server's key)
        refused = await _login(
            repo, fast_passwords, throttle, sessions, PASSWORD, ip="10.0.0.7", device=cookie
        )
        assert refused.throttled


async def test_a_password_change_forgets_the_accounts_devices(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    first = await _login(repo, fast_passwords, Throttle(fake_clock), sessions, PASSWORD)
    record = repo.get_user(alice)
    assert record is not None and first.device_cookie
    assert sessions.remembered_device(first.device_cookie, record) is not None
    await fake_clock.advance(1.0)
    repo.set_password_hash(alice, fast_passwords.hash(PASSWORD + " again"))  # moves password_changed_at
    changed = repo.get_user(alice)
    assert changed is not None and changed.password_changed_at != record.password_changed_at
    assert sessions.remembered_device(first.device_cookie, changed) is None


async def test_remembered_device_failures_still_count_towards_the_disable(
    repo: Repo, fast_passwords: Passwords, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    """NIST caps consecutive failures on the account: a copied cookie must not buy unlimited guesses."""
    first = await _login(repo, fast_passwords, Throttle(fake_clock), sessions, PASSWORD)
    throttle = Throttle(fake_clock, free=1_000)
    for n in range(3):
        result = await _login(
            repo, fast_passwords, throttle, sessions, f"wrong {n}", device=first.device_cookie
        )
        assert not result.ok
    assert repo.get_user(alice).consecutive_failures == 3  # type: ignore[union-attr]
    assert throttle.failures("u:alice") == 0  # on the device's own key, not the shared one


async def test_failed_sign_ins_never_audit_what_was_typed_for_unknown_names(
    repo: Repo,
    fast_passwords: Passwords,
    sessions: SessionService,
    fake_clock: FakeClock,
    alice: int,
    audit: Any,
) -> None:
    """Wave 4 F25: a password typed into the username box reached the audit log (and so every
    operator and the CSV export) verbatim."""
    secret = "correct-horse-battery-typo-in-username"
    throttle = Throttle(fake_clock, free=1)
    for _ in range(2):
        await _login(repo, fast_passwords, throttle, sessions, PASSWORD, username=secret, audit=audit)
    refused = await _login(repo, fast_passwords, throttle, sessions, PASSWORD, username=secret, audit=audit)
    assert refused.throttled
    await _login(repo, fast_passwords, Throttle(fake_clock), sessions, "wrong", audit=audit)
    rows = [(r["actor_id"], r["detail"]["reason"]) for r in audit.rows]
    assert all(secret not in repr(row) for row in audit.rows)
    masked = sessions.masked_username(secret)
    assert masked.startswith("unknown user #") and len(masked) == len("unknown user #") + 8
    assert rows == [
        (masked, "unknown_user"),
        (masked, "unknown_user"),  # repeats correlate
        (masked, "throttled"),  # the coalesced refusal row is masked too
        ("alice", "bad_password"),  # an existing account is named
    ]
    assert sessions.masked_username("someone-else") != masked


async def test_throttled_refusals_are_audited_coalesced(
    repo: Repo,
    fast_passwords: Passwords,
    sessions: SessionService,
    fake_clock: FakeClock,
    alice: int,
    audit: Any,
) -> None:
    """Gate finding: an unauthenticated flood of refusals wrote one audit row each (disk fill, and real
    events pushed out of the buffer)."""
    throttle = Throttle(fake_clock, free=0, base_s=900.0, cap_s=900.0)
    await _login(repo, fast_passwords, throttle, sessions, "wrong", audit=audit)
    before = len(audit.rows)
    for n in range(300):
        result = await _login(
            repo, fast_passwords, throttle, sessions, PASSWORD, ip=f"fd00::{n}", audit=audit
        )
        assert result.throttled
    rows = audit.rows[before:]
    assert len(rows) == 1 and rows[0]["detail"]["reason"] == "throttled"
    await fake_clock.advance(900)
    ok = await _login(repo, fast_passwords, throttle, sessions, PASSWORD, audit=audit)
    assert ok.ok and audit.rows[-1]["detail"]["refused_unlogged"] == 299


async def test_logins_are_shed_when_the_verify_queue_is_full(
    repo: Repo,
    fast_passwords: Passwords,
    sessions: SessionService,
    fake_clock: FakeClock,
    alice: int,
    audit: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fast_passwords, "busy", lambda: True)
    throttle = Throttle(fake_clock)
    result = await _login(repo, fast_passwords, throttle, sessions, PASSWORD, audit=audit)
    assert result.throttled and result.retry_after == 1.0
    assert len(throttle) == 0  # nothing was charged
    assert audit.rows[0]["detail"]["reason"] == "busy"


async def test_the_failure_count_is_written_while_the_password_is_verified(
    repo: Repo, sessions: SessionService, fake_clock: FakeClock, alice: int
) -> None:
    """Gate finding (enumeration by timing): the known-user failure write used to follow the verify.
    It now overlaps it: the verify below only finishes once the write has started."""
    import threading

    from pwdlib import PasswordHash
    from pwdlib.hashers.argon2 import Argon2Hasher

    write_started = threading.Event()
    seen_during_verify: list[bool] = []

    class WatchingHasher(Argon2Hasher):
        def verify(self, password: str | bytes, hash: str | bytes) -> bool:
            seen_during_verify.append(write_started.wait(5))
            return super().verify(password, hash)

    original = repo.record_login_failure

    def record(user_id: int, **kwargs: Any) -> int:
        write_started.set()
        return original(user_id, **kwargs)

    repo.record_login_failure = record  # type: ignore[method-assign]
    passwords = Passwords(
        hasher=PasswordHash((WatchingHasher(memory_cost=1024, time_cost=1, parallelism=1),))
    )
    passwords.dummy_hash  # noqa: B018  (precompute outside the watched verify)
    seen_during_verify.clear()
    result = await _login(repo, passwords, Throttle(fake_clock), sessions, "not it")
    assert not result.ok and seen_during_verify == [True]
    assert repo.get_user(alice).consecutive_failures == 1  # type: ignore[union-attr]
    ok = await _login(repo, passwords, Throttle(fake_clock), sessions, PASSWORD)
    assert ok.ok and repo.get_user(alice).consecutive_failures == 0  # type: ignore[union-attr]


# --------------------------------------------------------------------------- end to end
async def _t_login(request: Request) -> Response:
    svc = services(request)
    form = await request.form()
    result = await authenticate(
        svc.repo,
        svc.auth.passwords,
        svc.auth.login_throttle,
        svc.auth.sessions,
        username=str(form.get("username", "")),
        password=str(form.get("password", "")),
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
        old_sid=session_sid_of(request),
        disable_after=svc.settings.security.hard_disable_after,
        audit=svc.audit,
    )
    if result.throttled:
        return PlainTextResponse(
            "Too many attempts.", 429, headers={"Retry-After": retry_after_header(result.retry_after)}
        )
    if not result.ok or result.sid is None:
        return PlainTextResponse("Invalid username or password.", 401)
    start_session(request.session, result.sid)
    return PlainTextResponse("welcome")


def _t_me(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return JSONResponse({"user": None}, 401)
    return JSONResponse({"user": user.username, "sid_hash": user.sid_hash})


async def _t_logout(request: Request) -> Response:
    sid = session_sid_of(request)
    if sid:
        services(request).auth.sessions.revoke(sid)
    end_session(request.session)
    return PlainTextResponse("bye")


TEST_ROUTES = [
    Route("/t/login", _t_login, methods=["POST"]),
    Route("/t/me", _t_me, methods=["GET"]),
    Route("/t/logout", _t_logout, methods=["POST"]),
]


@pytest.fixture
def app_client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    app = create_app(make_settings(), clock=FakeClock())
    app.router.routes[0:0] = TEST_ROUTES
    with TestClient(app) as client:
        svc: Services = client.app_state["services"]
        svc.repo.create_user("alice", role="admin", pw_hash=svc.auth.passwords.hash(PASSWORD))
        yield client


def test_login_sets_a_session_cookie_holding_only_the_sid(app_client: TestClient) -> None:
    response = app_client.post(
        "/t/login", data={"username": "alice", "password": PASSWORD}, headers=SAME_ORIGIN
    )
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert (
        cookie.startswith("as_session=") and "httponly" in cookie.lower() and "samesite=lax" in cookie.lower()
    )
    assert "Max-Age=43200" in cookie  # = the 12 h absolute timeout, not FastHTML's 365 days
    me = app_client.get("/t/me").json()
    assert me["user"] == "alice"


def test_end_to_end_throttle_401_then_429(app_client: TestClient) -> None:
    form = {"username": "alice", "password": "definitely not it, sorry"}
    codes = [app_client.post("/t/login", data=form, headers=SAME_ORIGIN).status_code for _ in range(5)]
    assert codes == [401] * 5
    refused = app_client.post(
        "/t/login", data={"username": "alice", "password": PASSWORD}, headers=SAME_ORIGIN
    )
    assert refused.status_code == 429 and refused.headers["retry-after"] == "1"


def test_end_to_end_rotation_and_logout(app_client: TestClient) -> None:
    login = {"username": "alice", "password": PASSWORD}
    assert app_client.post("/t/login", data=login, headers=SAME_ORIGIN).status_code == 200
    first = app_client.get("/t/me").json()["sid_hash"]
    old_cookie = app_client.cookies.get("as_session")
    assert app_client.post("/t/login", data=login, headers=SAME_ORIGIN).status_code == 200
    second = app_client.get("/t/me").json()["sid_hash"]
    assert first != second
    svc: Services = app_client.app_state["services"]
    assert svc.repo.get_session(first) is None  # the pre-login session row is gone
    # Replaying the old cookie no longer authenticates.
    current_cookie = app_client.cookies.get("as_session")
    app_client.cookies.clear()
    app_client.cookies.set("as_session", old_cookie or "")
    assert app_client.get("/t/me").status_code == 401
    app_client.cookies.clear()
    app_client.cookies.set("as_session", current_cookie or "")
    # Logout (a cookie-authenticated POST: same-origin Origin required) revokes server-side.
    assert app_client.post("/t/logout").status_code == 403  # no Origin, no HX-Request → CSRF refusal
    assert app_client.post("/t/logout", headers={"hx-request": "true"}).status_code == 200
    assert app_client.get("/t/me").status_code == 401
    assert svc.repo.get_session(second) is None


def test_end_to_end_admin_kill_and_disable(app_client: TestClient) -> None:
    svc: Services = app_client.app_state["services"]
    app_client.post("/t/login", data={"username": "alice", "password": PASSWORD}, headers=SAME_ORIGIN)
    sid_hash = app_client.get("/t/me").json()["sid_hash"]
    assert svc.auth.sessions.revoke_hash(sid_hash)
    assert app_client.get("/t/me").status_code == 401
    app_client.post("/t/login", data={"username": "alice", "password": PASSWORD}, headers=SAME_ORIGIN)
    user = svc.repo.get_user_by_username("alice")
    assert user is not None
    svc.repo.update_user(user.id, active=False)
    assert app_client.get("/t/me").status_code == 401
