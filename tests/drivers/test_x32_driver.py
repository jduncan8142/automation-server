"""``x32.osc`` driver contract and robustness (architecture §5.1, §5.3, §12), against the UDP simulator.

Driver timers (keepalive, offline detection, lease watchdog, confirm delay, coalescing, GET timeouts)
run on a :class:`FakeClock`; only loopback socket I/O needs tiny real waits (:func:`until`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import socket
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Any

import pytest

from automation_server.clock import FakeClock
from automation_server.core.mapping import float32, x32_quantize, x32_step
from automation_server.drivers.base import (
    AddressKind,
    Capability,
    DeviceUnavailable,
    Driver,
    DriverConfigError,
    DriverContext,
    DriverEvent,
    EmptyConfig,
    Health,
    HealthEvent,
    InvalidAddress,
    PointEvent,
)
from automation_server.drivers.common.osc import encode
from automation_server.drivers.registry import load_registry
from automation_server.drivers.x32 import (
    ADDRESS_PATTERNS,
    X32_PORT,
    RecallFailed,
    X32Config,
    X32Driver,
    address_kind,
    level_from_native,
    level_to_native,
    mute_from_native,
    mute_to_native,
    parse_recall,
)
from automation_server.simulators.x32 import X32Simulator

LEVEL, MUTE, RECALL = AddressKind.LEVEL, AddressKind.MUTE, AddressKind.RECALL
LR = "/main/st/mix/fader"
LR_ON = "/main/st/mix/on"
ZERO_DB = x32_quantize(0.75)


# ---------------------------------------------------------------------- helpers
async def until(predicate: Callable[[], bool], within: float = 3.0) -> None:
    """Poll with tiny real sleeps so loopback datagrams get processed; fake time does not move."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.001)


async def settle(rounds: int = 8) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0.001)


async def advance(clock: FakeClock, seconds: float, *, step: float = 0.5) -> None:
    """Move fake time forward in steps, letting socket I/O settle after each step."""
    remaining = seconds
    while remaining > 1e-9:
        delta = min(step, remaining)
        await clock.advance(delta)
        remaining -= delta
        await settle(3)


@contextlib.asynccontextmanager
async def ticking(clock: FakeClock, *, step: float = 0.02) -> AsyncIterator[None]:
    """Run fake time ~20x faster than real time in the background (for packet-loss tests)."""

    async def tick() -> None:
        while True:
            await asyncio.sleep(0.001)
            await clock.advance(step)

    task = asyncio.create_task(tick())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def points(events: list[DriverEvent], address: str | None = None) -> list[PointEvent]:
    return [e for e in events if isinstance(e, PointEvent) and (address is None or e.address == address)]


def health_statuses(events: list[DriverEvent]) -> list[Health]:
    return [e.health.status for e in events if isinstance(e, HealthEvent)]


