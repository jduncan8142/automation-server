"""``WS /ws/admin`` (architecture §4.2 rules 7-8, §7.5-7.6): accept-then-authorize, snapshot with health
detail and presence, commands as a user actor with ``controls.operate``, the frame and rate limits,
and the 4401 close after logout or when the session dies (watchdog)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse, WebSocketTestSession
from starlette.websockets import WebSocketDisconnect
from tests.api.support import SAME_ORIGIN, app_settings, running, signed_in, svc_of
from tests.web.test_kiosk_support import recv

from automation_server.auth.permissions import Permission
from automation_server.clock import FakeClock
from automation_server.drivers.base import DeviceHealth, Health
from automation_server.live import admin_ws
from automation_server.live.admin_ws import HealthHistory
from automation_server.live.common import RATE_BURST
from automation_server.live.protocol import CLOSE_POLICY, CLOSE_UNAUTHORIZED
from automation_server.settings import Settings


@pytest.fixture
def client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    with running(app_settings(make_settings)) as test_client:
        yield test_client


def _until(ws: WebSocketTestSession, kind: str, limit: int = 50) -> dict[str, Any]:
    """Read frames until one of ``kind`` (frames the server is certain to send)."""
    for _ in range(limit):
        message = recv(ws)  # fails after a few seconds instead of hanging the suite
        if message["type"] == kind:
            return message
    raise AssertionError(f"no {kind!r} frame")


def _hello(ws: WebSocketTestSession) -> dict[str, Any]:
    ws.send_json({"type": "hello", "build": "test"})
    return _until(ws, "snapshot")


def _closed(ws: WebSocketTestSession) -> tuple[int, list[dict[str, Any]]]:
    frames: list[dict[str, Any]] = []
    with pytest.raises(WebSocketDisconnect) as info:
        for _ in range(200):
            frames.append(recv(ws))
    return info.value.code, frames


def test_anonymous_sockets_are_refused_after_accept(client: TestClient) -> None:
    with client.websocket_connect("/ws/admin") as ws:
        code, frames = _closed(ws)
    assert code == CLOSE_UNAUTHORIZED
    assert frames == [{"type": "error", "code": "unauthorized", "message": "Sign in required"}]


def test_snapshot_has_every_control_health_detail_and_presence(client: TestClient) -> None:
    signed_in(client, "alice")
    svc = svc_of(client)
    with client.websocket_connect("/ws/admin") as ws:
        snapshot = _hello(ws)
        assert snapshot["build"] == svc.build and isinstance(snapshot["now"], int)
        assert set(snapshot["state"]) == {c.id for c in svc.controls.site.controls}
        assert set(snapshot["health"]) == {"lights", "audio"}
        presence = _until(ws, "presence")
        mine = [c for c in presence["connections"] if c["kind"] == "admin"]
        assert len(mine) == 1 and mine[0]["user"] == "alice"


def test_health_detail_reaches_admin_sockets(client: TestClient) -> None:
    signed_in(client, "alice")
    svc = svc_of(client)
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        driver = svc.devices.get("audio")
        client.portal.call(lambda: _offline(driver))
        health = _until(ws, "health")
        assert health == {
            "type": "health",
            "device": "audio",
            "status": "offline",
            "detail": "simulated offline",
        }


async def _offline(driver: Any) -> None:
    driver.set_online(False)


def test_commands_ack_and_broadcast(client: TestClient) -> None:
    signed_in(client, "olive", role="operator")
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        ws.send_json({"type": "cmd", "id": 7, "control": "room.volume", "op": "set", "value": 0.5})
        # read the two frames this command is certain to cause, in whichever order they come (never a
        # fixed frame count: unrelated audit pushes arrive on the audit writer's own timer)
        ack: dict[str, Any] | None = None
        state: dict[str, Any] | None = None
        for _ in range(50):
            message = ws.receive_json()
            if message["type"] == "ack" and message["id"] == 7:
                ack = message
            elif message["type"] == "state" and message["control"] == "room.volume":
                state = message if message["value"] == 0.5 else state
            if ack is not None and state is not None:
                break
        assert ack == {
            "type": "ack",
            "id": 7,
            "ok": True,
            "applied": 0.5,
            "noop": False,
            "error": None,
            "code": None,
        }
        assert state is not None, "no state broadcast for room.volume"
        ws.send_json({"type": "cmd", "id": 8, "control": "no.such.control", "op": "set", "value": 0.1})
        refused = _until(ws, "ack")
        assert refused["id"] == 8 and refused["ok"] is False and refused["code"] == "unknown_control"


def test_commands_need_controls_operate(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    signed_in(client, "olive", role="operator")
    real = admin_ws.has_permission

    def no_operate(role: Any, permission: Any) -> bool:
        return permission is not Permission.CONTROLS_OPERATE and real(role, permission)

    monkeypatch.setattr(admin_ws, "has_permission", no_operate)
    svc = svc_of(client)
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        ws.send_json({"type": "cmd", "id": 1, "control": "room.volume", "op": "set", "value": 0.9})
        ack = _until(ws, "ack")
        assert ack["ok"] is False and ack["code"] == "forbidden"
    assert svc.store.get("room.volume").value != 0.9  # type: ignore[union-attr]


def test_invalid_frames_close_with_1008(client: TestClient) -> None:
    signed_in(client, "alice")
    with client.websocket_connect("/ws/admin") as ws:
        ws.send_text('{"type": "cmd", "id": 1, "control": "room.volume", "op": "set"}')  # set needs a value
        code, _ = _closed(ws)
    assert code == CLOSE_POLICY
    with client.websocket_connect("/ws/admin") as ws:
        ws.send_text("x" * 5000)
        code, _ = _closed(ws)
    assert code == CLOSE_POLICY


def test_excess_commands_are_refused_with_rate(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()  # frozen time: the bucket does not refill during the burst
    with running(app_settings(make_settings), clock=clock) as client:
        signed_in(client, "alice")
        with client.websocket_connect("/ws/admin") as ws:
            _hello(ws)
            for i in range(120):
                ws.send_json({"type": "cmd", "id": i, "control": "room.mics", "op": "set", "value": 0.25})
            acks = [_until(ws, "ack") for _ in range(120)]
    accepted = int(RATE_BURST) - 1  # the hello spent one token
    by_id = sorted(acks, key=lambda a: a["id"])  # commands ack in their own time
    assert all(a["ok"] is True for a in by_id[:accepted])
    assert all(a["ok"] is False and a["code"] == "rate" for a in by_id[accepted:])


def test_ping_pong(client: TestClient) -> None:
    signed_in(client, "alice")
    with client.websocket_connect("/ws/admin") as ws:
        ws.send_json({"type": "ping"})
        assert _until(ws, "pong") == {"type": "pong"}


def test_logout_closes_the_socket_at_once(client: TestClient) -> None:
    signed_in(client, "alice")
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        client.post("/logout", headers=SAME_ORIGIN)
        code, frames = _closed(ws)
    assert code == CLOSE_UNAUTHORIZED and frames[-1]["code"] == "unauthorized"


def test_watchdog_closes_when_the_session_dies(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The backstop for revocations the hub did not see (a CLI ``user disable``, idle expiry)."""
    monkeypatch.setattr(admin_ws, "WATCHDOG_INTERVAL_S", 0.05)
    signed_in(client, "alice")
    svc = svc_of(client)
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        for session in svc.repo.list_sessions():
            svc.repo.delete_session(session.sid_hash)  # straight in the DB: no hub notification
        code, frames = _closed(ws)
    assert code == CLOSE_UNAUTHORIZED and frames[-1]["code"] == "unauthorized"


