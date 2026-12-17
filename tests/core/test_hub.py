"""``live.hub.Hub``: per-connection queues, fan-out and filtering, overflow → snapshot, closes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from automation_server.clock import FakeClock
from automation_server.core.model import ActorType, Section, Theme
from automation_server.core.state import ControlState, Status
from automation_server.db.repo import AuditRecord
from automation_server.drivers.base import DeviceHealth, Health
from automation_server.live.hub import Connection, Hub, TooManyConnections
from automation_server.live.protocol import AckMsg, SnapshotMsg


class FakeSocket:
    """Records frames; ``gate`` (when set) blocks every send until it is opened; ``hang_close`` makes
    ``close()`` never return (a client that stopped reading)."""

    def __init__(
        self, *, gate: asyncio.Event | None = None, fail: bool = False, hang_close: bool = False
    ) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed: int | None = None
        self.gate = gate
        self.fail = fail
        self.hang_close = hang_close

    async def send_text(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("the client went away")
        if self.gate is not None:
            await self.gate.wait()
        self.sent.append(json.loads(text))

    async def close(self, code: int = 1000) -> None:
        if self.hang_close:
            await asyncio.Event().wait()
        self.closed = code

    def types(self) -> list[str]:
        return [m["type"] for m in self.sent]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [m for m in self.sent if m["type"] == kind]


@pytest.fixture
async def hub(fake_clock: FakeClock) -> AsyncIterator[Hub]:
    the_hub = Hub(fake_clock, queue_size=4)
    yield the_hub
    await the_hub.close_all()


async def flush(rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


async def connect(hub: Hub, kind: str = "panel", **kwargs: Any) -> tuple[Connection, FakeSocket]:
    socket = kwargs.pop("socket", None) or FakeSocket()
    conn = await hub.register(socket, kind=kind, **kwargs)  # type: ignore[arg-type]
    return conn, socket


def state(value: object = 0.5, seq: int = 1) -> ControlState:
    return ControlState(value=value, status=Status.CONFIRMED, seq=seq)  # type: ignore[arg-type]


def snapshot() -> SnapshotMsg:
    return SnapshotMsg(build="b1", now=123)


async def test_state_goes_to_admins_and_panels_that_place_the_control(hub: Hub) -> None:
    hub.set_panel_controls({"main": frozenset({"vol", "mute"}), "lobby": frozenset({"stage"})})
    _, main = await connect(hub, panel_slug="main")
    _, lobby = await connect(hub, panel_slug="lobby")
    _, admin = await connect(hub, "admin")
    hub.publish_state("vol", state(0.4, seq=7))
    hub.publish_state("stage", state("warm"))
    await flush()
    assert main.of("state") == [
        {"type": "state", "control": "vol", "value": 0.4, "status": "confirmed", "available": True,
         "origin": None, "seq": 7, "error": None, "other": False, "mixed": False}
    ]  # fmt: skip
    assert [m["control"] for m in lobby.of("state")] == ["stage"]
    assert [m["control"] for m in admin.of("state")] == ["vol", "stage"]


async def test_scene_state_goes_to_each_panel_socket_as_its_placement_shows_it(hub: Hub) -> None:
    """``view(slug, advanced)`` words a scene group per viewer: admins get the real state, a panel
    socket its own view — the advanced one only while it is an elevated advanced-page socket."""
    hub.set_panel_controls({"main": frozenset({"looks"}), "lobby": frozenset({"looks"})})
    elevated = {"ok": True}
    _, main = await connect(hub, panel_slug="main")
    adv_conn, adv = await connect(hub, panel_slug="main", advanced_ok=lambda: elevated["ok"])
    adv_conn.section = Section.ADVANCED
    _, lobby = await connect(hub, panel_slug="lobby")
    _, admin = await connect(hub, "admin")
    calls: list[tuple[str, bool]] = []

    def view(slug: str, advanced: bool) -> ControlState:
        calls.append((slug, advanced))
        if advanced:
            return state("hidden")
        return replace(state("hidden"), value=None, other=True, error="Another look is still running")

    hub.publish_state(
        "looks", replace(state("hidden"), error="Several looks running: Hidden, Full"), view=view
    )
    elevated["ok"] = False
    hub.publish_state("looks", state("hidden", seq=2), view=view)
    await flush()
    assert admin.of("state")[0]["value"] == "hidden" and "Hidden" in admin.of("state")[0]["error"]
    for socket in (main, lobby):
        first = socket.of("state")[0]
        assert first["value"] is None and first["other"] is True and "Hidden" not in str(first)
    assert [m["value"] for m in adv.of("state")] == ["hidden", None]  # elevation checked on every push
    assert sorted(set(calls)) == [("lobby", False), ("main", False), ("main", True)]


async def test_health_detail_only_reaches_admins(hub: Hub) -> None:
    _, panel = await connect(hub, panel_slug="main")
    _, admin = await connect(hub, "admin")
    hub.publish_health("x32", DeviceHealth(Health.OFFLINE, "no reply from 192.0.2.10"))
    await flush()
    assert panel.of("health") == [{"type": "health", "device": "x32", "status": "offline", "detail": ""}]
    assert admin.of("health")[0]["detail"] == "no reply from 192.0.2.10"


async def test_reload_theme_elevation_and_audit_targets(hub: Hub) -> None:
    _, main = await connect(hub, panel_slug="main", elev_hash="e1")
    _, main2 = await connect(hub, panel_slug="main")
    _, lobby = await connect(hub, panel_slug="lobby", elev_hash="e2")
    _, admin = await connect(hub, "admin")
    hub.publish_reload("main")
    hub.publish_theme("lobby", Theme.LIGHT)
    hub.publish_elevation_end("e1")
    hub.publish_reload()
    record = AuditRecord(ts=datetime(2026, 10, 18, tzinfo=UTC), actor_type=ActorType.PANEL, action="pin_ok")
    hub.publish_audit([record])
    hub.publish_audit([])
    await flush()
    assert main.types() == ["reload", "elevation", "reload"]
    assert main2.types() == ["reload", "reload"]
    assert lobby.types() == ["theme", "reload"] and lobby.of("theme")[0]["mode"] == "light"
    audit = admin.of("audit")
    assert len(audit) == 1 and audit[0]["entries"][0]["action"] == "pin_ok"
    assert audit[0]["entries"][0]["ts"] == "2026-10-18T00:00:00.000000Z"
    assert "reload" not in admin.types()


async def test_presence_is_pushed_to_admins_on_change(hub: Hub, fake_clock: FakeClock) -> None:
    admin_conn, admin = await connect(hub, "admin", username="ann", ip="10.0.0.2")
    await flush()
    assert [len(p["connections"]) for p in admin.of("presence")] == [1]
    panel, _ = await connect(hub, panel_slug="main", ip="10.0.0.9", user_agent="kiosk/1.0")
    await flush()
    presence = admin.of("presence")
    assert [len(p["connections"]) for p in presence] == [1, 2]
    assert presence[-1]["connections"][1]["panel"] == "main"
    await hub.unregister(panel)
    await flush()
    assert len(admin.of("presence")[-1]["connections"]) == 1
    hub.touch(admin_conn)
    assert hub.presence()[0].user == "ann"
    assert hub.connection(admin_conn.id) is admin_conn
    assert hub.connections(kind="panel") == []


async def test_sockets_per_ip_are_limited(fake_clock: FakeClock) -> None:
    hub = Hub(fake_clock, max_per_ip=2)
    first, _ = await connect(hub, ip="10.0.0.5")
    await connect(hub, ip="10.0.0.5")
    with pytest.raises(TooManyConnections):
        await connect(hub, ip="10.0.0.5")
    await connect(hub, ip="10.0.0.6")
    await hub.unregister(first.id)
    await connect(hub, ip="10.0.0.5")
    await hub.close_all()


async def test_overflow_drops_state_and_sends_a_fresh_snapshot_first(hub: Hub) -> None:
    hub.set_panel_controls({"main": frozenset({"vol"})})
    gate = asyncio.Event()
    conn, slow = await connect(hub, panel_slug="main", snapshot=snapshot, socket=FakeSocket(gate=gate))
    for seq in range(1, 12):  # far more than the queue holds while the client is stuck
        hub.publish_state("vol", state(seq / 20, seq=seq))
        await flush(2)
    assert conn.stale
    assert hub.send(conn, AckMsg(id=5, ok=True))  # acks are never dropped
    gate.set()
    await flush()
    types = slow.types()
    assert types[0] == "state" and slow.sent[0]["seq"] == 1  # the frame that was already in flight
    assert types[1] == "snapshot" and slow.sent[1]["build"] == "b1"
    assert types[2:] == ["ack"]  # every queued state was replaced by the snapshot
    assert not conn.stale
    hub.publish_state("vol", state(0.9, seq=40))  # back to normal
    await flush()
    assert slow.types()[-1] == "state" and slow.sent[-1]["seq"] == 40


async def test_overflow_without_a_snapshot_closes_the_socket(hub: Hub) -> None:
    gate = asyncio.Event()
    conn, slow = await connect(hub, panel_slug="main", socket=FakeSocket(gate=gate))
    hub.set_panel_controls({"main": frozenset({"vol"})})
    for seq in range(10):
        hub.publish_state("vol", state(seq=seq))
        await flush(2)
    await flush()
    assert slow.closed == 1008 and conn.closed
    assert hub.connection(conn.id) is None
    assert not hub.send(conn, AckMsg(id=1, ok=True))


async def test_a_queue_full_of_undroppable_messages_closes_the_socket(hub: Hub) -> None:
    gate = asyncio.Event()
    conn, slow = await connect(hub, panel_slug="main", snapshot=snapshot, socket=FakeSocket(gate=gate))
    results = []
    for i in range(10):
        results.append(hub.send(conn, AckMsg(id=i, ok=True)))
        await flush(2)
    await flush()
    assert results[:5] == [True] * 5 and results[-1] is False
    assert slow.closed == 1008 and hub.connection(conn.id) is None


async def test_terminal_closes(hub: Hub) -> None:
    _, paired = await connect(hub, panel_slug="main", token_id="t1")
    _, other = await connect(hub, panel_slug="main", token_id="t2")
    _, admin = await connect(hub, "admin", session_hash="s1", user_id=3)
    _, admin2 = await connect(hub, "admin", session_hash="s2", user_id=3)
    assert await hub.close_token("t1") == 1
    assert (
        paired.of("error") == [{"type": "error", "code": "revoked", "message": ""}] and paired.closed == 4401
    )
    assert other.closed is None
    assert await hub.close_session("s1") == 1
    assert admin.of("error")[0]["code"] == "unauthorized" and admin.closed == 4401
    assert await hub.close_user(3) == 1 and admin2.closed == 4401
    assert await hub.close_user(3) == 0
    assert [c.token_id for c in hub.connections()] == ["t2"]


async def test_close_all_uses_service_restart(fake_clock: FakeClock) -> None:
    hub = Hub(fake_clock)
    sockets = [(await connect(hub, panel_slug="main"))[1] for _ in range(3)]
    await hub.close_all()
    assert [s.closed for s in sockets] == [1012] * 3 and hub.connections() == []


async def test_a_dead_socket_stops_receiving(hub: Hub) -> None:
    conn, dead = await connect(hub, panel_slug="main", socket=FakeSocket(fail=True))
    assert hub.send(conn, AckMsg(id=1, ok=True))
    await flush()
    assert conn.closed and not hub.send(conn, AckMsg(id=2, ok=True))
    assert not hub.send("c999", AckMsg(id=3, ok=True))
    await hub.unregister(conn)
    await hub.unregister(conn)  # idempotent
    assert dead.sent == []


async def test_a_failing_snapshot_factory_closes_with_1011(hub: Hub) -> None:
    def broken() -> SnapshotMsg:
        raise RuntimeError("no")

    gate = asyncio.Event()
    conn, slow = await connect(hub, panel_slug="main", snapshot=broken, socket=FakeSocket(gate=gate))
    hub.set_panel_controls({"main": frozenset({"vol"})})
    for seq in range(10):
        hub.publish_state("vol", state(seq=seq))
        await flush(2)
    gate.set()
    await flush()
    assert slow.closed == 1011 and conn.closed


async def test_presence_is_latest_wins_and_churn_never_closes_an_admin(hub: Hub) -> None:
    """A slow admin gets at most one queued presence marker, built when it is sent; connection churn
    (or an audit burst) on a full queue resyncs the admin instead of closing it with 1008."""
    gate = asyncio.Event()
    admin_conn, admin = await connect(hub, "admin", snapshot=snapshot, socket=FakeSocket(gate=gate))
    for i in range(40):  # connect/disconnect churn from several IPs
        conn, _ = await connect(hub, panel_slug="main", ip=f"10.0.0.{i % 8}")
        await hub.unregister(conn)
    assert admin_conn.queue is not None and admin_conn.queue.qsize() <= 1
    for _ in range(10):  # audit rows fill the queue: dropped on overflow, never a close
        hub.publish_audit([AuditRecord(ts=datetime(2026, 10, 18, tzinfo=UTC), actor_type=ActorType.SYSTEM,
                                       action="pin_ok")])  # fmt: skip
    hub.publish_reload()
    assert not admin_conn.closed and admin.closed is None
    keeper, _ = await connect(hub, panel_slug="lobby", ip="10.0.1.1")
    gate.set()
    await flush()
    assert not admin_conn.closed and admin.closed is None
    presence = admin.of("presence")
    assert presence and len(presence[-1]["connections"]) == 2  # the current list: admin + keeper
    assert presence[-1]["connections"][1]["conn"] == keeper.id
    assert "snapshot" in admin.types()  # the overflow resynced it


async def test_close_all_is_concurrent_and_bounded(fake_clock: FakeClock) -> None:
    hub = Hub(fake_clock, close_timeout_s=0.01)
    stuck = [(await connect(hub, panel_slug="main", socket=FakeSocket(hang_close=True)))[1] for _ in range(5)]
    _, fine = await connect(hub, panel_slug="main")
    loop = asyncio.get_running_loop()
    started = loop.time()
    await asyncio.wait_for(hub.close_all(), 1.0)
    assert loop.time() - started < 0.5  # 5 stuck sockets closed at once, each bounded
    assert fine.closed == 1012 and all(s.closed is None for s in stuck) and hub.connections() == []


async def test_a_revocation_is_bounded_by_the_close_timeout(fake_clock: FakeClock) -> None:
    hub = Hub(fake_clock, close_timeout_s=0.01)
    _, stuck = await connect(hub, panel_slug="main", token_id="t1", socket=FakeSocket(hang_close=True))
    assert await asyncio.wait_for(hub.close_token("t1"), 1.0) == 1
    assert hub.connections() == [] and stuck.of("error")[0]["code"] == "revoked"


# --------------------------------------------------------------------------- nightly reload (Wave 4 F07)
async def test_nightly_reload_skips_elevated_pages_and_retries_them(hub: Hub, fake_clock: FakeClock) -> None:
    """Architecture §14.3: once a day every open kiosk page reloads (memory creep, the sliding pairing
    cookie), except one in use on the advanced page, which is retried later; pages that came back after
    their reload are never reloaded twice; admin sockets are never told to reload."""
    from automation_server.auth.elevation import ElevationStore, hash_elev_id
    from automation_server.lifespan import nightly_panel_reload, seconds_until_hour

    elevations = ElevationStore(fake_clock, idle_s=600.0, absolute_s=900.0)
    task = asyncio.create_task(nightly_panel_reload(hub, elevations, fake_clock, hour=3, retry_s=300.0))
    await flush()
    wait = seconds_until_hour(fake_clock, 3)
    assert 0 < wait <= 24 * 3600
    await fake_clock.advance(wait - 10)  # just before 03:00, someone opens the advanced page
    elev_id = elevations.start(1, "token:a")
    main, main_socket = await connect(hub, panel_slug="main")
    _busy, busy_socket = await connect(hub, panel_slug="main", elev_hash=hash_elev_id(elev_id), ip="10.0.0.2")
    _admin, admin_socket = await connect(hub, kind="admin")
    await fake_clock.advance(10)
    await flush()
    assert main_socket.of("reload") and not busy_socket.of("reload") and not admin_socket.of("reload")
    await hub.unregister(main)  # the reloaded page comes back on a new socket
    _again, again_socket = await connect(hub, panel_slug="main")
    elevations.end(elev_id)  # the advanced page was left
    await fake_clock.advance(300.0)
    await flush()
    assert busy_socket.of("reload") and not again_socket.of("reload")
    assert len(main_socket.of("reload")) == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def test_seconds_until_hour_is_always_ahead(fake_clock: FakeClock) -> None:
    from automation_server.lifespan import seconds_until_hour

    for hour in range(24):
        assert 1.0 <= seconds_until_hour(fake_clock, hour) <= 24 * 3600 + 3600


def test_build_id_changes_with_the_installed_files(make_settings: Any) -> None:
    """Wave 4 F07: the build id used to be the hard-coded version, so kiosks never reloaded after an
    update. It now carries a digest of the installed files (and ``server.build_id`` still overrides)."""
    from automation_server import __version__
    from automation_server.lifespan import build_id, package_digest

    digest = package_digest()
    assert len(digest) == 8 and int(digest, 16) >= 0
    assert build_id(make_settings()) == f"{__version__}+{digest}"
    assert build_id(make_settings(server={"build_id": "pinned"})) == "pinned"


# --------------------------------------------------------------------------- push filtering (Wave 4 F24)
async def test_pushes_follow_the_panel_snapshot_rules(hub: Hub) -> None:
    """Advanced-only controls reach only an elevated advanced-page socket (checked live), a broken
    control's error reaches panels as "Needs setup", and health only for the panel's own devices."""
    from automation_server.core.model import Section

    hub.set_panel_controls(
        {"main": frozenset({"vol", "mics"})},
        advanced_only={"main": frozenset({"mics"})},
        devices={"main": frozenset({"x32"})},
    )
    elevated = {"now": True}
    _main, main_socket = await connect(hub, panel_slug="main")
    adv, adv_socket = await connect(hub, panel_slug="main", advanced_ok=lambda: elevated["now"])
    adv.section = Section.ADVANCED
    _admin, admin_socket = await connect(hub, kind="admin")
    hub.publish_state("mics", state(0.42))
    await flush()
    assert not main_socket.of("state") and admin_socket.of("state")[-1]["control"] == "mics"
    assert adv_socket.of("state")[-1]["control"] == "mics"
    elevated["now"] = False  # the elevation ended: no more advanced frames
    hub.publish_state("mics", state(0.5, seq=2))
    await flush()
    assert len(adv_socket.of("state")) == 1
    broken = ControlState(
        value=None, status=Status.ERROR, error="gym.lights: QLC+ has no function 'Gym Half'"
    )
    hub.publish_state("vol", broken, broken=True)
    await flush()
    assert main_socket.of("state")[-1]["error"] == "Needs setup"
    assert admin_socket.of("state")[-1]["error"].startswith("gym.lights: QLC+")
    hub.publish_health("lights", DeviceHealth(Health.OFFLINE, "no reply from 192.0.2.5"))
    hub.publish_health("x32", DeviceHealth(Health.ONLINE))
    await flush()
    assert [m["device"] for m in main_socket.of("health")] == ["x32"]
    assert [m["device"] for m in admin_socket.of("health")] == ["lights", "x32"]


async def test_the_hub_remembers_when_each_panel_was_last_seen(hub: Hub, fake_clock: FakeClock) -> None:
    """Wave 4 F63: "last seen" for allowlist and open-mode panels used to be recorded only while a
    dashboard rendered its panels card; a kiosk that came and went unwatched showed "not connected"."""
    assert hub.panel_last_seen("main") is None
    conn, _socket = await connect(hub, panel_slug="main", ip="10.0.0.7")
    assert hub.panel_last_seen("main") == (fake_clock.time(), "10.0.0.7")
    await fake_clock.advance(30.0)
    await hub.unregister(conn)
    left = fake_clock.time()
    await fake_clock.advance(600.0)
    assert hub.panel_last_seen("main") == (left, "10.0.0.7")