@pytest.fixture(autouse=True)
def _no_crashed_tasks(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    caplog.set_level(logging.WARNING)
    yield
    crashed = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not crashed, [r.getMessage() for r in crashed]


@pytest.fixture
async def sim(fake_clock: FakeClock) -> AsyncIterator[X32Simulator]:
    simulator = X32Simulator(clock=fake_clock, rng=random.Random(11))
    await simulator.start()
    yield simulator
    await simulator.stop()


MakeDriver = Callable[..., X32Driver]


@pytest.fixture
async def make_driver(fake_clock: FakeClock) -> AsyncIterator[MakeDriver]:
    drivers: list[X32Driver] = []

    def factory(host: str, port: int = X32_PORT, **overrides: Any) -> X32Driver:
        driver = X32Driver(
            "x32", X32Config(host=host, port=port, **overrides), DriverContext(clock=fake_clock)
        )
        drivers.append(driver)
        return driver

    yield factory
    for driver in drivers:
        await driver.stop()
        assert driver.stats.handler_errors == 0


async def online(
    make_driver: MakeDriver,
    sim: X32Simulator,
    events: list[DriverEvent],
    watch: Mapping[str, AddressKind] | None = None,
    **overrides: Any,
) -> X32Driver:
    """Start a driver against ``sim`` and wait until it is ONLINE and has reported its watched points."""
    driver = make_driver(*sim.address, **overrides)
    if watch:
        driver.watch(watch)
    await driver.start(events.append)
    await until(lambda: driver.health().status is Health.ONLINE)
    readable = [a for a in watch or () if address_kind(a) is not RECALL]
    await until(lambda: all(points(events, a) for a in readable))
    return driver


# ---------------------------------------------------------------------- pure / config
VALID = [
    *(
        (a, LEVEL)
        for a in ("/ch/01/mix/fader", "/ch/32/mix/fader", "/auxin/08/mix/fader", "/fxrtn/01/mix/fader")
    ),
    *((a, LEVEL) for a in ("/bus/16/mix/fader", "/mtx/06/mix/fader", LR, "/main/m/mix/fader")),
    ("/dca/1/fader", LEVEL),
    ("/dca/8/fader", LEVEL),
    *((a, MUTE) for a in ("/ch/10/mix/on", "/bus/01/mix/on", LR_ON, "/dca/3/on", "/config/mute/1")),
    ("/config/mute/6", MUTE),
    *((a, RECALL) for a in ("scene:0", "scene:7", "scene:99", "snippet:0", "snippet:42")),
]
INVALID = [
    ("/ch/00/mix/fader", LEVEL),
    ("/ch/33/mix/fader", LEVEL),
    ("/ch/1/mix/fader", LEVEL),
    ("/ch/1٣/mix/fader", LEVEL),  # a non-ASCII digit
    ("/ch/01/mix/fader\n", LEVEL),
    ("/ch/01/mix/fader ", LEVEL),
    ("/ch/01/mix/01/level", LEVEL),  # sends are not allowed
    ("/bus/17/mix/fader", LEVEL),
    ("/mtx/07/mix/fader", LEVEL),
    ("/auxin/09/mix/fader", LEVEL),
    ("/dca/0/fader", LEVEL),
    ("/dca/9/fader", LEVEL),
    ("/dca/1/mix/fader", LEVEL),
    (LR_ON, LEVEL),
    (LR, MUTE),
    ("/config/mute/0", MUTE),
    ("/config/mute/7", MUTE),
    ("/xremote", MUTE),
    ("", LEVEL),
    ("/-action/initall", RECALL),
    ("/-action/goscene", RECALL),
    ("/load", RECALL),
    ("scene:100", RECALL),
    ("scene:-1", RECALL),
    ("scene:", RECALL),
    ("scene:5 ", RECALL),
    ("scene:٣", RECALL),
    ("scene:05", RECALL),  # one address per slot: no leading zeros
    ("snippet:00", RECALL),
    ("cue:1", RECALL),
    ("scene:1", LEVEL),
]


@pytest.mark.parametrize(("address", "kind"), VALID)
def test_allowlist_accepts(address: str, kind: AddressKind) -> None:
    driver = X32Driver("x32", X32Config(host="192.0.2.1"))  # no event loop needed
    driver.check_address(address, kind)
    assert address_kind(address) is kind


@pytest.mark.parametrize(("address", "kind"), INVALID)
def test_allowlist_rejects(address: str, kind: AddressKind) -> None:
    driver = X32Driver("x32", X32Config(host="192.0.2.1"))
    with pytest.raises(InvalidAddress):
        driver.check_address(address, kind)


def test_patterns_are_ascii_fullmatch() -> None:
    for patterns in ADDRESS_PATTERNS.values():
        for pattern in patterns:
            assert pattern.flags & 256  # re.ASCII


def test_config_defaults_capabilities_and_registry() -> None:
    cfg = X32Config(host="10.0.0.5")
    assert (cfg.port, cfg.connected_socket, cfg.confirm_delay_s) == (10023, True, 0.25)
    assert (cfg.keepalive_s, cfg.offline_after_s, cfg.lease_check_s, cfg.poll_s) == (2.0, 6.0, 30.0, 2.0)
    assert (cfg.query_timeout_s, cfg.query_retries, cfg.max_in_flight) == (0.3, 3, 20)
    assert (cfg.load_timeout_s, cfg.load_resend, cfg.recall_settle_s) == (1.0, True, 0.3)
    for bad in ({"host": "http://x"}, {"host": "a b"}, {"host": ""}, {"host": "x", "port": 0}):
        with pytest.raises(ValueError):
            X32Config(**bad)
    with pytest.raises(ValueError):
        X32Config(host="x", keepalive_s=6.0, offline_after_s=6.0)
    with pytest.raises(ValueError):
        X32Config(host="x", bogus=1)
    driver = X32Driver("x32", cfg)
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
    assert driver.health().status is Health.UNKNOWN
    assert load_registry().get("x32.osc") is X32Driver
    with pytest.raises(DriverConfigError):
        X32Driver("x32", EmptyConfig())


@pytest.mark.parametrize(
    "host",
    ["a" * 64 + ".lan", "a..b", "-console", "console-", "mischpult.kirche-ä", "10.0.0.1%eth0", "::1%a/b"],
)
def test_config_rejects_unusable_hosts(host: str) -> None:
    with pytest.raises(ValueError):
        X32Config(host=host)


@pytest.mark.parametrize("host", ["console.lan", "console.lan.", "x32_1", "192.0.2.1", "::1", "fe80::1%eth0"])
def test_config_accepts_ip_literals_and_host_names(host: str) -> None:
    assert X32Config(host=host).host == host


@pytest.mark.parametrize(
    "field",
    [
        {"keepalive_s": 0.001},
        {"poll_s": 0.001},
        {"lease_check_s": 1.0},
        {"query_timeout_s": 0.001},
        {"fader_hz": 0.5},
        {"keepalive_s": 2.0, "offline_after_s": 3.0},
    ],
)
def test_config_timing_floors_protect_the_console(field: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        X32Config(host="x", **field)


def test_level_and_mute_helpers() -> None:
    assert level_to_native(0.5) == 512 / 1023
    assert level_to_native(0.75) == 767 / 1023
    assert level_to_native(1.7) == 1.0 and level_to_native(-0.2) == 0.0 and level_to_native(1) == 1.0
    assert address_kind(123) is None  # type: ignore[arg-type]
    for bad in (math.nan, math.inf, -math.inf, True, 10**400, "0.5", None):
        with pytest.raises(ValueError):
            level_to_native(bad)  # type: ignore[arg-type]
    assert level_from_native(float32(512 / 1023)) == 512 / 1023  # float32 noise is snapped away
    assert level_from_native(0.5) == 512 / 1023
    # …/mix/on and /dca/N/on: 1 = ON (unmuted); /config/mute/N: 1 = muting
    assert (mute_to_native(LR_ON, True), mute_to_native(LR_ON, False)) == (0, 1)
    assert (mute_to_native("/dca/4/on", True), mute_to_native("/config/mute/2", True)) == (0, 1)
    assert mute_from_native("/ch/05/mix/on", 0) is True and mute_from_native("/ch/05/mix/on", 1) is False
    assert mute_from_native("/config/mute/2", 1) is True and mute_from_native("/config/mute/2", 0) is False
    assert parse_recall("scene:5") == ("scene", 5) and parse_recall("snippet:99") == ("snippet", 99)
    with pytest.raises(InvalidAddress):
        parse_recall("/-action/goscene")


# ---------------------------------------------------------------------- robustness: start-up
@pytest.mark.parametrize("connected", [True, False])
async def test_start_returns_at_once_against_an_unroutable_host(
    make_driver: MakeDriver, fake_clock: FakeClock, connected: bool
) -> None:
    events: list[DriverEvent] = []
    driver = make_driver("192.0.2.1", connected_socket=connected)  # TEST-NET-1: nothing answers
    started = time.perf_counter()
    await driver.start(events.append)
    assert time.perf_counter() - started < 0.05
    assert driver.health().status is Health.UNKNOWN
    await advance(fake_clock, 5.5)
    assert driver.health().status is not Health.ONLINE
    await advance(fake_clock, 1.0)
    assert driver.health().status is Health.OFFLINE
    with pytest.raises(DeviceUnavailable):
        await driver.set_level(LR, 0.5)
    with pytest.raises(DeviceUnavailable):
        await driver.recall("scene:1")
    with pytest.raises(DeviceUnavailable):
        await driver.discover()


async def test_hostname_is_resolved_in_the_background(
    make_driver: MakeDriver, sim: X32Simulator, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    gate = asyncio.Event()

    async def slow_getaddrinfo(host: str, port: int, **_: Any) -> list[Any]:
        await gate.wait()  # a slow DNS server
        return [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("127.0.0.1", port))]

    monkeypatch.setattr(loop, "getaddrinfo", slow_getaddrinfo)
    events: list[DriverEvent] = []
    driver = make_driver("console.lan", sim.port)
    started = time.perf_counter()
    await driver.start(events.append)
    assert time.perf_counter() - started < 0.05
    await settle()
    assert driver.local_address is None
    gate.set()
    await until(lambda: driver.health().status is Health.ONLINE)


async def test_resolution_failure_reports_offline(
    make_driver: MakeDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_getaddrinfo(host: str, port: int, **_: Any) -> list[Any]:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", failing_getaddrinfo)
    driver = make_driver("missing.lan")
    await driver.start(lambda _e: None)
    await until(lambda: driver.health().status is Health.OFFLINE)
    assert "cannot open" in driver.health().detail


# ---------------------------------------------------------------------- contract: GET / SET
async def test_get_set_and_confirm_without_echo(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL, LR_ON: MUTE})
    assert driver.health().detail == "X32 X32-SIM 4.06"
    assert points(events, LR) == [PointEvent("x32", LR, ZERO_DB, True)]
    assert points(events, LR_ON) == [PointEvent("x32", LR_ON, False, True)]
    gets_before = sim.count(LR, with_args=False)
    events.clear()

    await driver.set_level(LR, 0.5)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    assert ("/main/st/mix/fader", (float32(512 / 1023),)) in sim.received  # on-grid, always ,f
    await fake_clock.advance(0.24)
    await settle()
    assert not points(events), "the console does not echo our own SET, and nothing is assumed"
    assert sim.count(LR, with_args=False) == gets_before
    await fake_clock.advance(0.02)  # 250 ms after the send: the confirming GET
    await until(lambda: bool(points(events, LR)))
    assert sim.count(LR, with_args=False) == gets_before + 1
    assert points(events, LR) == [PointEvent("x32", LR, 512 / 1023, True)]

    await driver.set_mute(LR_ON, True)
    await until(lambda: sim.state[LR_ON] == 0)
    await fake_clock.advance(0.25)
    await until(lambda: bool(points(events, LR_ON)))
    assert points(events, LR_ON) == [PointEvent("x32", LR_ON, True, True)]


async def test_drag_is_coalesced_and_confirmed_after_the_trailing_send(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    for i in range(100):  # a finger drag: 100 moves before the loop even runs
        await driver.set_level(LR, i / 99)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    await settle()
    assert sim.count(LR, with_args=True) == 1 and sim.state[LR] == 0.0  # leading edge
    await fake_clock.advance(1 / 30)
    await until(lambda: sim.count(LR, with_args=True) == 2)
    assert sim.state[LR] == 1.0  # trailing edge carries the final value
    gets = sim.count(LR, with_args=False)
    await fake_clock.advance(0.2)
    await settle()
    assert sim.count(LR, with_args=False) == gets, "confirm waits 250 ms after the *trailing* send"
    await fake_clock.advance(0.06)
    await until(lambda: bool(points(events, LR)))
    assert [e.value for e in points(events, LR)] == [1.0]


async def test_lost_write_is_resent_after_a_confirm_mismatch(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    await driver.set_level(LR, 0.25)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    sim.state[LR] = ZERO_DB  # as if the SET had been lost on the wire
    await fake_clock.advance(0.25)
    await until(lambda: sim.count(LR, with_args=True) == 2)  # re-sent
    assert not points(events, LR)
    await fake_clock.advance(0.25)
    await until(lambda: bool(points(events, LR)))
    assert points(events, LR) == [PointEvent("x32", LR, x32_quantize(0.25), True)]


async def test_console_value_wins_when_write_retries_are_exhausted(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL}, write_retries=0)
    events.clear()
    await driver.set_level(LR, 0.25)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    sim.state[LR] = ZERO_DB
    await fake_clock.advance(0.25)
    await until(lambda: bool(points(events, LR)))
    assert points(events, LR) == [PointEvent("x32", LR, ZERO_DB, True)]  # the device's truth
    assert sim.count(LR, with_args=True) == 1


async def test_desk_push_during_our_write_wins(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    await driver.set_level(LR, 0.25)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    sim.set_external(LR, 0.6)  # someone at the desk, before our confirm
    await until(lambda: bool(points(events, LR)))
    await fake_clock.advance(0.25)
    await until(lambda: len(points(events, LR)) == 2)
    assert {e.value for e in points(events, LR)} == {x32_quantize(0.6)}
    assert sim.count(LR, with_args=True) == 1, "no re-send fighting the desk (last writer wins)"


async def test_float32_values_compare_by_step(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    target = driver.local_address
    assert target is not None
    events.clear()
    sim.set_external(LR, 0.5)
    await until(lambda: bool(points(events, LR)))
    assert points(events, LR) == [PointEvent("x32", LR, 512 / 1023, True)]
    for same_step in (0.5, float32(512 / 1023), 512 / 1023 + 0.0001):  # different bits, step 512
        sim.send_raw(encode(LR, same_step), target)
    await settle()
    assert len(points(events, LR)) == 1, "float32/double noise must not produce change events"
    await advance(fake_clock, 31.0, step=1.0)  # the lease watchdog re-reads the float32 value
    assert len(points(events, LR)) == 1 and driver.health().status is Health.ONLINE
    sim.send_raw(encode(LR, float32(513 / 1023)), target)  # one real step
    await until(lambda: len(points(events, LR)) == 2)
    assert points(events, LR)[-1].value == 513 / 1023


async def test_mute_polarity_by_address(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    mutes = ("/ch/01/mix/on", "/dca/2/on", "/config/mute/3")
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, dict.fromkeys(mutes, MUTE))
    assert [points(events, a)[0].value for a in mutes] == [False, False, False]
    events.clear()
    for address in mutes:
        await driver.set_mute(address, True)
    await until(lambda: [sim.state[a] for a in mutes] == [0, 0, 1])
    await fake_clock.advance(0.25)
    await until(lambda: all(points(events, a) for a in mutes))
    assert [points(events, a)[0].value for a in mutes] == [True, True, True]
    events.clear()
    sim.set_external("/ch/01/mix/on", 1)  # the desk unmutes the channel …
    sim.set_external("/config/mute/3", 0)  # … and releases the mute group
    await until(lambda: len(points(events)) == 2)
    assert {(e.address, e.value) for e in points(events)} == {
        ("/ch/01/mix/on", False),
        ("/config/mute/3", False),
    }


async def test_read_returns_the_event_without_emitting(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)
    sim.state[LR] = x32_quantize(0.3)
    sim.state["/config/mute/2"] = 1
    assert await driver.read(LR) == PointEvent("x32", LR, x32_quantize(0.3), True)
    assert await driver.read("/config/mute/2") == PointEvent("x32", "/config/mute/2", True, True)
    assert await driver.read("scene:3") is None  # the console cannot report a recalled scene
    with pytest.raises(InvalidAddress):
        await driver.read("/ch/01/eq/1/g")
    with pytest.raises(InvalidAddress):
        await driver.read(123)  # type: ignore[arg-type]
    assert not points(events)
    await sim.stop()
    pending = asyncio.create_task(driver.read(LR))
    await advance(fake_clock, 1.0, step=0.1)  # 3 x 300 ms without an answer
    assert await pending is None


async def test_watch_reads_newly_watched_points(make_driver: MakeDriver, sim: X32Simulator) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)
    assert not points(events)
    driver.watch({LR: LEVEL, "scene:1": RECALL})
    await until(lambda: bool(points(events, LR)))
    driver.watch({LR: LEVEL, LR_ON: MUTE})
    await until(lambda: bool(points(events, LR_ON)))
    await settle()
    assert len(points(events, LR)) == 1 and not points(events, "scene:1")


# ---------------------------------------------------------------------- contract: /xremote
async def test_xremote_lease_is_renewed_and_reacquired(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    for k in range(1, 8):  # 35 s: far past the 10 s TTL of a single /xremote
        await advance(fake_clock, 5.0, step=1.0)
        assert driver.local_address in sim.subscribers()
        sim.set_external(LR, k / 10)
        await until(lambda k=k: points(events, LR)[-1].value == x32_quantize(k / 10))
    sim.clients.clear()  # the lease is gone (expired, or the console rebooted)
    sim.set_external(LR, 0.95)
    await settle()
    assert points(events, LR)[-1].value == x32_quantize(0.7), "no lease, no push"
    await advance(fake_clock, 2.0)  # the next keepalive renews it
    assert driver.local_address in sim.subscribers()
    sim.set_external(LR, 0.15)
    await until(lambda: points(events, LR)[-1].value == x32_quantize(0.15))
    assert health_statuses(events) == [Health.ONLINE]


async def test_offline_after_six_seconds_of_silence(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    await sim.stop()
    await advance(fake_clock, 5.8, step=0.2)
    assert driver.health().status is Health.ONLINE
    await advance(fake_clock, 0.4, step=0.1)
    assert driver.health().status is Health.OFFLINE
    assert "no reply" in driver.health().detail
    assert health_statuses(events) == [Health.ONLINE, Health.OFFLINE]
    with pytest.raises(DeviceUnavailable):
        await driver.set_level(LR, 0.1)


async def test_recovery_resubscribes_and_resyncs_watched_points(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL, LR_ON: MUTE, "/dca/1/fader": LEVEL})
    await sim.stop()
    await advance(fake_clock, 6.5)
    assert driver.health().status is Health.OFFLINE
    sim.state[LR] = x32_quantize(0.2)  # changed at the desk while we could not hear it
    sim.state[LR_ON] = 0
    xremotes = sim.count("/xremote")
    events.clear()
    await sim.start()  # the console is back (same port)
    await advance(fake_clock, 2.0)  # the next keepalive's /xinfo is answered
    await until(lambda: driver.health().status is Health.ONLINE and len(points(events)) == 2)
    assert {(e.address, e.value) for e in points(events)} == {(LR, x32_quantize(0.2)), (LR_ON, True)}
    assert sim.count("/xremote") >= xremotes + 2, "keepalive plus an immediate re-subscribe on recovery"
    assert driver.local_address in sim.subscribers()
    assert health_statuses(events) == [Health.ONLINE]


async def test_lease_watchdog_degrades_and_polls_until_pushes_resume(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, xremote_slots=0)  # four other clients hold every slot
    await sim.start()
    try:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {LR: LEVEL})
        sim.set_external(LR, 0.25)  # nobody subscribed: no push reaches us
        await advance(fake_clock, 29.0, step=1.0)
        assert driver.health().status is Health.ONLINE and len(points(events, LR)) == 1
        await advance(fake_clock, 1.5)  # the 30 s watchdog re-reads and sees the change
        await until(lambda: driver.health().status is Health.DEGRADED)
        assert driver.degraded and "no live updates" in driver.health().detail
        assert points(events, LR)[-1].value == x32_quantize(0.25)
        sim.set_external(LR, 0.5)
        await advance(fake_clock, 2.0)  # polled every 2 s while degraded
        await until(lambda: points(events, LR)[-1].value == x32_quantize(0.5))
        assert driver.health().status is Health.DEGRADED
        sim.xremote_slots = 4  # a slot frees up; the next /xremote takes it
        await advance(fake_clock, 2.0)
        assert driver.local_address in sim.subscribers()
        await settle()  # the poll that ran with the keepalive has been answered
        sim.set_external(LR, 0.6)
        await until(lambda: driver.health().status is Health.ONLINE)
        assert points(events, LR)[-1].value == x32_quantize(0.6)
        assert health_statuses(events) == [Health.ONLINE, Health.DEGRADED, Health.ONLINE]
    finally:
        await sim.stop()


# ---------------------------------------------------------------------- contract: recall
async def test_recall_loads_resyncs_and_reports(make_driver: MakeDriver, fake_clock: FakeClock) -> None:
    sim = X32Simulator(clock=fake_clock, scenes={5: {LR: 0.25}, 6: {}}, snippets={2: {}})
    await sim.start()
    try:
        events: list[DriverEvent] = []
        watch = {LR: LEVEL, "scene:5": RECALL, "scene:6": RECALL}
        driver = await online(make_driver, sim, events, watch)
        events.clear()
        await driver.recall("scene:5", group=["scene:5", "scene:6"])
        assert ("/load", ("scene", 5)) in sim.received
        await settle()
        assert not points(events), "nothing is read before the load has had time to settle"
        await advance(fake_clock, 0.3, step=0.1)
        await until(lambda: bool(points(events, "scene:5")))
        order = [e.address for e in points(events)]
        assert order.index(LR) < order.index("scene:5"), "the resync comes before the recall report"
        assert points(events, LR)[-1].value == x32_quantize(0.25)
        assert points(events, "scene:5") == [PointEvent("x32", "scene:5", True, True)]
        assert points(events, "scene:6") == [PointEvent("x32", "scene:6", False, True)]
        events.clear()
        await driver.recall("scene:6")
        await advance(fake_clock, 0.3, step=0.1)
        await until(lambda: bool(points(events, "scene:6")))
        assert points(events, "scene:5")[-1].value is False and points(events, "scene:6")[-1].value is True
        await driver.recall("snippet:2")
        await advance(fake_clock, 0.3, step=0.1)
        await until(lambda: bool(points(events, "snippet:2")))
        assert points(events, "scene:6")[-1].value is True, "a snippet does not deactivate the scene"
        with pytest.raises(RecallFailed):
            await driver.recall("scene:7")  # empty slot: the console answers 0
        with pytest.raises(RecallFailed):
            await driver.recall("snippet:9")
        assert issubclass(RecallFailed, DeviceUnavailable)
        assert not [a for a, _ in sim.received if a.startswith("/-action")], "dangerous /-action/* never sent"
    finally:
        await sim.stop()


async def test_commands_enforce_the_allowlist(make_driver: MakeDriver, sim: X32Simulator) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)
    with pytest.raises(InvalidAddress):
        await driver.set_level("/-action/initall", 0.5)
    with pytest.raises(InvalidAddress):
        await driver.set_level(LR_ON, 0.5)
    with pytest.raises(InvalidAddress):
        await driver.set_mute(LR, True)
    with pytest.raises(InvalidAddress):
        await driver.recall("/-action/goscene")
    with pytest.raises(ValueError):
        await driver.set_level(LR, math.nan)
    for address, args in (
        ("/-action/initall", ()),
        ("/-action/goscene", (1,)),
        (LR, (1,)),  # ,i to a fader
        (LR_ON, (2,)),
        ("/ch/01/config/name", ("x",)),  # names are only ever read
        ("/load", ("libchan", 1)),
        ("/load", ("scene", 100)),
        ("/node", ("ch/01",)),
    ):
        with pytest.raises(InvalidAddress):
            driver._send(address, *args)
    await settle()
    assert not [a for a, _ in sim.received if a.startswith("/-action") or a == "/node"]


async def test_discover_lists_allowlisted_points_with_console_names(
    make_driver: MakeDriver, sim: X32Simulator
) -> None:
    sim.state["/dca/1/config/name"] = "MICS"
    sim.state["/ch/03/config/name"] = "Presenter\x07"  # a control character from the network
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)
    found = await driver.discover()
    by_key = {(p.address, p.kind): p for p in found}
    assert len(found) == (32 + 8 + 8 + 16 + 6 + 2 + 8) * 2 + 6
    assert (
        by_key[("/dca/1/fader", LEVEL)].label == "DCA 1 (MICS)"
        and by_key[("/dca/1/fader", LEVEL)].group == "DCAs"
    )
    assert by_key[("/dca/1/on", MUTE)].label == "DCA 1 (MICS)"
    assert by_key[("/ch/03/mix/fader", LEVEL)].label == "Ch 03 (Presenter)"
    assert by_key[("/ch/04/mix/on", MUTE)].label == "Ch 04"
    assert by_key[("/config/mute/6", MUTE)].label == "Mute group 6"
    assert by_key[(LR, LEVEL)].label == "Main LR"
    for point in found:
        driver.check_address(point.address, point.kind)
    assert not [a for a, args in sim.received if a.endswith("/config/name") and args]


# ---------------------------------------------------------------------- robustness
async def test_tolerates_30_percent_packet_loss_with_tuned_retries(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    """Reads and writes converge at 30% loss when retries are raised (the defaults cover liveness:
    see :func:`test_default_config_stays_online_at_30_percent_loss`)."""
    sim = X32Simulator(clock=fake_clock, loss=0.3, rng=random.Random(1234))
    await sim.start()
    events: list[DriverEvent] = []
    driver = make_driver(*sim.address, query_retries=10, write_retries=6, offline_after_s=60.0)
    try:
        await driver.start(events.append)
        async with ticking(fake_clock):
            await until(lambda: driver.health().status is Health.ONLINE, within=10)
            replies = [await driver.read(f"/ch/{n:02d}/mix/fader") for n in range(1, 21)]
            assert sum(r is not None for r in replies) >= 18
            targets = {f"/ch/{n:02d}/mix/fader": n / 10 for n in range(1, 6)}
            for address, value in targets.items():
                await driver.set_level(address, value)

            def converged() -> int:
                return sum(x32_step(sim.state[a]) == x32_step(v) for a, v in targets.items())

            def confirmed() -> int:
                return sum(
                    any(e.value == x32_quantize(v) for e in points(events, a)) for a, v in targets.items()
                )

            with contextlib.suppress(AssertionError):
                await until(lambda: converged() == len(targets) and confirmed() == len(targets), within=4)
            # Loss is random: allow one unlucky address out of five, never more.
            assert converged() >= len(targets) - 1 and confirmed() >= len(targets) - 1
    finally:
        await driver.stop()
        await sim.stop()


async def test_fallback_socket_drops_foreign_source_ips(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    try:
        foreign = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        foreign.bind(("127.0.0.2", 0))  # another host on the LAN (any 127/8 address works on Linux)
    except OSError:
        pytest.skip("cannot bind 127.0.0.2 on this platform")
    with foreign:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {LR: LEVEL}, connected_socket=False)
        local = driver.local_address
        assert local is not None and local[0] == "127.0.0.1"
        foreign.sendto(encode(LR, 1.0), local)
        foreign.sendto(encode("/xinfo", "10.0.0.66", "EVIL", "X32", "9.99"), local)
        await until(lambda: driver.stats.dropped_foreign == 2)
        assert all(e.value != 1.0 for e in points(events, LR))
        assert driver.console_info.get("name") == "X32-SIM"
        sim.set_external(LR, 0.25)  # the console itself is heard
        await until(lambda: points(events, LR)[-1].value == x32_quantize(0.25))
        await fake_clock.advance(1.0)  # past the per-address push rate limit
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as same_ip:
            # Same IP, another port: accepted (the console's replies may not come from 10023).
            same_ip.bind(("127.0.0.1", 0))
            same_ip.sendto(encode(LR, 0.5), local)
            await until(lambda: points(events, LR)[-1].value == 512 / 1023)


async def test_connected_socket_ignores_other_sources(make_driver: MakeDriver, sim: X32Simulator) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    local = driver.local_address
    assert local is not None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("127.0.0.1", 0))
        other.sendto(encode(LR, 1.0), local)
        await settle()
    assert all(e.value != 1.0 for e in points(events, LR)), "the kernel filters a connected UDP socket"
    assert driver.stats.malformed == 0 and driver.stats.dropped_foreign == 0


async def test_garbage_datagrams_are_survived(make_driver: MakeDriver, sim: X32Simulator) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL, LR_ON: MUTE})
    target = driver.local_address
    assert target is not None
    rng = random.Random(99)
    valid = encode(LR, 0.3)
    nan_fader = encode(LR, 0.0)[:-4] + b"\x7f\xc0\x00\x00"
    garbage: list[bytes] = [
        b"",
        b"\x00",
        b"/",
        b"#bundle\x00" + bytes(16),
        b"node\x00\x00\x00\x00",
        valid + b"\x00\x00\x00\x00",
        nan_fader,
        encode(LR, "loud"),
        encode(LR, 1),
        encode(LR),
        encode(LR, 0.1, 0.2),
        encode(LR_ON, 0.0),
        encode(LR_ON, 2),
        encode("/load"),
        encode("/load", 5),
        encode("/xinfo", 1, 2),
        encode("/node"),
        encode("/node", 3),
        *(valid[:n] for n in range(len(valid))),
        *(rng.randbytes(rng.randint(1, 96)) for _ in range(400)),
    ]
    for data in garbage:
        driver._on_datagram(data, sim.address)
    for data in garbage[:60]:
        sim.send_raw(data, target)  # and over the real socket
    await settle()
    assert driver.stats.handler_errors == 0
    assert driver.stats.malformed >= 30
    assert driver.health().status is Health.ONLINE
    for event in points(events):
        assert isinstance(event.value, bool) if event.address == LR_ON else isinstance(event.value, float)
    assert {e.value for e in points(events, LR)} == {ZERO_DB}
    sim.set_external(LR, 0.4)  # still working
    await until(lambda: points(events, LR)[-1].value == x32_quantize(0.4))


