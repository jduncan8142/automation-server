"""``shelly.rpc`` against the Shelly RPC simulator.

Timers (heartbeat, request timeout, backoff) run on a ``FakeClock``; the only real waiting is
:func:`until`, which polls for localhost socket I/O. Every test checks the driver sent only
allowlisted methods.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable

import pytest

from automation_server.clock import FakeClock
from automation_server.drivers.base import (
    AddressKind,
    Capability,
    DeviceUnavailable,
    DriverContext,
    DriverEvent,
    Health,
    HealthEvent,
    InvalidAddress,
    PointEvent,
    RecallIncomplete,
)
from automation_server.drivers.registry import load_registry
from automation_server.drivers.shelly import (
    BAD_CREDENTIALS,
    METHODS,
    NEEDS_PASSWORD,
    ShellyConfig,
    ShellyDriver,
    ShellyRequestTimeout,
    digest_response,
)
from automation_server.simulators.shelly import ShellySimulator

ON, OFF = "switch:0:on", "switch:0:off"
WATCH = {ON: AddressKind.RECALL, OFF: AddressKind.RECALL}
FAR = 60.0


async def until(predicate: Callable[[], bool], within: float = 5.0) -> None:
    deadline = time.monotonic() + within
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.002)


def points(events: list[DriverEvent]) -> list[tuple[str, object]]:
    return [(e.address, e.value) for e in events if isinstance(e, PointEvent)]


def last_health(events: list[DriverEvent]) -> Health | None:
    found = [e.health.status for e in events if isinstance(e, HealthEvent)]
    return found[-1] if found else None


class Harness:
    def __init__(self) -> None:
        self.sims: list[ShellySimulator] = []
        self.drivers: list[ShellyDriver] = []

    async def sim(self, **kwargs: object) -> ShellySimulator:
        sim = ShellySimulator(**kwargs)  # type: ignore[arg-type]
        await sim.start()
        self.sims.append(sim)
        return sim

    async def driver(
        self, sim: ShellySimulator, clock: FakeClock, *, secret: str | None = None, watch: bool = True
    ) -> tuple[ShellyDriver, list[DriverEvent]]:
        events: list[DriverEvent] = []
        config = ShellyConfig(host=sim.host, port=sim.port)
        driver = ShellyDriver("plug", config, DriverContext(clock=clock, secret=secret))
        if watch:
            driver.watch(WATCH)
        await driver.start(events.append)
        self.drivers.append(driver)
        return driver, events

    async def close(self) -> None:
        for driver in self.drivers:
            await driver.stop()
        for sim in self.sims:
            assert set(sim.received) <= METHODS, sim.received
            await sim.stop()


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    h = Harness()
    try:
        yield h
    finally:
        await h.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


# --------------------------------------------------------------------------- pure
def test_registered_and_capabilities() -> None:
    cls = load_registry().get("shelly.rpc")
    assert cls is ShellyDriver
    driver = ShellyDriver("p", ShellyConfig(host="192.0.2.5"))
    assert driver.capabilities & Capability.RECALL
    assert driver.capabilities & Capability.SUBSCRIBE
    assert driver.idempotent_recall is True
    assert driver.describe_endpoint() == "192.0.2.5:80"


@pytest.mark.parametrize("address", ["switch:0:on", "switch:0:off", "switch:3:on", "switch:15:off"])
def test_accepts_switch_addresses(address: str) -> None:
    ShellyDriver("p", ShellyConfig(host="h")).check_address(address, AddressKind.RECALL)


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("switch:0", AddressKind.RECALL),
        ("switch:0:toggle", AddressKind.RECALL),
        ("switch:100:on", AddressKind.RECALL),
        ("Shelly.Reboot", AddressKind.RECALL),
        ("switch:0:on", AddressKind.LEVEL),
        ("switch:0:on", AddressKind.MUTE),
    ],
)
def test_rejects_other_addresses(address: str, kind: AddressKind) -> None:
    with pytest.raises(InvalidAddress):
        ShellyDriver("p", ShellyConfig(host="h")).check_address(address, kind)


def test_config_rejects_urls_and_credentials() -> None:
    for host in ("http://192.0.2.5", "admin:pw@192.0.2.5", "a b"):
        with pytest.raises(ValueError):
            ShellyConfig(host=host)


def test_digest_matches_shelly_formula() -> None:
    import hashlib

    def h(s: str) -> str:
        return hashlib.sha256(s.encode()).hexdigest()

    ha1 = h("admin:shellyplug-x:pw")
    ha2 = h("dummy_method:dummy_uri")
    assert digest_response("pw", "shellyplug-x", 123, 456) == h(f"{ha1}:123:1:456:auth:{ha2}")


# --------------------------------------------------------------------------- against the simulator
async def test_connects_and_reports_state(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim()
    sim.outputs[0] = True
    driver, events = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    assert points(events) == [(ON, True), (OFF, False)]


async def test_recall_switches_and_confirms(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim()
    driver, events = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    events.clear()
    await driver.recall(ON, group=[OFF])
    assert sim.outputs[0] is True
    assert points(events) == [(ON, True), (OFF, False)]
    await driver.recall(ON, group=[OFF])  # idempotent: no change, nothing re-emitted
    assert sim.outputs[0] is True
    assert points(events) == [(ON, True), (OFF, False)]
    await driver.recall(OFF, group=[ON])
    assert sim.outputs[0] is False
    assert points(events)[-2:] == [(ON, False), (OFF, True)]


async def test_button_press_is_pushed(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim()
    driver, events = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    events.clear()
    await sim.press_button(0)
    await until(lambda: (ON, True) in points(events))
    assert (OFF, False) in points(events)


async def test_group_switches_other_relays_off(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim(switches=2)
    sim.outputs[1] = True
    driver, _ = await harness.driver(sim, clock)
    driver.watch({"switch:0:on": AddressKind.RECALL, "switch:1:on": AddressKind.RECALL})
    await until(lambda: driver.health().status is Health.ONLINE)
    await driver.recall("switch:0:on", group=["switch:1:on", "switch:0:off"])
    assert sim.outputs == {0: True, 1: False}


async def test_group_member_failure_is_incomplete(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim(switches=1)
    driver, _ = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    with pytest.raises(RecallIncomplete) as info:
        await driver.recall(ON, group=["switch:5:on"])  # no such relay on this device
    assert info.value.started is True
    assert info.value.unstopped == ("switch:5:on",)
    assert sim.outputs[0] is True


async def test_read_and_discover(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim(switches=2, names={0: "Tree"})
    driver, _ = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    sim.outputs[1] = True
    event = await driver.read("switch:1:off")
    assert event is not None and event.value is False and event.confirmed
    found = await driver.discover()
    assert [(p.address, p.label) for p in found] == [
        ("switch:0:on", "Tree On"),
        ("switch:0:off", "Tree Off"),
        ("switch:1:on", "Switch 1 On"),
        ("switch:1:off", "Switch 1 Off"),
    ]


async def test_offline_then_reconnect_resyncs(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim()
    driver, events = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    await sim.drop_clients()
    await until(lambda: driver.health().status is Health.OFFLINE)
    with pytest.raises(DeviceUnavailable):
        await driver.recall(ON)
    assert await driver.read(ON) is None
    sim.outputs[0] = True  # changed while we were away
    events.clear()
    await until(lambda: clock.sleepers >= 1)
    await clock.advance(FAR)
    await until(lambda: driver.health().status is Health.ONLINE)
    assert points(events) == [(ON, True), (OFF, False)]


async def test_unreachable_is_offline(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim()
    port = sim.port
    await sim.stop()
    harness.sims.remove(sim)
    events: list[DriverEvent] = []
    driver = ShellyDriver("plug", ShellyConfig(host="127.0.0.1", port=port), DriverContext(clock=clock))
    await driver.start(events.append)
    harness.drivers.append(driver)
    await until(lambda: driver.health().status is Health.OFFLINE)


async def test_request_timeout_recycles_the_socket(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim()
    driver, _ = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    sim.hang = True
    task = asyncio.create_task(driver.recall(ON))
    await until(lambda: "Switch.Set" in sim.received)
    await until(lambda: clock.sleepers >= 2)  # request timer + heartbeat
    await clock.advance(3.0)
    with pytest.raises(ShellyRequestTimeout):
        await task
    await until(lambda: sim.clients == 0)


async def test_digest_auth(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim(password="pw-test")
    driver, events = await harness.driver(sim, clock, secret="pw-test")
    await until(lambda: driver.health().status is Health.ONLINE)
    await driver.recall(ON, group=[OFF])
    assert sim.outputs[0] is True
    assert sim.auth_failures == 1  # only the first, unauthenticated request
    assert (ON, True) in points(events)


async def test_wrong_password_is_error(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim(password="pw-test")
    driver, _ = await harness.driver(sim, clock, secret="wrong")
    await until(lambda: driver.health().status is Health.ERROR)
    assert driver.health().detail == BAD_CREDENTIALS


async def test_missing_password_is_error(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim(password="pw-test")
    driver, _ = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ERROR)
    assert driver.health().detail == NEEDS_PASSWORD


async def test_heartbeat_resyncs(harness: Harness, clock: FakeClock) -> None:
    sim = await harness.sim()
    driver, events = await harness.driver(sim, clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    sim.outputs[0] = True  # changed without a notification
    events.clear()
    before = sim.received.count("Shelly.GetStatus")
    await clock.advance(10.0)
    await until(lambda: sim.received.count("Shelly.GetStatus") > before)
    await until(lambda: (ON, True) in points(events))
    assert last_health(events) in (None, Health.ONLINE)
