"""``DeviceManager``: build/apply/start/stop/restart, config and secret handling, sibling health."""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from pydantic import BaseModel, ConfigDict

from automation_server.auth.secrets import SecretStore
from automation_server.clock import FakeClock
from automation_server.core.model import Device
from automation_server.drivers.base import (
    BaseDriver,
    Capability,
    DeviceHealth,
    DriverEvent,
    Health,
    HealthEvent,
    NotSupported,
    PointEvent,
    Sink,
)
from automation_server.drivers.manager import (
    BadDriverConfig,
    DeviceManager,
    MissingSecret,
    UnknownDriverKind,
    build_driver,
)
from automation_server.drivers.registry import DriverRegistry
from automation_server.drivers.sim import SimDriver


class ProbeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "192.0.2.1"
    fail_start: bool = False


class Probe(BaseDriver):
    """Records what the manager does to it."""

    kind: ClassVar[str] = "probe"
    config_model: ClassVar[type[BaseModel]] = ProbeConfig
    base_capabilities: ClassVar[Capability] = Capability.LEVEL

    def __init__(self, device_id: str, config: BaseModel, context: object = None) -> None:
        super().__init__(device_id, config, context)  # type: ignore[arg-type]
        self.started = 0
        self.stopped = 0
        self.siblings: list[tuple[str, Health]] = []

    async def start(self, sink: Sink) -> None:
        assert isinstance(self.config, ProbeConfig)
        if self.config.fail_start:
            raise RuntimeError("boom")
        await super().start(sink)
        self.started += 1
        self._set_health(Health.ONLINE)

    async def stop(self) -> None:
        self.stopped += 1
        await super().stop()

    def sibling_health_changed(self, device_id: str, health: DeviceHealth) -> None:
        self.siblings.append((device_id, health.status))

    def go(self, status: Health) -> None:
        self._set_health(status)


def probe(device_id: str, *, enabled: bool = True, secret: str | None = None, **config: object) -> Device:
    return Device(id=device_id, name=device_id, driver="probe", enabled=enabled, config=config, secret=secret)


@pytest.fixture
def secrets_dir(tmp_path: pytest.TempPathFactory) -> SecretStore:
    store = SecretStore(tmp_path / "secrets")  # type: ignore[operator]
    store.ensure()
    return store


@pytest.fixture
def manager(secrets_dir: SecretStore, fake_clock: FakeClock) -> DeviceManager:
    return DeviceManager(DriverRegistry({"probe": Probe, "sim": SimDriver}), secrets_dir, fake_clock)


def probe_of(manager: DeviceManager, device_id: str) -> Probe:
    driver = manager.get(device_id)
    assert isinstance(driver, Probe)
    return driver


# --------------------------------------------------------------------------- build
def test_build_resolves_the_secret(manager: DeviceManager, secrets_dir: SecretStore) -> None:
    secrets_dir.write("probe_password", "s3cret")
    driver = manager.build(probe("a", secret="file:probe_password"))
    assert isinstance(driver, Probe) and driver.context.secret == "s3cret"
    assert driver.context.clock is manager.clock
    assert "s3cret" not in repr(driver.context)