async def test_stop_flushes_the_final_level_and_restart_works(
    make_driver: MakeDriver, sim: X32Simulator
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)
    await driver.set_level(LR, 0.1)
    await driver.set_level(LR, 0.9)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    await driver.stop()
    await until(lambda: x32_step(sim.state[LR]) == x32_step(0.9))  # the final value always goes out
    assert driver.local_address is None
    with pytest.raises(DeviceUnavailable):
        await driver.set_level(LR, 0.2)
    await driver.start(events.append)
    await until(lambda: driver.local_address is not None)
    await driver.set_mute(LR_ON, True)
    await until(lambda: sim.state[LR_ON] == 0)


# ---------------------------------------------------------------------- last writer wins (gate findings)
async def test_recall_inside_the_confirm_window_keeps_the_scene_value(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, scenes={5: {LR: 0.5}})
    await sim.start()
    try:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {LR: LEVEL})
        events.clear()
        await driver.set_level(LR, 0.25)
        await until(lambda: sim.count(LR, with_args=True) == 1)
        await fake_clock.advance(0.1)
        await driver.recall("scene:5")  # 100 ms later: the scene sets LR to step 512
        assert x32_step(sim.state[LR]) == 512
        await advance(fake_clock, 2.0, step=0.05)  # confirm GET, recall re-reads, second re-read
        assert x32_step(sim.state[LR]) == 512, "the scene's fader value survives"
        assert sim.count(LR, with_args=True) == 1, "our older write is never re-sent over the recall"
        assert points(events, LR)[-1].value == 512 / 1023
    finally:
        await sim.stop()