def test_watchdog_with_a_fake_clock(make_settings: Callable[..., Settings]) -> None:
    """Within the 60 s re-check interval of a session kill, on the app's own clock."""
    clock = FakeClock()
    with running(app_settings(make_settings), clock=clock) as client:
        signed_in(client, "alice")
        svc = svc_of(client)
        with client.websocket_connect("/ws/admin") as ws:
            _hello(ws)
            for session in svc.repo.list_sessions():
                svc.repo.delete_session(session.sid_hash)
            client.portal.call(clock.advance, 61.0)
            code, _ = _closed(ws)
        assert code == CLOSE_UNAUTHORIZED


def test_disabling_the_user_closes_its_sockets(client: TestClient) -> None:
    user = signed_in(client, "alice")
    svc = svc_of(client)
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        assert client.portal.call(svc.hub.close_user, user.id) == 1
        code, _ = _closed(ws)
    assert code == CLOSE_UNAUTHORIZED


def test_both_sockets_share_one_token_bucket() -> None:
    """Wave 4 F61: there were two TokenBucket classes with different APIs."""
    from automation_server.live import common, panel_ws

    assert admin_ws.TokenBucket is panel_ws.TokenBucket is common.TokenBucket
    clock = FakeClock()
    bucket = common.TokenBucket(clock, rate=40.0, burst=80.0)
    assert all(bucket.take() for _ in range(80))
    assert not bucket.take()
    asyncio.run(clock.advance(0.05))
    assert bucket.take()  # 2 tokens refilled after 50 ms


