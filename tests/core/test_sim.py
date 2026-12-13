"""The in-process ``sim`` driver (architecture §5.5)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from automation_server.clock import FakeClock
from automation_server.drivers.base import (
    AddressKind,
    BaseDriver,
    Capability,
    DeviceHealth,
    DeviceUnavailable,
    Driver,
    DriverContext,
    DriverEvent,
    Health,
    HealthEvent,
    InvalidAddress,
    PointEvent,
    Simulation,
    simulation_of,
)
from automation_server.drivers.sim import SimConfig, SimDriver


class Sim:
    """A started SimDriver plus the events it emitted."""

    def __init__(self, clock: FakeClock, **config: object) -> None:
        self.clock = clock
        self.events: list[DriverEvent] = []
        self.driver = SimDriver("dev", SimConfig.model_validate(config), DriverContext(clock=clock))

    def points(self) -> list[tuple[str, object]]:
        return [(e.address, e.value) for e in self.events if isinstance(e, PointEvent)]

    def health(self) -> list[Health]:
        return [e.health.status for e in self.events if isinstance(e, HealthEvent)]


@pytest.fixture
async def make_sim(fake_clock: FakeClock) -> AsyncIterator[type[Sim]]:
    made: list[Sim] = []

    class Factory(Sim):
        def __init__(self, **config: object) -> None:
            super().__init__(fake_clock, **config)
            made.append(self)

    yield Factory
    for sim in made:
        await sim.driver.stop()


def test_simulation_hook_is_offered_only_by_simulated_devices() -> None:
    """The admin Simulate card finds its knobs through ``simulation_of``, not the driver class."""
    driver = SimDriver("dev", SimConfig(latency_ms=40))
    simulation = simulation_of(driver)
    assert simulation is driver and isinstance(simulation, Simulation)
    assert (simulation.online, simulation.latency_ms, simulation.drop_rate) == (True, 40, 0.0)
    assert simulation_of(BaseDriver("real", SimConfig())) is None  # real drivers: no knobs
    assert simulation_of(None) is None  # no running driver

    class PluginDriver:  # a plug-in need not subclass BaseDriver to offer a simulation
        simulation = driver

    assert simulation_of(PluginDriver()) is driver

    class Bogus:  # an attribute that is not a Simulation is ignored
        simulation = "yes"

    assert simulation_of(Bogus()) is None


def test_protocol_capabilities_and_addresses() -> None:
    driver = SimDriver("dev", SimConfig())
    assert isinstance(driver, Driver)
    assert driver.capabilities == (
        Capability.RECALL
        | Capability.LEVEL
        | Capability.MUTE
        | Capability.READ
        | Capability.SUBSCRIBE
        | Capability.HEALTH
        | Capability.DISCOVER
    )
    for kind in AddressKind:
        driver.check_address("/main/st/mix/fader", kind)
        driver.check_address("function#12", kind)
        with pytest.raises(InvalidAddress):
            driver.check_address("no spaces", kind)
        with pytest.raises(InvalidAddress):
            driver.check_address("", kind)


async def test_confirms_its_own_writes_after_latency(make_sim: type[Sim], fake_clock: FakeClock) -> None:
    sim = make_sim(latency_ms=50)
    await sim.driver.start(sim.events.append)
    assert sim.health() == [Health.ONLINE]
    await sim.driver.set_level("/fader", 0.25)
    await sim.driver.set_mute("/on", True)
    assert sim.points() == []
    await fake_clock.advance(0.05)
    assert sim.points() == [("/fader", 0.25), ("/on", True)]
    assert all(isinstance(e, PointEvent) and e.confirmed for e in sim.events if isinstance(e, PointEvent))
    await sim.driver.set_level("/fader", 0.25)  # the same value is confirmed again (a confirm-GET)
    await fake_clock.advance(0.05)
    assert sim.points()[-1] == ("/fader", 0.25)
    assert [(c.op, c.address, c.value) for c in sim.driver.history] == [
        ("level", "/fader", 0.25),
        ("mute", "/on", True),
        ("level", "/fader", 0.25),
    ]


async def test_recall_groups_are_exclusive(make_sim: type[Sim]) -> None:
    sim = make_sim()
    await sim.driver.start(sim.events.append)
    await sim.driver.recall("/look/a", group=("/look/b", "/look/c"))
    await sim.driver.recall("/look/b", group=("/look/a", "/look/c"))
    for _ in range(5):
        await sim.clock.advance(0)
    assert sim.points() == [
        ("/look/b", False),
        ("/look/c", False),
        ("/look/a", True),
        ("/look/a", False),  # only changes are reported for the siblings
        ("/look/b", True),
    ]
    assert sim.driver.value("/look/a") is False and sim.driver.value("/look/b") is True


async def test_drop_rate_loses_commands(make_sim: type[Sim]) -> None:
    sim = make_sim(drop_rate=1.0)
    await sim.driver.start(sim.events.append)
    await sim.driver.set_level("/fader", 0.5)
    await sim.clock.advance(1.0)
    assert sim.points() == [] and sim.driver.value("/fader") is None
    assert len(sim.driver.history) == 1  # it was sent, then lost on the wire
    sim.driver.set_drop_rate(0.0)
    await sim.driver.set_level("/fader", 0.5)
    await sim.clock.advance(0)
    assert sim.points() == [("/fader", 0.5)]


async def test_offline_refuses_commands_and_reads(make_sim: type[Sim]) -> None:
    sim = make_sim(start_offline=True)
    await sim.driver.start(sim.events.append)
    assert sim.health() == [Health.OFFLINE] and not sim.driver.online
    with pytest.raises(DeviceUnavailable):
        await sim.driver.set_level("/fader", 0.5)
    with pytest.raises(DeviceUnavailable):
        await sim.driver.recall("/look/a")
    assert await sim.driver.read("/fader") is None
    sim.driver.set_online(True)
    assert sim.health() == [Health.OFFLINE, Health.ONLINE]


async def test_writes_in_flight_are_lost_when_the_device_drops(make_sim: type[Sim]) -> None:
    sim = make_sim(latency_ms=100)
    await sim.driver.start(sim.events.append)
    await sim.driver.set_level("/fader", 0.5)
    sim.driver.set_online(False)
    await sim.clock.advance(0.2)
    assert sim.points() == [] and sim.driver.value("/fader") is None


async def test_read_answers_with_values_or_watched_defaults(make_sim: type[Sim]) -> None:
    sim = make_sim(latency_ms=10)
    sim.driver.watch({"/fader": AddressKind.LEVEL, "/on": AddressKind.MUTE, "/look/a": AddressKind.RECALL})
    await sim.driver.start(sim.events.append)

    async def answer(address: str) -> PointEvent | None:
        task = asyncio.ensure_future(sim.driver.read(address))
        await sim.clock.advance(0.01)  # the answer comes after the device's latency
        return await task

    async def read(address: str) -> object:
        event = await answer(address)
        assert event is not None and event.confirmed and event.device_id == "dev"
        return event.value

    assert await answer("/never") is None  # neither written nor watched
    assert await read("/fader") == 0.0
    assert await read("/on") is False
    assert await read("/look/a") is False
    sim.driver.inject_external("/fader", 0.7)
    assert await read("/fader") == 0.7
    assert sim.points() == [("/fader", 0.7)]  # only the injection: read() answers are not emitted


async def test_inject_external_simulates_the_desk(make_sim: type[Sim]) -> None:
    sim = make_sim()
    sim.driver.inject_external("/fader", 0.3)  # before start: stored, nobody to tell
    assert sim.driver.value("/fader") == 0.3
    await sim.driver.start(sim.events.append)
    sim.driver.inject_external("/fader", 1.7)
    sim.driver.inject_external("/on", True)
    assert sim.points() == [("/fader", 1.0), ("/on", True)]  # levels are clamped to 0..1


async def test_health_from_borrows_sibling_health_capped_at_degraded() -> None:
    sibling = DeviceHealth(Health.OFFLINE)
    events: list[DriverEvent] = []
    context = DriverContext(
        clock=FakeClock(), health_of=lambda device_id: sibling if device_id == "fb" else None
    )
    driver = SimDriver("cmd", SimConfig(health_from="fb"), context)
    await driver.start(events.append)
    assert driver.health().status is Health.DEGRADED and "no feedback" in driver.health().detail
    for status, expected in [
        (Health.ONLINE, Health.ONLINE),
        (Health.UNKNOWN, Health.UNKNOWN),
        (Health.ERROR, Health.DEGRADED),
        (Health.DISABLED, Health.DEGRADED),
        (Health.DEGRADED, Health.DEGRADED),
    ]:
        driver.sibling_health_changed("fb", DeviceHealth(status))
        assert driver.health().status is expected, status
    driver.sibling_health_changed("other", DeviceHealth(Health.OFFLINE))  # not our sibling
    assert driver.health().status is Health.DEGRADED
    driver.set_online(False)  # its own outage wins over anything borrowed
    assert driver.health().status is Health.OFFLINE
    await driver.stop()


async def test_latency_and_discover(make_sim: type[Sim]) -> None:
    sim = make_sim(latency_ms=10)
    sim.driver.set_latency(250)
    assert sim.driver.latency_ms == 250
    sim.driver.set_latency(999_999)
    assert sim.driver.latency_ms == 10_000
    sim.driver.watch({"/b": AddressKind.MUTE, "/a": AddressKind.LEVEL})
    points = await sim.driver.discover()
    assert [(p.address, p.kind) for p in points] == [("/a", AddressKind.LEVEL), ("/b", AddressKind.MUTE)]


def test_config_model() -> None:
    assert SimConfig().latency_ms == 0
    with pytest.raises(ValueError):
        SimConfig.model_validate({"latency_ms": -1})
    with pytest.raises(ValueError):
        SimConfig.model_validate({"drop_rate": 2})
    with pytest.raises(ValueError):
        SimConfig.model_validate({"password": "x"})