async def test_desk_push_while_the_confirm_get_is_outstanding_wins(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    await driver.set_level(LR, 0.25)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    sim.drop_replies_for.add(LR)  # the confirm GET's reply is lost on the wire
    gets = sim.count(LR, with_args=False)
    await fake_clock.advance(0.25)
    await until(lambda: sim.count(LR, with_args=False) == gets + 1)
    sim.set_external(LR, 0.6)  # the desk moves the fader while our GET is unanswered
    await until(lambda: bool(points(events, LR)))
    sim.drop_replies_for.clear()
    await advance(fake_clock, 1.5, step=0.05)
    assert x32_step(sim.state[LR]) == x32_step(0.6)
    assert sim.count(LR, with_args=True) == 1, "never re-sent over the desk (last writer wins)"
    assert {e.value for e in points(events, LR)} == {x32_quantize(0.6)}


async def test_desk_mute_change_during_our_write_wins(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR_ON: MUTE})
    events.clear()
    await driver.set_mute(LR_ON, True)  # sends 0 (…/mix/on)
    await until(lambda: sim.state[LR_ON] == 0)
    sim.set_external(LR_ON, 1)  # the engineer unmutes at the desk before our confirm
    await until(lambda: bool(points(events, LR_ON)))
    await advance(fake_clock, 1.0, step=0.05)
    assert sim.state[LR_ON] == 1 and sim.count(LR_ON, with_args=True) == 1
    assert [e.value for e in points(events, LR_ON)] == [False, False]  # the push, then the confirm