def test_health_history_keeps_the_worst_status_per_slot() -> None:
    history = HealthHistory(slot_s=30.0, slots=4)
    history.observe({"a": DeviceHealth(Health.ONLINE)}, 0.0)
    history.observe({"a": DeviceHealth(Health.DEGRADED)}, 10.0)
    history.observe({"a": DeviceHealth(Health.ONLINE)}, 20.0)
    history.observe({"a": DeviceHealth(Health.OFFLINE)}, 95.0)
    assert history.bars("a", 95.0) == [Health.DEGRADED, None, None, Health.OFFLINE]
    assert history.bars("a", 300.0) == [None, None, None, None]  # slid out of the window
    history.observe({"b": DeviceHealth(Health.ONLINE)}, 96.0)
    assert history.bars("a", 96.0) == [None] * 4  # devices that left the site are forgotten


# --------------------------------------------------------------------------- gate follow-ups
def test_audit_rows_reach_admin_sockets(client: TestClient) -> None:
    signed_in(client, "alice")
    svc = svc_of(client)
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        ws.send_json({"type": "cmd", "id": 1, "control": "room.lights", "op": "select", "value": "half"})
        assert _until(ws, "ack")["ok"] is True
        entries: list[dict[str, Any]] = []
        for _ in range(5):  # the sign-in's rows may come first
            client.portal.call(svc.audit.flush)
            entries += _until(ws, "audit", limit=100)["entries"]
            if any(e["action"] == "control_command" for e in entries):
                break
    command = next(e for e in entries if e["action"] == "control_command")
    assert command["target"] == "room.lights" and command["actor_id"] == "alice"


def test_presence_is_pushed_when_another_socket_opens(client: TestClient) -> None:
    signed_in(client, "alice")
    with client.websocket_connect("/ws/admin") as first:
        _hello(first)
        _until(first, "presence")
        with client.websocket_connect("/ws/admin") as second:
            _hello(second)
            presence = _until(first, "presence")
            assert len([c for c in presence["connections"] if c["kind"] == "admin"]) == 2


def test_hard_disable_through_sign_in_closes_the_users_sockets(client: TestClient) -> None:
    user = signed_in(client, "alice")
    svc = svc_of(client)
    for _ in range(svc.settings.security.hard_disable_after - 1):
        svc.repo.record_login_failure(user.id)
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        response = client.post(
            "/login",
            data={"username": "alice", "password": "not the password at all"},
            headers=SAME_ORIGIN,
            follow_redirects=False,
        )
        assert response.status_code == 401
        code, _ = _closed(ws)
    assert code == CLOSE_UNAUTHORIZED
    assert svc.repo.get_user(user.id).active is False  # type: ignore[union-attr]


