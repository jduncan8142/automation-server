"""``qlcplus.osc`` against the QLC+ OSC input simulator (architecture §5.4, §12).

The pulse hold, level coalescing and feedback freshness run on a ``FakeClock``; the only real waiting
is :func:`until`, which polls for localhost UDP delivery.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from automation_server.clock import FakeClock
from automation_server.drivers.base import (
    AddressKind,
    Capability,
    DeviceHealth,
    DeviceUnavailable,
    DriverContext,
    DriverEvent,
    Health,
    HealthEvent,
    InvalidAddress,
    NotSupported,
    PointEvent,
)
from automation_server.drivers.common.osc import encode
from automation_server.drivers.qlcplus.osc import QlcOscConfig, QlcOscDriver
from automation_server.simulators.qlcplus_osc import QlcOscSimulator, qlc_input_value

FULL = "/show/look/gym-full"
HALF = "/show/look/gym-half"
OFF = "/show/look/gym-off"
MASTER = "/gym/master"
LOOKS = [FULL, HALF, OFF]


async def until(predicate: Callable[[], bool], within: float = 5.0) -> None:
    """Poll (real time) until ``predicate()`` holds: waits for localhost UDP delivery only."""
    deadline = time.monotonic() + within
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.002)


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class FakeResolver:
    """Stands in for ``socket.getaddrinfo`` (which ``loop.getaddrinfo`` calls) for test host names,
    so no test depends on the system's DNS; an empty list means "does not resolve"."""

    def __init__(self, table: dict[str, list[str]]) -> None:
        self.table = table
        self.lookups: list[str] = []
        self._real = socket.getaddrinfo

    def __call__(
        self, host: Any, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> Any:
        if host not in self.table:
            return self._real(host, port, family, type, proto, flags)
        self.lookups.append(host)
        if not self.table[host]:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [
            (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", (ip, port)) for ip in self.table[host]
        ]


def points(events: list[DriverEvent]) -> list[tuple[str, object, bool]]:
    return [(e.address, e.value, e.confirmed) for e in events if isinstance(e, PointEvent)]


def healths(events: list[DriverEvent]) -> list[Health]:
    return [e.health.status for e in events if isinstance(e, HealthEvent)]


class Harness:
    """Builds a simulator and drivers for one test and tears them down, even on failure."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sims: list[QlcOscSimulator] = []
        self.drivers: list[QlcOscDriver] = []

    async def sim(self, **options: object) -> QlcOscSimulator:
        simulator = QlcOscSimulator(clock=self.clock, **options)  # type: ignore[arg-type]
        self.sims.append(simulator)
        await simulator.start()
        return simulator

    async def driver(
        self,
        events: list[DriverEvent] | None = None,
        *,
        context: DriverContext | None = None,
        watch: dict[str, AddressKind] | None = None,
        **config: object,
    ) -> QlcOscDriver:
        config.setdefault("host", "127.0.0.1")
        driver = QlcOscDriver(
            "qlc_osc",
            QlcOscConfig(**config),  # type: ignore[arg-type]
            context or DriverContext(clock=self.clock),
        )
        self.drivers.append(driver)
        if watch:
            driver.watch(watch)
        await driver.start(events.append if events is not None else (lambda _e: None))
        return driver

    async def close(self) -> None:
        for driver in self.drivers:
            await driver.stop()
        for simulator in self.sims:
            await simulator.stop()


@pytest.fixture
async def harness(fake_clock: FakeClock) -> AsyncIterator[Harness]:
    h = Harness(fake_clock)
    yield h
    await h.close()


async def connected(harness: Harness, **config: object) -> tuple[QlcOscSimulator, QlcOscDriver]:
    sim = await harness.sim(solo_frame=LOOKS)
    driver = await harness.driver(port=sim.port, **config)
    await until(lambda: driver.ready)
    return sim, driver


# --------------------------------------------------------------------------- config and addresses
def test_paths_capabilities_and_input_channels() -> None:
    plain = QlcOscDriver("qlc_osc", QlcOscConfig(host="192.0.2.1"))
    plain.check_address(FULL, AddressKind.RECALL)
    plain.check_address(MASTER, AddressKind.LEVEL)
    for address, kind in [
        ("/Look/Full", AddressKind.RECALL),
        ("look/full", AddressKind.RECALL),
        ("/look full", AddressKind.RECALL),
        ("/look/full", AddressKind.MUTE),
        ("/" + "a" * 201, AddressKind.LEVEL),
    ]:
        with pytest.raises(InvalidAddress):
            plain.check_address(address, kind)
    assert plain.capabilities == Capability.RECALL | Capability.LEVEL
    with_feedback = QlcOscDriver("qlc_osc", QlcOscConfig(host="192.0.2.1", feedback_port=9000))
    assert with_feedback.capabilities == (
        Capability.RECALL | Capability.LEVEL | Capability.SUBSCRIBE | Capability.HEALTH
    )
    assert not plain.can_confirm(FULL) and with_feedback.can_confirm(FULL)  # QLC+ never acks input
    # The admin helper shows the channel as QLC+'s UI does (raw CRC-16/X-25 + 1).
    assert plain.input_channel(FULL) == 11358 + 1
    assert plain.input_channel(MASTER) == 51371 + 1


def test_simulator_converts_input_like_qlc() -> None:
    assert qlc_input_value(0.5) == 127  # truncated, not rounded
    assert qlc_input_value(1.0) == 255
    assert qlc_input_value(128) == 128
    assert qlc_input_value("on") is None and qlc_input_value(True) is None


async def test_simulator_toggles_on_every_press_in_each_solo_frame(harness: Harness) -> None:
    """QLC+ calls pressFunction() for every input value above 0 (vcbutton.cpp#L546-L576), so a
    second 1.0 without a release toggles the look off again; frames are independent."""
    sim = await harness.sim(solo_frames=[LOOKS, ["/stage/a", "/stage/b"]])
    edge = await harness.sim(solo_frame=LOOKS, edge_triggered=True)
    presses = [(FULL, 1.0), (FULL, 1.0), ("/stage/a", 1.0), (HALF, 1.0), (HALF, 0.0)]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        for target in (sim, edge):
            for path, value in presses:
                sender.sendto(encode(path, value), target.address)
        await until(lambda: len(sim.received) == 5 and len(edge.received) == 5)
    assert sim.toggles == 4 and sim.active == HALF and sim.active_paths == {HALF, "/stage/a"}
    assert edge.toggles == 2 and edge.active == HALF  # FULL once (no release between), then HALF


async def test_start_returns_at_once_against_an_unroutable_host(fake_clock: FakeClock) -> None:
    driver = QlcOscDriver(
        "qlc_osc",
        QlcOscConfig(host="192.0.2.1", feedback_port=free_udp_port()),
        DriverContext(clock=fake_clock),
    )
    began = time.monotonic()
    await driver.start(lambda _e: None)
    try:
        assert time.monotonic() - began < 0.5
        assert driver.health().status is Health.UNKNOWN
        with pytest.raises(NotSupported):
            await driver.read(FULL)  # OSC input has no query
    finally:
        await driver.stop()


async def test_commands_before_the_socket_is_open_are_refused(harness: Harness) -> None:
    driver = QlcOscDriver("qlc_osc", QlcOscConfig(host="127.0.0.1"), DriverContext(clock=harness.clock))
    with pytest.raises(DeviceUnavailable):
        await driver.recall(FULL)
    with pytest.raises(DeviceUnavailable):
        await driver.set_level(MASTER, 0.5)


async def test_unresolvable_host_is_offline_and_retried(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver = FakeResolver({"no-such-host.invalid": []})
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    driver = await harness.driver(host="no-such-host.invalid")
    await until(lambda: driver.health().status is Health.OFFLINE)
    assert "no-such-host.invalid" in driver.health().detail
    with pytest.raises(DeviceUnavailable, match="cannot reach"):
        await driver.recall(FULL)
    await until(lambda: harness.clock.sleepers >= 1)
    await harness.clock.advance(30.0)  # past any backoff delay: it tries again
    await until(lambda: len(resolver.lookups) >= 2)
    assert driver.health().status is Health.OFFLINE


async def test_a_host_name_is_followed_when_its_address_changes(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("127.0.0.2", 9))
        except OSError:
            pytest.skip("127.0.0.2 is not usable here")
    sim = await harness.sim(solo_frame=LOOKS)
    resolver = FakeResolver({"lighting.test": ["127.0.0.2"]})  # the old address: nothing listens
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    driver = await harness.driver(host="lighting.test", port=sim.port, resolve_every_s=300)
    await until(lambda: driver.ready)
    assert driver._host_ips == {"127.0.0.2"}
    resolver.table["lighting.test"] = ["127.0.0.1"]  # the lighting PC got a new DHCP lease
    await until(lambda: harness.clock.sleepers >= 1)
    await harness.clock.advance(300.0)
    await until(lambda: driver._host_ips == {"127.0.0.1"})
    await driver.set_level(MASTER, 0.5)
    await until(lambda: sim.levels.get(MASTER) == 0.5)  # commands follow the new address
    resolver.table["lighting.test"] = []  # a failed lookup keeps the current address
    await harness.clock.advance(300.0)
    await until(lambda: len(resolver.lookups) == 3)
    assert driver.ready and driver._host_ips == {"127.0.0.1"}


# --------------------------------------------------------------------------- commands
async def test_recall_pulse_shape_timing_and_float_types(harness: Harness) -> None:
    sim, driver = await connected(harness)
    pulse = asyncio.create_task(driver.recall(FULL, group=LOOKS))
    await until(lambda: len(sim.received) == 1)
    assert not pulse.done()  # holding the button for pulse_hold_s of the driver's clock
    await harness.clock.advance(0.05)
    await pulse
    await until(lambda: len(sim.received) == 2)
    (t_on, on), (t_off, off) = sim.pulses(FULL)
    assert (on, off) == (1.0, 0.0)
    assert type(on) is float and type(off) is float
    assert all(b",f\x00\x00" in raw for raw in sim.datagrams)  # explicit float type tags
    assert t_off - t_on == pytest.approx(0.05)
    assert sim.active == FULL


async def test_solo_frame_exclusivity_and_the_toggle_off_hazard(harness: Harness) -> None:
    sim, driver = await connected(harness, pulse_hold_s=0.02)

    async def recall(path: str) -> None:
        task = asyncio.create_task(driver.recall(path))
        await until(lambda: bool(sim.pulses(path)) and sim.pulses(path)[-1][1] == 1.0)
        await harness.clock.advance(0.02)
        await task
        await until(lambda: sim.pulses(path)[-1][1] == 0.0)

    await recall(FULL)
    await recall(HALF)
    assert sim.active == HALF  # QLC+'s Solo Frame released FULL
    await recall(HALF)
    assert sim.active is None  # re-pressing a Toggle turns the look off: the service must not resend
    assert sim.toggles == 3


async def test_overlapping_recalls_on_one_path_are_serialized(harness: Harness) -> None:
    sim, driver = await connected(harness)
    first = asyncio.create_task(driver.recall(FULL))
    second = asyncio.create_task(driver.recall(FULL))
    await until(lambda: len(sim.received) == 1)
    await harness.clock.advance(0.05)
    await until(lambda: len(sim.received) == 3)
    await harness.clock.advance(0.05)
    await asyncio.gather(first, second)
    await until(lambda: len(sim.received) == 4)
    assert [value for _, value in sim.pulses(FULL)] == [1.0, 0.0, 1.0, 0.0]


async def test_a_cancelled_recall_still_releases(harness: Harness) -> None:
    sim, driver = await connected(harness)
    pulse = asyncio.create_task(driver.recall(FULL))
    await until(lambda: len(sim.received) == 1)
    pulse.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pulse
    await until(lambda: len(sim.received) == 2)
    assert [value for _, value in sim.pulses(FULL)] == [1.0, 0.0]


async def test_levels_are_clamped_floats_and_coalesced(harness: Harness) -> None:
    sim, driver = await connected(harness)
    await driver.set_level(MASTER, 0.5)
    await until(lambda: sim.levels.get(MASTER) == 0.5)
    for step in range(1, 11):  # a fast drag inside one coalescing interval
        await driver.set_level(MASTER, step / 10)
    await harness.clock.advance(0.05)
    await until(lambda: sim.levels.get(MASTER) == pytest.approx(1.0))
    assert [round(v, 3) for _, v in sim.pulses(MASTER)] == [0.5, 1.0]
    await harness.clock.advance(0.05)
    await driver.set_level(MASTER, 1.7)
    await harness.clock.advance(0.05)
    await driver.set_level(MASTER, -0.3)
    await until(lambda: sim.levels.get(MASTER) == 0.0)
    assert [v for _, v in sim.pulses(MASTER)][-2:] == [1.0, 0.0]
    assert all(type(v) is float for _, v in sim.pulses(MASTER))
    with pytest.raises(ValueError):
        await driver.set_level(MASTER, float("inf"))


async def test_stop_flushes_the_final_level(harness: Harness) -> None:
    sim, driver = await connected(harness)
    await driver.set_level(MASTER, 0.2)
    await driver.set_level(MASTER, 0.9)  # pending behind the interval
    await driver.stop()
    await until(lambda: sim.levels.get(MASTER) == pytest.approx(0.9))


# --------------------------------------------------------------------------- feedback
async def test_feedback_confirms_state_and_makes_the_device_online(harness: Harness) -> None:
    feedback_port = free_udp_port()
    sim = await harness.sim(solo_frame=LOOKS, feedback_to=("127.0.0.1", feedback_port))
    events: list[DriverEvent] = []
    watch = {FULL: AddressKind.RECALL, HALF: AddressKind.RECALL, MASTER: AddressKind.LEVEL}
    driver = await harness.driver(
        events, watch=watch, port=sim.port, feedback_port=feedback_port, feedback_bind="127.0.0.1"
    )
    await until(lambda: driver.ready and driver._listener is not None)
    assert driver.health().status is Health.UNKNOWN  # no feedback yet

    pulse = asyncio.create_task(driver.recall(FULL))
    await until(lambda: (FULL, True, True) in points(events))
    assert driver.health().status is Health.ONLINE
    await harness.clock.advance(0.05)
    await pulse
    sim.external_press(HALF)  # someone presses another look in the VC
    await until(lambda: (HALF, True, True) in points(events))
    await until(lambda: (FULL, False, True) in points(events))
    await driver.set_level(MASTER, 0.5)
    await until(lambda: points(events)[-1][0] == MASTER)
    assert points(events)[-1][1] == pytest.approx(127 / 255, abs=1e-6)  # QLC+'s (char)(255·0.5) echoed back
    sim.send_feedback(OFF, 1.0)  # unwatched path: refreshes health only
    sim.send_feedback(MASTER, 0.25)  # sentinel: loopback UDP from one socket arrives in order
    await until(lambda: points(events)[-1][1] == 0.25)
    assert all(address != OFF for address, _, _ in points(events))
    assert driver.health().last_seen is not None

    await harness.clock.advance(60.0)  # feedback_fresh_s without a datagram
    await until(lambda: driver.health().status is Health.UNKNOWN)
    assert healths(events) == [Health.ONLINE, Health.UNKNOWN]


async def test_feedback_from_a_foreign_source_is_dropped(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    feedback_port = free_udp_port()
    events: list[DriverEvent] = []
    driver = await harness.driver(
        events, watch={FULL: AddressKind.RECALL}, feedback_port=feedback_port, feedback_bind="127.0.0.1"
    )
    await until(lambda: driver._listener is not None)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as spoof:
        try:
            spoof.bind(("127.0.0.2", 0))  # another host on the LAN, as far as the driver can tell
        except OSError:
            pytest.skip("127.0.0.2 is not usable as a source address here")
        for _ in range(3):
            spoof.sendto(encode(FULL, 1.0), ("127.0.0.1", feedback_port))
        await until(lambda: driver.dropped_foreign == 3)
    assert points(events) == [] and driver.health().status is Health.UNKNOWN
    drops = [
        r for r in caplog.records if r.levelno == logging.WARNING and "dropped OSC feedback" in r.getMessage()
    ]
    assert len(drops) == 1 and "127.0.0.2" in drops[0].getMessage()  # once per source, then counted
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as qlc:
        qlc.bind(("127.0.0.1", 0))
        qlc.sendto(b"garbage!", ("127.0.0.1", feedback_port))
        await until(lambda: driver.dropped_malformed == 1)
        qlc.sendto(encode(FULL, 1.0), ("127.0.0.1", feedback_port))
        await until(lambda: points(events) == [(FULL, True, True)])
    assert driver.health().status is Health.ONLINE


async def test_stop_shuts_feedback_out_first(harness: Harness) -> None:
    feedback_port = free_udp_port()
    driver = await harness.driver(
        watch={FULL: AddressKind.RECALL}, feedback_port=feedback_port, feedback_bind="127.0.0.1"
    )
    await until(lambda: driver._listener is not None)
    await driver.stop()
    driver._on_feedback(encode(FULL, 1.0), ("127.0.0.1", 9))  # a datagram delivered during shutdown
    assert driver._tasks == set() and driver._listener is None  # no freshness timer left behind
    assert driver.health().status is Health.UNKNOWN


async def test_feedback_port_in_use_degrades_but_commands_still_work(harness: Harness) -> None:
    sim = await harness.sim(solo_frame=LOOKS)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as squatter:
        squatter.bind(("127.0.0.1", 0))
        taken = int(squatter.getsockname()[1])
        driver = await harness.driver(port=sim.port, feedback_port=taken, feedback_bind="127.0.0.1")
        await until(lambda: driver.health().status is Health.DEGRADED)
        assert f"UDP {taken}" in driver.health().detail
        await driver.set_level(MASTER, 0.4)
        await until(lambda: sim.levels.get(MASTER) == pytest.approx(0.4))


# --------------------------------------------------------------------------- health_from
async def test_health_from_borrows_a_sibling_capped_at_degraded(harness: Harness) -> None:
    sibling = {"qlc_ws": DeviceHealth(Health.ONLINE)}
    context = DriverContext(clock=harness.clock, health_of=sibling.get)
    events: list[DriverEvent] = []
    driver = await harness.driver(events, context=context, health_from="qlc_ws")
    assert driver.health() == DeviceHealth(Health.ONLINE, "health from qlc_ws")
    for status, expected in [
        (Health.OFFLINE, Health.DEGRADED),  # web API down: "no feedback", commands still sent
        (Health.ERROR, Health.DEGRADED),
        (Health.DEGRADED, Health.DEGRADED),
        (Health.UNKNOWN, Health.UNKNOWN),
        (Health.DISABLED, Health.DEGRADED),  # OSC-only mode: "no feedback", never "connecting" (F10)
        (Health.ONLINE, Health.ONLINE),
    ]:
        driver.sibling_health_changed("qlc_ws", DeviceHealth(status, "detail"))
        assert driver.health().status is expected, status
    driver.sibling_health_changed("x32", DeviceHealth(Health.OFFLINE))  # not our sibling
    assert driver.health().status is Health.ONLINE
    driver.sibling_health_changed("qlc_ws", DeviceHealth(Health.OFFLINE))
    assert driver.health().detail == "no feedback (qlc_ws is offline)"
    # One event per change of status or detail ("qlc_ws is offline" -> "qlc_ws is error" is a change).
    assert healths(events) == [
        Health.ONLINE, Health.DEGRADED, Health.DEGRADED, Health.DEGRADED, Health.UNKNOWN, Health.DEGRADED,
        Health.ONLINE, Health.DEGRADED,
    ]  # fmt: skip


async def test_own_feedback_beats_a_borrowed_health(harness: Harness) -> None:
    feedback_port = free_udp_port()
    sim = await harness.sim(solo_frame=LOOKS, feedback_to=("127.0.0.1", feedback_port))
    context = DriverContext(clock=harness.clock, health_of=lambda _d: DeviceHealth(Health.OFFLINE))
    driver = await harness.driver(
        context=context, port=sim.port, health_from="qlc_ws", feedback_port=feedback_port,
        feedback_bind="127.0.0.1",
    )  # fmt: skip
    assert driver.health().status is Health.DEGRADED
    await until(lambda: driver._listener is not None)
    sim.send_feedback(FULL, 1.0)
    await until(lambda: driver.health().status is Health.ONLINE)
    await harness.clock.advance(60.0)
    await until(lambda: driver.health().status is Health.DEGRADED)


async def test_send_only_device_is_degraded_not_connecting_forever(harness: Harness) -> None:
    """Wave 4 F10: a qlcplus.osc device with no feedback port and no ``health_from`` can never report
    back; once its command socket is open it says so ("send only") instead of "connecting" forever."""
    events: list[DriverEvent] = []
    driver = await harness.driver(events)
    await until(lambda: driver._transport is not None)
    assert driver.health() == DeviceHealth(Health.DEGRADED, "send only: no feedback configured")