async def test_a_third_value_at_confirm_time_is_adopted(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    await driver.set_level(LR, 0.25)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    sim.state[LR] = x32_quantize(0.9)  # someone else's change whose push never reached us
    await advance(fake_clock, 1.0, step=0.05)
    assert sim.count(LR, with_args=True) == 1, "neither our value nor the old one: another writer"
    assert points(events, LR) == [PointEvent("x32", LR, x32_quantize(0.9), True)]


async def test_lost_trailing_set_of_a_drag_is_resent(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    for i in range(100):
        await driver.set_level(LR, i / 99)
    await until(lambda: sim.count(LR, with_args=True) == 1)  # leading edge: 0.0
    await fake_clock.advance(1 / 30)
    await until(lambda: sim.count(LR, with_args=True) == 2)  # trailing edge: 1.0
    sim.state[LR] = 0.0  # the trailing SET was lost: the console still holds our own leading value
    await fake_clock.advance(0.25)
    await until(lambda: sim.count(LR, with_args=True) == 3)
    assert sim.state[LR] == 1.0
    await advance(fake_clock, 0.5, step=0.05)
    assert points(events, LR) == [PointEvent("x32", LR, 1.0, True)]


async def test_unknown_previous_value_is_never_resent(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)  # LR is not watched: its value is unknown
    await driver.set_level(LR, 0.25)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    sim.state[LR] = ZERO_DB
    await advance(fake_clock, 1.0, step=0.05)
    assert sim.count(LR, with_args=True) == 1, "a lost SET cannot be told from another writer"


# ---------------------------------------------------------------------- recall (gate findings)
@pytest.mark.parametrize("valid_first", [True, False])
async def test_concurrent_recalls_are_serialized(
    make_driver: MakeDriver, fake_clock: FakeClock, valid_first: bool
) -> None:
    sim = X32Simulator(clock=fake_clock, scenes={5: {LR: 0.25}})  # scene 6 is empty
    await sim.start()
    try:
        events: list[DriverEvent] = []
        watch = {LR: LEVEL, "scene:5": RECALL, "scene:6": RECALL}
        driver = await online(make_driver, sim, events, watch)
        events.clear()
        calls = [driver.recall("scene:5"), driver.recall("scene:6")]
        if not valid_first:
            calls.reverse()
        async with asyncio.timeout(5):  # a shared reply would leave one call waiting forever
            results = await asyncio.gather(*calls, return_exceptions=True)
        if not valid_first:
            results.reverse()
        assert results[0] is None and isinstance(results[1], RecallFailed)
        await advance(fake_clock, 1.5, step=0.1)
        assert [e.value for e in points(events, "scene:5")] == [True]
        assert not points(events, "scene:6"), "the empty slot is never shown as active"
    finally:
        await sim.stop()


async def test_superseded_recall_does_not_report_itself_active(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, scenes={5: {}, 6: {}})
    await sim.start()
    try:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {"scene:5": RECALL, "scene:6": RECALL})
        await driver.recall("scene:5")
        await driver.recall("scene:6")  # within scene 5's settle time
        await advance(fake_clock, 1.5, step=0.1)
        assert [(e.address, e.value) for e in points(events)] == [("scene:6", True)]
    finally:
        await sim.stop()


async def test_unanswered_load_is_resent_once_and_still_resyncs(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, scenes={5: {LR: 0.25}}, drop_replies_for={"/load"})
    await sim.start()
    try:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {LR: LEVEL})
        task = asyncio.create_task(driver.recall("scene:5"))
        await until(lambda: sim.count("/load") == 1)
        await advance(fake_clock, 0.9, step=0.1)
        assert sim.count("/load") == 1, "a slow status is waited for (1 s), not re-sent at 300 ms"
        await advance(fake_clock, 0.2, step=0.1)
        await until(lambda: sim.count("/load") == 2)
        await advance(fake_clock, 1.0, step=0.1)
        with pytest.raises(DeviceUnavailable, match="may still have loaded") as caught:
            await task
        assert type(caught.value) is DeviceUnavailable
        assert sim.count("/load") == 2
        await advance(fake_clock, 0.4, step=0.1)  # the load may have happened: re-read anyway
        await until(lambda: points(events, LR)[-1].value == x32_quantize(0.25))
        await advance(fake_clock, 31.0, step=1.0)
        assert driver.health().status is Health.ONLINE
    finally:
        await sim.stop()