def test_the_ninth_socket_from_one_address_gets_overload_then_1013(client: TestClient) -> None:
    """Wave 4 F61: like the panel socket, an ``error overload`` frame then 1013. ``overload`` is not
    one of live.js's terminal errors, so the dashboard backs off and retries (no /login loop)."""
    import contextlib

    signed_in(client, "alice")
    with contextlib.ExitStack() as stack:
        for _ in range(8):
            ws = stack.enter_context(client.websocket_connect("/ws/admin"))
            ws.send_json({"type": "ping"})
            _until(ws, "pong")
        with client.websocket_connect("/ws/admin") as ninth:
            code, frames = _closed(ninth)
    assert code == 1013 and [(f["type"], f["code"]) for f in frames] == [("error", "overload")]


def test_cross_site_sockets_are_refused(client: TestClient) -> None:
    signed_in(client, "alice")
    with (
        pytest.raises((WebSocketDenialResponse, WebSocketDisconnect)) as info,
        client.websocket_connect("/ws/admin", headers={"origin": "http://evil.example"}) as ws,
    ):
        ws.receive_json()  # refused before the handshake completes: no snapshot, no presence
    if isinstance(info.value, WebSocketDenialResponse):
        assert info.value.status_code == 403


def test_opening_the_socket_is_not_activity(make_settings: Callable[..., Settings]) -> None:
    """Idle timeout (architecture §9.2): a dashboard that reconnects by itself must still sign out."""
    clock = FakeClock()
    with running(app_settings(make_settings), clock=clock) as client:
        signed_in(client, "alice")
        svc = svc_of(client)
        client.portal.call(clock.advance, 20 * 60.0)
        with client.websocket_connect("/ws/admin") as ws:  # a reconnect 20 minutes in
            _hello(ws)
            # 31 idle minutes: the watchdog notices. Its re-check runs in a worker thread that reads the
            # clock, so wait for each hop (or it may see minute 21 and re-arm after the advance ends).
            client.portal.call(partial(clock.advance, 11 * 60.0, wait_threads=True))
            code, _ = _closed(ws)
        assert code == CLOSE_UNAUTHORIZED
        assert svc.repo.list_sessions() == []


def test_operating_controls_is_activity(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with running(app_settings(make_settings), clock=clock) as client:
        signed_in(client, "alice")
        with client.websocket_connect("/ws/admin") as ws:
            _hello(ws)
            for step in range(4):  # 4 x 10 min of operating, no page loads
                client.portal.call(clock.advance, 10 * 60.0)
                ws.send_json({"type": "cmd", "id": step, "control": "room.mics", "op": "set", "value": 0.3})
                assert _until(ws, "ack")["ok"] is True
        assert client.get("/admin", follow_redirects=False).status_code == 200


def test_commands_keep_their_order_when_the_session_is_re_checked(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-check hops to a thread; two commands must not reach the service out of order."""
    import time

    signed_in(client, "alice")
    svc = svc_of(client)
    monkeypatch.setattr(admin_ws, "PERMISSION_TTL_S", 0.0)  # every command re-reads the session
    real = svc.auth.sessions.resolve_hash
    calls = {"armed": False, "n": 0}

    def slow_first(sid_hash: str, *, touch: bool = False) -> Any:
        if calls["armed"]:
            calls["n"] += 1
            if calls["n"] == 1:
                time.sleep(0.3)  # the first command's re-check is slow, the second's fast
        return real(sid_hash, touch=touch)

    monkeypatch.setattr(svc.auth.sessions, "resolve_hash", slow_first)
    with client.websocket_connect("/ws/admin") as ws:
        _hello(ws)
        calls["armed"] = True
        ws.send_json({"type": "cmd", "id": 1, "control": "room.mics", "op": "set", "value": 0.5})
        ws.send_json({"type": "cmd", "id": 2, "control": "room.mics", "op": "set", "value": 0.55})
        acks = [_until(ws, "ack"), _until(ws, "ack")]
    assert [a["id"] for a in acks] == [1, 2] and all(a["ok"] for a in acks)
    assert svc.store.get("room.mics").value == pytest.approx(0.55, abs=0.001)  # type: ignore[union-attr]