def test_build_reads_env_secrets(manager: DeviceManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTOMATION_SECRET_PROBE", "from-env")
    driver = manager.build(probe("a", secret="env:AUTOMATION_SECRET_PROBE"))
    assert isinstance(driver, Probe) and driver.context.secret == "from-env"


def test_build_errors(manager: DeviceManager) -> None:
    with pytest.raises(MissingSecret, match="missing"):
        manager.build(probe("a", secret="file:nope"))
    with pytest.raises(UnknownDriverKind):
        manager.build(Device(id="a", name="a", driver="acme.console"))
    with pytest.raises(BadDriverConfig) as info:
        manager.build(probe("a", port="hunter2"))
    assert "port" in str(info.value) and "hunter2" not in str(info.value)  # values are never echoed
    with pytest.raises(MissingSecret):
        build_driver(manager.registry, probe("a", secret="file:x"), secrets=None)
    driver = build_driver(
        manager.registry, probe("a", secret="file:nope"), secrets=None, resolve_secret=False
    )
    assert driver.context.secret is None  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- apply / start / stop
async def test_apply_builds_then_start_all_starts(manager: DeviceManager) -> None:
    events: list[DriverEvent] = []
    errors = await manager.apply(
        [probe("a"), probe("b", enabled=False), Device(id="c", name="c", driver="nope"), probe("d", port=1)]
    )
    assert set(errors) == {"c", "d"} and "no driver registered" in errors["c"]
    assert probe_of(manager, "a").started == 0  # nothing starts before start_all
    assert manager.health("a").status is Health.UNKNOWN
    assert manager.health("b").status is Health.DISABLED
    assert manager.health("c").status is Health.ERROR and manager.health("c").detail == errors["c"]
    assert manager.health("ghost").status is Health.UNKNOWN
    assert set(manager.drivers()) == {"a"} and manager.errors() == errors
    await manager.start_all(sink=events.append)
    assert probe_of(manager, "a").started == 1
    assert manager.health("a").status is Health.ONLINE
    assert events == [HealthEvent("a", manager.health("a"))]
    assert set(manager.health_all()) == {"a", "b", "c", "d"}
    await manager.stop_all()
    assert probe_of(manager, "a").stopped == 1


async def test_apply_diffs_devices(manager: DeviceManager) -> None:
    await manager.apply([probe("a"), probe("b"), probe("c")])
    await manager.start_all(sink=lambda event: None)
    a, b, c = (probe_of(manager, x) for x in "abc")
    renamed = probe("a").model_copy(update={"name": "Renamed", "group": "Lights"})
    await manager.apply([renamed, probe("b", host="192.0.2.9"), probe("c", enabled=False), probe("d")])
    assert manager.get("a") is a and a.stopped == 0  # display-only change: kept running
    assert manager.get("b") is not b and b.stopped == 1 and probe_of(manager, "b").started == 1
    assert manager.get("c") is None and c.stopped == 1 and manager.health("c").status is Health.DISABLED
    assert probe_of(manager, "d").started == 1  # added after start_all: started at once
    await manager.apply([probe("c")])
    assert manager.get("a") is None and a.stopped == 1
    assert probe_of(manager, "c").started == 1
    assert set(manager.drivers()) == {"c"}
    await manager.stop_all()


async def test_a_failing_start_becomes_an_error(manager: DeviceManager) -> None:
    await manager.apply([probe("a", fail_start=True), probe("b")])
    await manager.start_all(sink=lambda event: None)
    assert manager.get("a") is None and manager.health("a").status is Health.ERROR
    assert "boom" in manager.errors()["a"]
    assert manager.health("b").status is Health.ONLINE
    await manager.stop_all()


async def test_restart(manager: DeviceManager, secrets_dir: SecretStore) -> None:
    await manager.apply([probe("a", secret="file:pw")])
    assert manager.health("a").status is Health.ERROR  # the secret is not there yet
    await manager.start_all(sink=lambda event: None)
    secrets_dir.write("pw", "now-it-is")
    await manager.restart(probe("a", secret="file:pw"))
    driver = probe_of(manager, "a")
    assert driver.started == 1 and driver.context.secret == "now-it-is"
    assert manager.health("a").status is Health.ONLINE and manager.errors() == {}
    await manager.restart(probe("a", enabled=False))
    assert manager.get("a") is None and driver.stopped == 1
    assert manager.health("a").status is Health.DISABLED
    await manager.stop_all()


# --------------------------------------------------------------------------- fan-in and siblings
async def test_health_events_reach_the_sink_first_then_siblings(manager: DeviceManager) -> None:
    order: list[str] = []
    await manager.apply([probe("a"), probe("b"), probe("c")])
    await manager.start_all(sink=lambda event: order.append(f"sink:{event.device_id}"))
    a, b, c = (probe_of(manager, x) for x in "abc")
    assert ("a", Health.ONLINE) in b.siblings and ("b", Health.ONLINE) in a.siblings
    b.siblings.clear()
    c.siblings.clear()
    order.clear()
    original = b.sibling_health_changed

    def tracking(device_id: str, health: DeviceHealth) -> None:
        order.append(f"sibling:{device_id}")
        original(device_id, health)

    b.sibling_health_changed = tracking  # type: ignore[method-assign]
    a.go(Health.OFFLINE)
    assert order == ["sink:a", "sibling:a"]
    assert b.siblings == [("a", Health.OFFLINE)] and c.siblings == [("a", Health.OFFLINE)]
    assert ("a", Health.OFFLINE) not in a.siblings  # never told about itself
    await manager.stop_all()


async def test_siblings_hear_about_removed_and_broken_devices(manager: DeviceManager) -> None:
    await manager.apply([probe("a"), probe("b")])
    await manager.start_all(sink=lambda event: None)
    b = probe_of(manager, "b")
    b.siblings.clear()
    await manager.apply([probe("a", enabled=False), probe("b")])
    assert b.siblings == [("a", Health.DISABLED)]
    b.siblings.clear()
    await manager.apply([probe("a", port=1), probe("b")])  # misconfigured
    assert b.siblings == [("a", Health.ERROR)]
    await manager.stop_all()


async def test_health_from_with_sim_drivers(manager: DeviceManager) -> None:
    devices = [
        Device(id="fb", name="fb", driver="sim"),
        Device(id="cmd", name="cmd", driver="sim", config={"health_from": "fb"}),
    ]
    await manager.apply(devices)
    await manager.start_all(sink=lambda event: None)
    assert manager.health("cmd").status is Health.ONLINE  # borrowed through health_of at start
    fb = manager.get("fb")
    assert isinstance(fb, SimDriver)
    fb.set_online(False)
    assert manager.health("cmd").status is Health.DEGRADED
    await manager.apply(devices[1:])  # the sibling disappears: its health is unknown now
    assert manager.health("cmd").status is Health.UNKNOWN
    await manager.stop_all()


async def test_a_raising_sink_or_sibling_never_breaks_the_fan_in(manager: DeviceManager) -> None:
    def bad_sink(event: DriverEvent) -> None:
        raise RuntimeError("sink")

    await manager.apply([probe("a"), probe("b")])
    await manager.start_all(sink=bad_sink)
    b = probe_of(manager, "b")

    def bad_sibling(device_id: str, health: DeviceHealth) -> None:
        raise RuntimeError("sibling")

    b.sibling_health_changed = bad_sibling  # type: ignore[method-assign]
    probe_of(manager, "a").go(Health.OFFLINE)  # logged, not raised
    assert manager.health("a").status is Health.OFFLINE
    await manager.stop_all()


# --------------------------------------------------------------------------- discover
async def test_discover(manager: DeviceManager) -> None:
    await manager.apply([probe("a"), Device(id="s", name="s", driver="sim")])
    with pytest.raises(KeyError):
        await manager.discover("ghost")
    with pytest.raises(NotSupported):
        await manager.discover("a")
    assert await manager.discover("s") == []


def test_secrets_are_never_logged_in_errors(manager: DeviceManager, secrets_dir: SecretStore) -> None:
    secrets_dir.write("pw", "value")
    with pytest.raises(BadDriverConfig) as info:
        manager.build(probe("a", secret="file:pw", host=["not", "a", "string"]))
    assert "value" not in str(info.value).replace("valid", "")


# --------------------------------------------------------------------------- recovery and isolation
class Tracked(Probe):
    """A probe that remembers every instance, keeps its own reference to the sink (like a driver task
    that outlives ``stop``), yields while stopping and can be told to fail its next start(s)."""

    kind: ClassVar[str] = "tracked"
    made: ClassVar[list[Tracked]] = []
    fail_starts: ClassVar[int] = 0

    def __init__(self, device_id: str, config: BaseModel, context: object = None) -> None:
        super().__init__(device_id, config, context)
        self.kept: Sink | None = None
        Tracked.made.append(self)

    async def start(self, sink: Sink) -> None:
        self.kept = sink
        await BaseDriver.start(self, sink)
        self._spawn(asyncio.Event().wait(), name="keepalive")  # a task that runs until stop()
        if Tracked.fail_starts > 0:
            Tracked.fail_starts -= 1
            raise OSError("address already in use")
        self.started += 1
        self._set_health(Health.ONLINE)

    async def stop(self) -> None:
        await asyncio.sleep(0)  # real drivers yield while they cancel tasks and close sockets
        await super().stop()

    @property
    def running(self) -> bool:
        return any(not t.done() for t in self._tasks)


@pytest.fixture
def tracked_manager(secrets_dir: SecretStore, fake_clock: FakeClock) -> DeviceManager:
    Tracked.made = []
    Tracked.fail_starts = 0
    return DeviceManager(DriverRegistry({"tracked": Tracked}), secrets_dir, fake_clock)


def tracked(device_id: str, **config: object) -> Device:
    return Device(id=device_id, name=device_id, driver="tracked", config=config)


async def test_apply_retries_a_device_whose_secret_was_missing(
    manager: DeviceManager, secrets_dir: SecretStore
) -> None:
    devices = [probe("a", secret="file:pw")]
    await manager.start_all(sink=lambda event: None)
    assert "a" in await manager.apply(devices)
    assert manager.health("a").status is Health.ERROR and "missing" in manager.health("a").detail
    secrets_dir.write("pw", "provisioned-later")
    assert await manager.apply(devices) == {}  # the same row: a reload recovers it
    assert probe_of(manager, "a").started == 1 and manager.health("a").status is Health.ONLINE
    await manager.stop_all()


async def test_apply_retries_a_device_whose_start_failed(tracked_manager: DeviceManager) -> None:
    Tracked.fail_starts = 1
    await tracked_manager.apply([tracked("a")])
    await tracked_manager.start_all(sink=lambda event: None)
    assert "address already in use" in tracked_manager.errors()["a"]
    [failed] = Tracked.made
    assert failed.stopped == 1 and not failed.running  # stopped: its tasks do not leak
    assert await tracked_manager.apply([tracked("a")]) == {}
    assert tracked_manager.health("a").status is Health.ONLINE and tracked_manager.get("a") is Tracked.made[1]
    await tracked_manager.stop_all()


async def test_only_the_current_driver_instance_reaches_the_sink(tracked_manager: DeviceManager) -> None:
    events: list[DriverEvent] = []
    await tracked_manager.apply([tracked("a")])
    await tracked_manager.start_all(sink=events.append)
    old = tracked_manager.get("a")
    assert isinstance(old, Tracked) and old.kept is not None
    await tracked_manager.apply([tracked("a", host="192.0.2.7")])  # config change: a new instance
    new = tracked_manager.get("a")
    assert new is not old and old.stopped == 1
    events.clear()
    old.kept(HealthEvent("a", DeviceHealth(Health.ONLINE)))  # a task that outlived stop()
    assert events == []
    assert isinstance(new, Tracked) and new.kept is not None
    new.kept(PointEvent("b", "/x", 1.0, True))  # an event for another device: dropped
    new.kept(PointEvent("a", "/x", 1.0, True))
    assert events == [PointEvent("a", "/x", 1.0, True)]
    await tracked_manager.stop_all()


async def test_overlapping_applies_never_leak_a_running_driver(tracked_manager: DeviceManager) -> None:
    await tracked_manager.apply([tracked("a")])
    await tracked_manager.start_all(sink=lambda event: None)
    await asyncio.gather(
        tracked_manager.apply([tracked("a", host="192.0.2.1", fail_start=False)]),
        tracked_manager.apply([tracked("a", host="192.0.2.2")]),
        tracked_manager.restart(tracked("a", host="192.0.2.3")),
    )
    current = tracked_manager.get("a")
    running = [d for d in Tracked.made if d.running]
    assert running == [current]  # every other instance was stopped
    await tracked_manager.stop_all()
    assert not any(d.running for d in Tracked.made)