# ---------------------------------------------------------------------- lease watchdog (gate findings)
async def test_unanswered_confirm_does_not_look_like_a_missed_push(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    await driver.set_level(LR, 0.25)
    await until(lambda: sim.count(LR, with_args=True) == 1)
    gets = sim.count(LR, with_args=False)
    sim.drop_replies_for.add(LR)  # every confirm GET goes unanswered; the SET itself landed
    await advance(fake_clock, 1.5, step=0.1)
    assert sim.count(LR, with_args=False) == gets + 3 and not points(events, LR)
    sim.drop_replies_for.clear()
    await advance(fake_clock, 30.0, step=1.0)  # the lease check reads our applied value
    assert driver.local_address in sim.subscribers()
    assert driver.health().status is Health.ONLINE and not health_statuses(events)
    assert points(events, LR)[-1].value == x32_quantize(0.25)


async def test_scene_loaded_by_another_client_does_not_degrade(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, scenes={5: {LR: 0.25}})  # push_on_load=False (UNVERIFIED)
    await sim.start()
    try:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {LR: LEVEL})
        await settle()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            other.sendto(encode("/load", "scene", 5), sim.address)  # another client recalls a scene
            await until(lambda: sim.state["/-show/prepos/current"] == 5)
        await advance(fake_clock, 31.0, step=1.0)
        assert points(events, LR)[-1].value == x32_quantize(0.25), "the lease check picks it up"
        assert driver.health().status is Health.ONLINE
        assert health_statuses(events) == [Health.ONLINE]
    finally:
        await sim.stop()


