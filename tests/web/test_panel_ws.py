"""``WS /ws/panel/{slug}`` (architecture §4.2 rules 7-8, §7.5-7.6, §9.5-9.6): accept-then-authorize,
hello/snapshot, commands with optimistic fan-out, per-browser elevation on every command, rate limit,
invalid frames, revocation, elevation expiry and the per-address socket cap."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest
from starlette.websockets import WebSocketDisconnect
from tests.web.test_kiosk_support import (
    add_panel,
    as_browser,
    elevate,
    hello,
    kiosk_client,
    new_jar,
    pair,
    recv,
    recv_until,
    set_panel_auth,
    set_site_mode,
    sign_in,
    svc_of,
)

from automation_server.auth.permissions import Permission
from automation_server.auth.sessions import hash_sid
from automation_server.clock import FakeClock
from automation_server.core.controls import Actor, ActorKind
from automation_server.core.model import CommandOp, PanelAuthMode
from automation_server.live.panel_ws import (
    CLOSE_TRY_AGAIN,
    CREDENTIAL_RECHECK_S,
    RATE_BURST,
    STALE_COMMAND_S,
    TokenBucket,
)
from automation_server.live.protocol import CLOSE_FORBIDDEN, CLOSE_POLICY, CLOSE_UNAUTHORIZED
from automation_server.settings import Settings

_OPERATE = frozenset({Permission.CONTROLS_OPERATE.value})


def _closed_with(ws: Any) -> int:
    with pytest.raises(WebSocketDisconnect) as info:
        for _ in range(10):
            recv(ws)
    return info.value.code


# --------------------------------------------------------------------------- authorization
def test_unpaired_socket_gets_an_error_then_4401(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client, client.websocket_connect("/ws/panel/main") as ws:
        frame = recv(ws)  # accepted first, so the browser sees a real close code (not 1006)
        assert frame["type"] == "error" and frame["code"] == "unpaired"
        assert _closed_with(ws) == CLOSE_UNAUTHORIZED


def test_wrong_slug_gets_4403(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        add_panel(client, "lobby", "Lobby")
        pair(client, "lobby")
        with client.websocket_connect("/ws/panel/main") as ws:
            frame = recv(ws)
            assert frame["type"] == "error" and frame["code"] == "forbidden"
            assert _closed_with(ws) == CLOSE_FORBIDDEN


def test_unknown_panel_gets_4403(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        with client.websocket_connect("/ws/panel/nope") as ws:
            assert recv(ws)["code"] == "forbidden"
            assert _closed_with(ws) == CLOSE_FORBIDDEN


def test_user_session_socket(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        sid = sign_in(client, "operator")
        with client.websocket_connect("/ws/panel/main") as ws:
            snapshot = hello(ws, "advanced")
            assert snapshot["elevation"]["active"] is True  # operators hold panel.advanced
            assert "room.mics" in snapshot["state"]
            assert client.portal.call(svc_of(client).hub.close_session, hash_sid(sid)) == 1  # type: ignore[union-attr]
            assert recv_until(ws, lambda m: m["type"] == "error")[-1]["code"] == "unauthorized"
            assert _closed_with(ws) == CLOSE_UNAUTHORIZED


def test_user_socket_closes_when_the_session_expires(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        sign_in(client, "operator")
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            # 30 min idle timeout. The watchdog re-checks in a worker thread that reads the clock, so
            # wait for each hop: otherwise it may see an earlier minute and re-arm after the advance.
            client.portal.call(partial(clock.advance, 31 * 60, wait_threads=True))  # type: ignore[union-attr]
            assert recv_until(ws, lambda m: m["type"] == "error")[-1]["code"] == "unauthorized"
            assert _closed_with(ws) == CLOSE_UNAUTHORIZED


# --------------------------------------------------------------------------- protocol
def test_hello_gets_a_snapshot_and_ping_a_pong(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            snapshot = hello(ws)
            assert snapshot["build"] == svc_of(client).build and isinstance(snapshot["now"], int)
            assert set(snapshot["state"]) == {"room.lights", "room.volume", "room.mute"}  # main only
            assert set(snapshot["health"]) == {"lights", "audio"}
            assert all(h["detail"] == "" for h in snapshot["health"].values())  # no technical detail
            assert snapshot["elevation"] == {"active": False, "expires_in": None}
            hint = hello(ws, "advanced")  # the section is a hint, never a grant
            assert set(hint["state"]) == set(snapshot["state"]) and hint["elevation"]["active"] is False
            ws.send_json({"type": "ping"})
            assert recv_until(ws, lambda m: m["type"] == "pong")[-1] == {"type": "pong"}


def test_cmd_fans_out_optimistically_then_confirms(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        a, b = new_jar(client), new_jar(client)
        with as_browser(client, b):
            pair(client)
        with as_browser(client, a):
            pair(client)
        with (
            as_browser(client, a),
            client.websocket_connect("/ws/panel/main") as wa,
            as_browser(client, b),
            client.websocket_connect("/ws/panel/main") as wb,
        ):
            hello(wa)
            hello(wb)
            # state publishes are throttled to 20 Hz per control: let the startup read-back's slot pass,
            # so the optimistic PENDING state goes out at once instead of being folded into the next one
            time.sleep(0.15)
            wa.send_json({"type": "cmd", "id": 7, "control": "room.volume", "op": "set", "value": 0.5})
            seen_a: list[dict[str, Any]] = []
            while not (
                any(m["type"] == "ack" for m in seen_a)
                and any(m["type"] == "state" and m["control"] == "room.volume" for m in seen_a)
            ):
                seen_a.append(recv(wa))  # the ack and the optimistic state may come in either order
            ack = next(m for m in seen_a if m["type"] == "ack")
            assert ack == {
                "type": "ack",
                "id": 7,
                "ok": True,
                "applied": 0.5,
                "noop": False,
                "error": None,
                "code": None,
            }
            optimistic = next(m for m in seen_a if m["type"] == "state" and m["control"] == "room.volume")
            assert optimistic["status"] == "pending" and optimistic["value"] == 0.5
            # the other kiosk sees it at once, then the device's confirmation
            seen_b = recv_until(
                wb,
                lambda m: (
                    m["type"] == "state" and m["status"] == "confirmed" and m["control"] == "room.volume"
                ),
            )
            pending_b = next(m for m in seen_b if m["type"] == "state" and m["status"] == "pending")
            assert pending_b["origin"] == optimistic["origin"] and pending_b["origin"].startswith("c")
            assert seen_b[-1]["value"] == pytest.approx(0.5, abs=1 / 1023)
            assert seen_b[-1]["seq"] > pending_b["seq"]


def test_public_cap_is_clamped_and_select_repeats_are_noops(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            ws.send_json({"type": "cmd", "id": 1, "control": "room.volume", "op": "set", "value": 1.0})
            ack = recv_until(ws, lambda m: m["type"] == "ack")[-1]
            assert ack["ok"] and ack["applied"] == pytest.approx(0.75)  # clamped to the main placement cap
            ws.send_json({"type": "cmd", "id": 2, "control": "room.lights", "op": "select", "value": "full"})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["ok"] is True
            # the demo's simulated lighting re-applies a look harmlessly: a repeat is sent again ...
            ws.send_json({"type": "cmd", "id": 3, "control": "room.lights", "op": "select", "value": "full"})
            again = recv_until(ws, lambda m: m["type"] == "ack")[-1]
            assert again["ok"] is True and again["noop"] is False
            # ... while a toggle path (QLC+ OSC) never sends a repeat
            svc_of(client).devices.get("lights").idempotent_recall = False  # type: ignore[union-attr]
            ws.send_json({"type": "cmd", "id": 5, "control": "room.lights", "op": "select", "value": "full"})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["noop"] is True
            ws.send_json({"type": "cmd", "id": 4, "control": "room.mute", "op": "toggle"})
            refused = recv_until(ws, lambda m: m["type"] == "ack")[-1]
            assert refused["ok"] is False and refused["code"] == "invalid"  # panels send absolute values


def test_advanced_cmd_needs_this_browsers_elevation(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        wall, other = new_jar(client), new_jar(client)
        with as_browser(client, other):
            pair(client)
        with as_browser(client, wall):
            pair(client)
            with client.websocket_connect("/ws/panel/main") as ws:  # opened before the PIN
                hello(ws)
                ws.send_json({"type": "cmd", "id": 1, "control": "room.mics", "op": "set", "value": 0.3})
                ack = recv_until(ws, lambda m: m["type"] == "ack")[-1]
                assert ack["ok"] is False and ack["code"] == "forbidden"
            elevate(client)
            with client.websocket_connect("/ws/panel/main") as ws:
                snapshot = hello(ws, "advanced")
                assert (
                    snapshot["elevation"]["active"] is True and 0 < snapshot["elevation"]["expires_in"] <= 120
                )
                assert "room.mics" in snapshot["state"]
                ws.send_json({"type": "cmd", "id": 2, "control": "room.mics", "op": "set", "value": 0.3})
                assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["ok"] is True
                ws.send_json({"type": "cmd", "id": 3, "control": "room.volume", "op": "set", "value": 0.85})
                ack = recv_until(ws, lambda m: m["type"] == "ack")[-1]
                assert ack["ok"] and ack["applied"] == pytest.approx(0.85)  # the advanced cap (0.875) wins
                ws.send_json(
                    {"type": "cmd", "id": 4, "control": "room.lights", "op": "force_select", "value": "half"}
                )
                assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["ok"] is True
                # elevation is re-checked on every command: ending it refuses the very next one
                svc_of(client).auth.elevations.end(client.cookies.get("as_elev"))
                ws.send_json({"type": "cmd", "id": 5, "control": "room.mics", "op": "set", "value": 0.2})
                assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["code"] == "forbidden"
        with as_browser(client, other), client.websocket_connect("/ws/panel/main") as ws:
            hello(ws, "advanced")
            ws.send_json({"type": "cmd", "id": 1, "control": "room.mics", "op": "set", "value": 0.3})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["code"] == "forbidden"  # per browser


def test_activity_touches_the_elevation(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        elevate(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws, "advanced")
            client.portal.call(clock.advance, 100)  # type: ignore[union-attr]
            ws.send_json({"type": "activity"})
            frame = recv_until(ws, lambda m: m["type"] == "elevation")[-1]
            assert frame["active"] is True and frame["expires_in"] >= 119  # the idle timer restarted
            client.portal.call(clock.advance, 100)  # type: ignore[union-attr]
            ws.send_json({"type": "ping"})
            recv_until(ws, lambda m: m["type"] == "pong")  # still elevated after 200 s in total


def test_elevation_expiry_is_pushed(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        elevate(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            assert hello(ws, "advanced")["elevation"]["active"] is True
            client.portal.call(clock.advance, 121)  # type: ignore[union-attr]  # 2 min idle; the sweeper runs
            frame = recv_until(ws, lambda m: m["type"] == "elevation")[-1]
            assert frame == {"type": "elevation", "active": False, "expires_in": None}


def test_revoked_token_closes_the_socket(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        value = pair(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            assert svc_of(client).auth.panels.revoke_token(value.split(".")[0])
            frame = recv_until(ws, lambda m: m["type"] == "error")[-1]
            assert frame["code"] == "revoked"
            assert _closed_with(ws) == CLOSE_UNAUTHORIZED


# --------------------------------------------------------------------------- limits
def test_invalid_frame_closes_with_1008(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        for bad in (
            '{"type":"cmd","id":1,"control":"room.volume","op":"set"}',
            "not json",
            '{"type":"nope"}',
        ):
            with client.websocket_connect("/ws/panel/main") as ws:
                hello(ws)
                ws.send_text(bad)
                assert recv_until(ws, lambda m: m["type"] == "error")[-1]["code"] == "invalid"
                assert _closed_with(ws) == CLOSE_POLICY


def test_oversize_frame_closes_with_1008(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            ws.send_text('{"type":"ping","x":"' + "a" * 5000 + '"}')
            assert recv_until(ws, lambda m: m["type"] == "error")[-1]["code"] == "invalid"
            assert _closed_with(ws) == CLOSE_POLICY


def test_rate_limit_acks_rate(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()  # frozen time: the bucket does not refill during the burst
    with kiosk_client(make_settings, clock=clock) as client:
        set_site_mode(client, PanelAuthMode.OPEN)
        with client.websocket_connect("/ws/panel/main") as ws:
            total = int(RATE_BURST) + 20
            for n in range(total):  # unknown controls: cheap, never reach a device
                ws.send_json({"type": "cmd", "id": n, "control": "nope.control", "op": "set", "value": 0.1})
            acks = [recv_until(ws, lambda m: m["type"] == "ack")[-1] for _ in range(total)]
            codes = [a["code"] for a in sorted(acks, key=lambda a: a["id"])]  # the worker acks in its time
            assert codes[: int(RATE_BURST)] == ["unknown_control"] * int(RATE_BURST)
            assert codes[int(RATE_BURST) :] == ["rate"] * 20
            assert all(a["ok"] is False for a in acks)
            client.portal.call(clock.advance, 1)  # type: ignore[union-attr]  # 40 tokens back
            ws.send_json({"type": "cmd", "id": 999, "control": "nope.control", "op": "set", "value": 0.1})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["code"] == "unknown_control"


def test_ninth_socket_from_one_address_is_refused(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        set_site_mode(client, PanelAuthMode.OPEN)
        with contextlib.ExitStack() as stack:
            sockets = [stack.enter_context(client.websocket_connect("/ws/panel/main")) for _ in range(8)]
            for ws in sockets:
                hello(ws)
            with client.websocket_connect("/ws/panel/main") as ninth:
                frame = recv(ninth)
                assert frame["type"] == "error" and frame["code"] == "overload"
                assert _closed_with(ninth) == CLOSE_TRY_AGAIN  # not terminal: the client retries later
            assert hello(sockets[0])["type"] == "snapshot"  # the others keep working


def test_token_bucket_refills() -> None:
    clock = FakeClock()
    bucket = TokenBucket(clock, rate=2, burst=3)
    assert [bucket.take() for _ in range(4)] == [True, True, True, False]
    asyncio.run(clock.advance(1.0))
    assert [bucket.take() for _ in range(3)] == [True, True, False]


def test_a_burst_gets_rate_acks_not_a_policy_close(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        set_site_mode(client, PanelAuthMode.OPEN)
        with client.websocket_connect("/ws/panel/main") as ws:
            total = 200
            for n in range(total):
                ws.send_json({"type": "cmd", "id": n, "control": "nope.control", "op": "set", "value": 0.1})
            acks = {}
            while len(acks) < total:  # every command is answered; the socket stays open
                frame = recv(ws)
                if frame["type"] == "ack":
                    acks[frame["id"]] = frame["code"]
            assert sorted(acks.values()).count("rate") == total - int(RATE_BURST)
            client.portal.call(clock.advance, 1)  # type: ignore[union-attr]  # the bucket refills
            ws.send_json({"type": "ping"})
            assert recv_until(ws, lambda m: m["type"] == "pong")[-1] == {"type": "pong"}


# --------------------------------------------------------------------------- elevation and sections
def test_main_page_socket_neither_uses_nor_extends_the_elevation(
    make_settings: Callable[..., Settings],
) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        elevate(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws, "main")
            ws.send_json({"type": "cmd", "id": 1, "control": "room.volume", "op": "set", "value": 1.0})
            ack = recv_until(ws, lambda m: m["type"] == "ack")[-1]
            assert ack["ok"] and ack["applied"] == pytest.approx(0.75)  # the main cap, not the advanced one
            ws.send_json({"type": "cmd", "id": 2, "control": "room.mics", "op": "set", "value": 0.3})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["code"] == "forbidden"
            for n in range(3, 7):  # public use of the main page every 50 s for 200 s
                client.portal.call(clock.advance, 50)  # type: ignore[union-attr]
                ws.send_json(
                    {"type": "cmd", "id": n, "control": "room.mute", "op": "set", "value": n % 2 == 0}
                )
                recv_until(ws, lambda m: m["type"] == "ack")
            ws.send_json({"type": "activity"})  # only the advanced page's activity counts
            assert recv_until(ws, lambda m: m["type"] == "elevation")[-1]["active"] is False
        assert client.get("/panel/main/advanced", follow_redirects=False).status_code == 303


def test_advanced_commands_keep_the_elevation_alive(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        elevate(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws, "advanced")
            for n in range(1, 4):
                client.portal.call(clock.advance, 100)  # type: ignore[union-attr]
                ws.send_json({"type": "cmd", "id": n, "control": "room.mics", "op": "set", "value": n / 10})
                assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["ok"] is True
        assert client.get("/panel/main/advanced", follow_redirects=False).status_code == 200


# --------------------------------------------------------------------------- credential re-checks
def test_open_socket_is_refused_after_a_switch_to_pairing(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        set_site_mode(client, PanelAuthMode.OPEN)
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            set_site_mode(client, PanelAuthMode.PAIRING)
            client.portal.call(clock.advance, CREDENTIAL_RECHECK_S + 0.5)  # type: ignore[union-attr]
            ws.send_json({"type": "cmd", "id": 1, "control": "room.volume", "op": "set", "value": 0.4})
            frame = recv_until(ws, lambda m: m["type"] in ("error", "ack"))[-1]
            assert frame["type"] == "error" and frame["code"] == "revoked"  # never executed
            assert _closed_with(ws) == CLOSE_UNAUTHORIZED


def test_allowlisted_socket_is_refused_after_its_cidr_is_removed(
    make_settings: Callable[..., Settings],
) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock, client_addr=("192.0.2.31", 40000)) as client:
        set_panel_auth(client, "main", PanelAuthMode.ALLOWLIST, ("192.0.2.0/24",))
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            set_panel_auth(client, "main", PanelAuthMode.ALLOWLIST, ("198.51.100.0/24",))
            client.portal.call(clock.advance, CREDENTIAL_RECHECK_S + 0.5)  # type: ignore[union-attr]
            ws.send_json({"type": "ping"})
            assert recv_until(ws, lambda m: m["type"] == "error")[-1]["code"] == "revoked"
            assert _closed_with(ws) == CLOSE_UNAUTHORIZED


def test_signed_in_grant_on_a_device_ends_with_the_session(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        sid = sign_in(client, "operator")
        with client.websocket_connect("/ws/panel/main") as ws:
            assert hello(ws, "advanced")["elevation"]["active"] is True
            svc_of(client).auth.sessions.revoke(sid)
            client.portal.call(clock.advance, CREDENTIAL_RECHECK_S + 0.5)  # type: ignore[union-attr]
            ws.send_json({"type": "ping"})
            frame = recv_until(ws, lambda m: m["type"] == "elevation")[-1]  # the device itself stays
            assert frame["active"] is False
            ws.send_json({"type": "cmd", "id": 1, "control": "room.mics", "op": "set", "value": 0.3})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["code"] == "forbidden"


def test_malformed_slug_is_refused_after_the_accept(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        for slug in ("Main", "x" * 80):
            with client.websocket_connect(f"/ws/panel/{slug}") as ws:  # a real close code, not 1006
                assert recv(ws)["code"] == "forbidden"
                assert _closed_with(ws) == CLOSE_FORBIDDEN


def test_presence_build_text_is_sanitized(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            ws.send_json({"type": "hello", "build": '1.0<img src=x onerror="a()">', "section": "main"})
            recv_until(ws, lambda m: m["type"] == "snapshot")
            (conn,) = svc_of(client).hub.connections(kind="panel")
            assert conn.build == "1.0imgsrcxonerrora"


# --------------------------------------------------------------------------- the command worker
def test_slow_commands_skip_superseded_levels_and_refuse_stale_ones(
    make_settings: Callable[..., Settings],
) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        svc = svc_of(client)
        calls: list[tuple[str, Any]] = []
        real = svc.controls.command

        async def slow(actor: Any, control: str, op: str, value: Any = None) -> Any:
            calls.append((control, value))
            if len(calls) == 1:  # the first command hangs on a slow device for 2 s (fake time)
                await asyncio.sleep(0.3)  # (real time, so the following frames queue up meanwhile)
                await clock.advance(STALE_COMMAND_S + 1)
            return await real(actor, control, op, value)

        svc.controls.command = slow  # type: ignore[method-assign]
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            ws.send_json({"type": "cmd", "id": 1, "control": "room.mute", "op": "set", "value": True})
            for n, value in ((2, 0.1), (3, 0.2), (4, 0.3)):
                ws.send_json({"type": "cmd", "id": n, "control": "room.volume", "op": "set", "value": value})
            ws.send_json({"type": "cmd", "id": 5, "control": "room.lights", "op": "select", "value": "half"})
            acks: dict[int, dict[str, Any]] = {}
            while len(acks) < 5:
                frame = recv(ws)
                if frame["type"] == "ack":
                    acks[frame["id"]] = frame
            assert acks[1]["ok"] is True
            assert acks[2]["noop"] and acks[3]["noop"] and acks[2]["ok"]  # superseded by id 4
            assert acks[4]["code"] == "unavailable" and acks[5]["code"] == "unavailable"  # waited too long
            assert calls == [("room.mute", True)]  # nothing ran late
            ws.send_json({"type": "ping"})
            assert recv_until(ws, lambda m: m["type"] == "pong")[-1] == {"type": "pong"}


def test_an_unelevated_main_socket_gets_no_advanced_only_frames(
    make_settings: Callable[..., Settings],
) -> None:
    """Wave 4 F24: pushes skipped the snapshot's filtering, so a kiosk's main page received the
    advanced-only mic and music levels whenever an admin changed them."""
    with kiosk_client(make_settings) as client:
        pair(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            snapshot = hello(ws)
            assert "room.mics" not in snapshot["state"] and "room.volume" in snapshot["state"]
            svc = svc_of(client)
            admin = Actor(ActorKind.USER, conn_id="t", user_id=1, username="t", permissions=_OPERATE)
            for control, value in (("room.mics", 0.42), ("room.volume", 0.3)):
                assert client.portal.call(svc.controls.command, admin, control, CommandOp.SET, value).ok
            frames = recv_until(ws, lambda f: f.get("type") == "state" and f.get("control") == "room.volume")
            assert not [f for f in frames if f.get("control") == "room.mics"]


# --------------------------------------------------------------------------- look filter (issue #13)
def _hide_from_main(client: Any, *shown: str) -> None:
    """The main placement of the demo lights shows only ``shown`` (the advanced one keeps every look)."""
    from tests.web.test_panel_page import _filter_main_lights

    _filter_main_lights(client, *shown)


def _sim_lights(client: Any) -> Any:
    return svc_of(client).devices.get("lights")


def test_a_main_socket_cannot_select_a_hidden_look(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        _hide_from_main(client, "full", "off")
        pair(client)
        sent_before = len(_sim_lights(client).history)
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            for op in ("select", "force_select"):
                ws.send_json({"type": "cmd", "id": 7, "control": "room.lights", "op": op, "value": "half"})
                ack = recv_until(ws, lambda m: m["type"] == "ack")[-1]
                assert ack["ok"] is False and ack["code"] == "forbidden"
                assert ack["error"] in ("Not available here", "Re-send needs the advanced page")
            ws.send_json({"type": "cmd", "id": 8, "control": "room.lights", "op": "select", "value": "half"})
            ack = recv_until(ws, lambda m: m["type"] == "ack")[-1]
            assert (ack["ok"], ack["code"], ack["error"]) == (False, "forbidden", "Not available here")
        assert len(_sim_lights(client).history) == sent_before  # nothing reached the device


def test_a_hidden_look_never_reaches_a_main_socket(make_settings: Callable[..., Settings]) -> None:
    """Neither the key nor the label of a look the main placement hides reaches a main socket: not in
    the snapshot, not in a ``state`` push while it is active, not in an ack warning about it. The
    admin socket (and the audit row) keep the full text."""
    from automation_server.drivers.base import RecallIncomplete

    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        control = svc.repo.get_control("room.lights")
        assert control is not None
        params = control.params.model_copy(update={"settle_s": 0.0})
        svc.repo.upsert_control(control.model_copy(update={"params": params}))
        _hide_from_main(client, "full", "off")
        assert svc.controls.viewer_options("main", "room.lights", advanced=False).keys == {"full", "off"}
        pair(client)
        frames: list[dict[str, Any]] = []
        with client.websocket_connect("/ws/panel/main") as ws:
            frames.append(hello(ws))
            # the advanced placement (or the desk) brings up Presentation: hidden on main
            result = client.portal.call(
                svc.controls.command, Actor.system(), "room.lights", "select", "presentation"
            )
            assert result.ok
            pushes = recv_until(ws, lambda m: m["type"] == "state" and m["status"] == "confirmed")
            frames += pushes
            push = pushes[-1]
            assert push["control"] == "room.lights" and push["value"] is None and push["other"] is True
            # a second look comes on next to it: the mixed message names only what main shows
            _sim_lights(client).inject_external("/look/full", True)
            frames += recv_until(ws, lambda m: m["type"] == "state" and m.get("mixed") is True)
            assert frames[-1]["error"] == "Several looks running: Full, another look"
            ws.send_json({"type": "hello", "build": "test", "section": "main"})
            frames.append(recv_until(ws, lambda m: m["type"] == "snapshot")[-1])
            assert frames[-1]["state"]["room.lights"]["other"] is False  # Full (shown) is the newest
            # a recall that cannot stop the hidden look: the ack warning does not name it
            lights = _sim_lights(client)
            original = lights.recall

            async def recall(address: str, *, group: Any = ()) -> None:
                await original(address, group=[g for g in group if g != "/look/presentation"])
                raise RecallIncomplete("could not stop it", started=True, unstopped=["/look/presentation"])

            lights.recall = recall
            ws.send_json({"type": "cmd", "id": 9, "control": "room.lights", "op": "select", "value": "off"})
            frames += recv_until(ws, lambda m: m["type"] == "ack")
            ack = frames[-1]
            assert ack["ok"] is True and ack["error"] == "Look applied, but another look could not be stopped"
            frames += recv_until(ws, lambda m: m["type"] == "state" and m["control"] == "room.lights")
        for frame in frames:
            text = json.dumps(frame)
            assert "presentation" not in text.lower(), frame
        full = svc.controls.snapshot(["room.lights"])["room.lights"]
        assert full.error is not None and "Presentation" in full.error  # admin surfaces: the full text
        # an elevated advanced-page viewer's placement shows every look: it gets the full text
        assert svc.controls.panel_state("main", "room.lights", full, advanced=True).error == full.error