async def test_one_lost_push_with_a_working_lease_does_not_degrade(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL, "/dca/1/fader": LEVEL})
    await advance(fake_clock, 20.0, step=1.0)
    sim.set_external(LR, 0.4)  # a push arrives: the lease is served
    await until(lambda: points(events, LR)[-1].value == x32_quantize(0.4))
    sim.state["/dca/1/fader"] = x32_quantize(0.1)  # a desk change whose push is lost on the wire
    await advance(fake_clock, 11.0, step=1.0)
    assert points(events, "/dca/1/fader")[-1].value == x32_quantize(0.1)
    assert driver.health().status is Health.ONLINE
    assert health_statuses(events) == [Health.ONLINE]


async def test_degraded_clears_after_a_quiet_lease_interval(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, xremote_slots=0)  # the lease is never served
    await sim.start()
    try:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {LR: LEVEL})
        sim.set_external(LR, 0.25)
        await advance(fake_clock, 30.5, step=1.0)
        await until(lambda: driver.health().status is Health.DEGRADED)
        await advance(fake_clock, 28.0, step=1.0)
        assert driver.health().status is Health.DEGRADED
        await advance(fake_clock, 4.0, step=1.0)  # 30 s of polls without a missed change
        await until(lambda: driver.health().status is Health.ONLINE)
        assert health_statuses(events) == [Health.ONLINE, Health.DEGRADED, Health.ONLINE]
    finally:
        await sim.stop()


async def test_duplicate_and_shared_replies_are_not_push_evidence(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, xremote_slots=0)
    await sim.start()
    try:
        events: list[DriverEvent] = []
        driver = await online(make_driver, sim, events, {LR: LEVEL})
        sim.set_external(LR, 0.25)
        await advance(fake_clock, 30.5, step=1.0)
        await until(lambda: driver.health().status is Health.DEGRADED)
        await settle()
        gets = sim.count(LR, with_args=False)
        first, second = await asyncio.gather(driver.read(LR), driver.read(LR))
        assert first == second == PointEvent("x32", LR, x32_quantize(0.25), True)
        assert sim.count(LR, with_args=False) == gets + 1, "concurrent reads share one GET"
        target = driver.local_address
        assert target is not None
        sim.send_raw(encode(LR, float32(x32_quantize(0.25))), target)  # a duplicate of that reply
        await settle()
        assert driver.health().status is Health.DEGRADED and driver.degraded
    finally:
        await sim.stop()


async def test_cancelled_read_does_not_swallow_the_next_push(
    make_driver: MakeDriver, sim: X32Simulator
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    events.clear()
    sim.drop_replies_for.add(LR)
    gets = sim.count(LR, with_args=False)
    pending = asyncio.create_task(driver.read(LR))
    await until(lambda: sim.count(LR, with_args=False) == gets + 1)
    pending.cancel()  # e.g. a caller-side timeout around read()
    with contextlib.suppress(asyncio.CancelledError):
        await pending
    await settle()
    assert not driver._waiters, "the abandoned GET no longer waits for a reply"
    sim.drop_replies_for.clear()
    sim.set_external(LR, 0.4)
    await until(lambda: bool(points(events, LR)))
    assert points(events, LR) == [PointEvent("x32", LR, x32_quantize(0.4), True)]


async def test_pushed_changes_are_rate_limited_per_address(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    target = driver.local_address
    assert target is not None
    events.clear()
    await fake_clock.advance(1.0)
    for i in range(100):  # a flood that alternates values (passes the step de-duplication)
        sim.send_raw(encode(LR, float32(x32_quantize(0.2 if i % 2 else 0.4))), target)
    sim.send_raw(encode(LR, float32(x32_quantize(0.6))), target)
    await until(lambda: x32_step(driver._cache[LR]) == x32_step(0.6))
    assert [e.value for e in points(events, LR)] == [x32_quantize(0.4)]  # leading edge only
    await fake_clock.advance(1 / 30)
    await until(lambda: len(points(events, LR)) == 2)
    await settle()
    assert [e.value for e in points(events, LR)] == [x32_quantize(0.4), x32_quantize(0.6)]


# ------------------------------------------------------------------ liveness and reconnects (gate findings)
async def test_default_config_stays_online_at_30_percent_loss(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, loss=0.3, rng=random.Random(2024))
    await sim.start()
    events: list[DriverEvent] = []
    driver = make_driver(*sim.address)  # the shipped defaults: 2 s keepalive, OFFLINE after 6 s
    driver.watch({LR: LEVEL, LR_ON: MUTE})
    try:
        await driver.start(events.append)
        for _ in range(1500):  # 150 s of fake time on a quiet console
            await fake_clock.advance(0.1)
            await asyncio.sleep(0.0005)
        statuses = health_statuses(events)
        assert statuses and statuses[0] is Health.ONLINE
        assert Health.OFFLINE not in statuses and Health.DEGRADED not in statuses, statuses
        assert driver.health().status is Health.ONLINE
    finally:
        await driver.stop()
        await sim.stop()


async def test_recovery_keeps_at_most_20_gets_in_flight(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    faders = [f"/ch/{n:02d}/mix/fader" for n in range(1, 31)]
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)
    await sim.stop()
    await advance(fake_clock, 6.5)
    assert driver.health().status is Health.OFFLINE
    driver.watch(dict.fromkeys(faders, LEVEL))
    sim.drop_replies_for.update(faders)  # nothing answers: every GET holds its slot for 3 x 300 ms
    sim.received.clear()
    await sim.start()

    def sent() -> list[str]:
        return [a for a, args in sim.received if a in faders and not args]

    while driver.health().status is not Health.ONLINE:  # until the next keepalive is answered
        await fake_clock.advance(0.05)
        await settle(2)
    await until(lambda: len(sent()) >= 20)
    await settle()
    first = set(sent())
    assert len(sent()) == 20 and len(first) == 20
    await fake_clock.advance(0.3)
    await until(lambda: len(sent()) == 40)
    await fake_clock.advance(0.3)
    await until(lambda: len(sent()) == 60)
    await settle()
    assert set(sent()) == first, "the same 20 are retried; nothing new until a slot frees up"
    await fake_clock.advance(0.3)
    await until(lambda: len(set(sent())) == 30)
    await settle()
    assert len(sent()) == 70, "the last ten start only once the first twenty gave up"
    await advance(fake_clock, 1.0, step=0.3)
    assert Counter(sent()) == dict.fromkeys(faders, 3)


async def test_a_closed_endpoint_is_reopened(make_driver: MakeDriver, sim: X32Simulator) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events, {LR: LEVEL})
    old = driver._transport
    assert old is not None
    old.close()  # asyncio closes a transport after a fatal socket error
    await until(lambda: driver._transport is not None and driver._transport is not old)
    assert driver.stats.reopens == 1
    await until(lambda: driver.local_address in sim.subscribers())  # /xremote from the new socket
    sim.set_external(LR, 0.3)
    await until(lambda: points(events, LR)[-1].value == x32_quantize(0.3))


async def test_offline_console_is_re_resolved_and_reopened(
    make_driver: MakeDriver, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = X32Simulator(clock=fake_clock)
    await old.start()
    new = X32Simulator(clock=fake_clock, host="127.0.0.2", port=old.port)
    try:
        await new.start()
    except OSError:
        await old.stop()
        pytest.skip("cannot bind 127.0.0.2 on this platform")
    answer = ["127.0.0.1"]
    lookups: list[str] = []

    async def dhcp_getaddrinfo(host: str, port: int, **_: Any) -> list[Any]:
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", (answer[0], port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dhcp_getaddrinfo)
    try:
        events: list[DriverEvent] = []
        driver = make_driver("console.lan", old.port)
        await driver.start(events.append)
        await until(lambda: driver.health().status is Health.ONLINE)
        await old.stop()
        answer[0] = "127.0.0.2"  # the console came back with a new DHCP address
        await advance(fake_clock, 6.5)
        assert driver.health().status is Health.OFFLINE
        await advance(fake_clock, 11.0)
        assert driver.health().status is Health.OFFLINE and driver.stats.reopens == 0
        await advance(fake_clock, 1.5)  # OFFLINE for 2 x offline_after_s: reopen and resolve again
        await until(lambda: driver.health().status is Health.ONLINE)
        assert lookups == ["console.lan", "console.lan"] and driver.stats.reopens == 1
        assert health_statuses(events) == [Health.ONLINE, Health.OFFLINE, Health.ONLINE]
    finally:
        await new.stop()
        await old.stop()


async def test_unusable_host_name_is_a_config_error(
    make_driver: MakeDriver, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def idna_error(host: str, port: int, **_: Any) -> list[Any]:
        raise UnicodeError("label too long")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", idna_error)
    driver = make_driver("console.lan")
    await driver.start(lambda _e: None)
    await until(lambda: driver.health().status is Health.ERROR)
    assert "cannot resolve" in driver.health().detail
    await advance(fake_clock, 30.0, step=1.0)
    assert driver.health().status is Health.ERROR, "never overwritten by OFFLINE"


async def test_fallback_accepts_any_spelling_of_an_ipv6_console(
    make_driver: MakeDriver, fake_clock: FakeClock
) -> None:
    sim = X32Simulator(clock=fake_clock, host="::1")
    try:
        await sim.start()
    except OSError:
        pytest.skip("no IPv6 loopback")
    try:
        events: list[DriverEvent] = []
        driver = make_driver("0:0:0:0:0:0:0:1", sim.port, connected_socket=False)
        await driver.start(events.append)
        await until(lambda: driver.health().status is Health.ONLINE)
        assert driver.stats.dropped_foreign == 0
    finally:
        await sim.stop()


async def test_starting_a_running_driver_restarts_it(
    make_driver: MakeDriver, sim: X32Simulator, fake_clock: FakeClock
) -> None:
    events: list[DriverEvent] = []
    driver = await online(make_driver, sim, events)
    await driver.start(events.append)
    await until(lambda: driver.health().status is Health.ONLINE)
    names = [task.get_name() for task in driver._tasks]
    for loop_name in (":keepalive", ":liveness", ":lease"):
        assert sum(name.endswith(loop_name) for name in names) == 1, names
    await settle()
    xinfos = sim.count("/xinfo")
    await advance(fake_clock, 2.0)
    assert sim.count("/xinfo") == xinfos + 1, "one keepalive loop, not two"
