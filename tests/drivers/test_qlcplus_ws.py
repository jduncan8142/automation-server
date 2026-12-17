"""``qlcplus.ws`` against the QLC+ WebSocket simulator (architecture §5.4, §12).

Timers (heartbeat, request timeout, reconnect backoff) run on a ``FakeClock`` and are stepped
explicitly; the only real waiting is :func:`until`, which polls for localhost socket I/O.

Every simulator a test builds goes through :class:`Harness`, which checks at teardown that the
driver only ever put allowlisted frames on the wire and never requested anything but ``/qlcplusWS``.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from http import HTTPStatus
from typing import Any

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import InvalidStatus
from websockets.http11 import Request, Response

from automation_server.clock import FakeClock
from automation_server.drivers.base import (
    AddressKind,
    BindingErrorEvent,
    Capability,
    DeviceUnavailable,
    DriverConfigError,
    DriverContext,
    DriverEvent,
    Health,
    HealthEvent,
    InvalidAddress,
    PointEvent,
    RecallIncomplete,
)
from automation_server.drivers.qlcplus import ws as ws_module
from automation_server.drivers.qlcplus.ws import CATALOG_CHANGED, UNAUTHENTICATED, QlcWsConfig, QlcWsDriver
from automation_server.simulators.qlcplus_ws import QlcWsSimulator

PASSWORD = "s3cret-test"
FUNCTIONS = {1: "Gym Full", 2: "Gym Half", 3: "Gym Game", 4: "Gym Off", 5: "Color Chase", 6: "Step 1"}
TYPES = {5: "Chaser"}
LOOKS = ["function:Gym Full", "function:Gym Half", "function:Gym Game", "function:Gym Off"]
WATCH = {address: AddressKind.RECALL for address in LOOKS}
FAR = 60.0  # more fake seconds than any backoff delay
LIST = "QLC+API|getFunctionsList"
COUNT = "QLC+API|getFunctionsNumber"

# Everything the driver may ever put on the wire: allowlisted commands with plain integers.
WIRE_RE = re.compile(
    r"^QLC\+API\|(getFunctionsNumber|getFunctionsList|getFunctionStatus\|\d+|getFunctionType\|\d+"
    r"|setFunctionStatus\|\d+\|[01])$|^GM_VALUE\|\d{1,3}$"
)


async def until(predicate: Callable[[], bool], within: float = 5.0) -> None:
    """Poll (real time) until ``predicate()`` holds: waits for localhost socket I/O only."""
    deadline = time.monotonic() + within
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.002)


def points(events: list[DriverEvent]) -> list[tuple[str, object, bool]]:
    return [(e.address, e.value, e.confirmed) for e in events if isinstance(e, PointEvent)]


def healths(events: list[DriverEvent]) -> list[tuple[Health, str]]:
    return [(e.health.status, e.health.detail) for e in events if isinstance(e, HealthEvent)]


def basic(password: str) -> str:
    return "Basic " + base64.b64encode(f"automation:{password}".encode()).decode()


async def wait_for_backoff(clock: FakeClock) -> None:
    """Let the reconnect loop reach its backoff sleep, then step past it."""
    await until(lambda: clock.sleepers >= 1)
    await clock.advance(FAR)


async def beat(clock: FakeClock, sim: QlcWsSimulator, driver: QlcWsDriver) -> None:
    """One heartbeat, waited out: its getFunctionsNumber went out and no request is in flight. The
    driver sets ``_pending`` for the next request in the same step that consumes a reply, so "no
    request in flight" is only observable once the heartbeat (and any refresh) is finished."""
    sent_before = len(sim.received)
    await clock.advance(5.0)
    await until(lambda: COUNT in sim.received[sent_before:] and driver._pending is None)


# --------------------------------------------------------------------------- simulator variants
class RacingSim(QlcWsSimulator):
    """Starts a function right after answering a status read of it: the reply says Stopped and the
    ``FUNCTION|id|Running`` push follows it on the socket before the driver reads the reply."""

    start_after_status_of: int | None = None

    async def _handle(self, ws: ServerConnection, text: str) -> None:
        await super()._handle(ws, text)
        target = self.start_after_status_of
        if target is not None and text == f"QLC+API|getFunctionStatus|{target}":
            self.start_after_status_of = None
            await self.external_set_function(target, True)


class GatedSim(QlcWsSimulator):
    """Holds one request until :attr:`gate` opens (QLC+ answers in order, so later ones wait too)."""

    gate: asyncio.Event | None = None
    gated: str | None = None

    async def _handle(self, ws: ServerConnection, text: str) -> None:
        if self.gate is not None and text == self.gated:
            await self.gate.wait()
        await super()._handle(ws, text)


class PushOnConnectSim(QlcWsSimulator):
    """Pushes a frame to every new client before reading anything (a push racing the resync)."""

    connect_push: str | None = None

    async def _handler(self, ws: ServerConnection) -> None:
        if self.connect_push is not None:
            await ws.send(self.connect_push)
        await super()._handler(ws)


class PageOnlySim(QlcWsSimulator):
    """Answers ``/qlcplusWS`` with a web page instead of an upgrade (a proxy dropping ``Upgrade``)."""

    def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        response = super()._process_request(connection, request)
        return response if response is not None else connection.respond(HTTPStatus.OK, "<html></html>\n")


# --------------------------------------------------------------------------- harness
class Harness:
    """Builds simulators and drivers for one test, tears them all down even on failure, and checks
    every simulator's wire log (frames and HTTP paths) afterwards."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sims: list[QlcWsSimulator] = []
        self.drivers: list[QlcWsDriver] = []
        self._baseline: dict[int, tuple[int, int]] = {}

    async def sim(self, cls: type[QlcWsSimulator] = QlcWsSimulator, **options: Any) -> QlcWsSimulator:
        simulator = cls(**options)
        self.sims.append(simulator)
        await simulator.start()
        return simulator

    def mark(self, sim: QlcWsSimulator) -> None:
        """Check only what comes after this point (a test's own raw client traffic came before)."""
        self._baseline[id(sim)] = (len(sim.received), len(sim.http_paths))

    async def driver(
        self,
        sim: QlcWsSimulator,
        events: list[DriverEvent] | None = None,
        *,
        watch: dict[str, AddressKind] | None = None,
        secret: str | None = PASSWORD,
        username: str | None = "automation",
    ) -> QlcWsDriver:
        cfg = QlcWsConfig(url=sim.url, username=username)
        driver = QlcWsDriver("qlc_ws", cfg, DriverContext(clock=self.clock, secret=secret))
        self.drivers.append(driver)
        if watch:
            driver.watch(watch)
        await driver.start(events.append if events is not None else (lambda _e: None))
        return driver

    async def close(self) -> None:
        try:
            for driver in self.drivers:
                await driver.stop()
        finally:
            for simulator in self.sims:
                await simulator.stop()
        for simulator in self.sims:
            frames_from, paths_from = self._baseline.get(id(simulator), (0, 0))
            frames = simulator.received[frames_from:]
            assert all(WIRE_RE.match(frame) for frame in frames), frames
            assert set(simulator.http_paths[paths_from:]) <= {"/qlcplusWS"}  # never GET / (push wiring)


@pytest.fixture
async def harness(fake_clock: FakeClock) -> AsyncIterator[Harness]:
    h = Harness(fake_clock)
    yield h
    await h.close()


@pytest.fixture
async def sim(harness: Harness) -> QlcWsSimulator:
    return await harness.sim(functions=FUNCTIONS, types=TYPES, password=PASSWORD)


@pytest.fixture
async def online(sim: QlcWsSimulator, harness: Harness) -> tuple[QlcWsDriver, list[DriverEvent]]:
    events: list[DriverEvent] = []
    driver = await harness.driver(sim, events, watch=WATCH)
    await until(lambda: driver.health().status is Health.ONLINE)
    return driver, events


# --------------------------------------------------------------------------- config and addresses
def test_addresses_are_an_allowlist(fake_clock: FakeClock) -> None:
    driver = QlcWsDriver("qlc_ws", QlcWsConfig(url="ws://192.0.2.1:9999/qlcplusWS"))
    driver.check_address("function:Gym Full", AddressKind.RECALL)
    driver.check_address("function#12", AddressKind.RECALL)
    driver.check_address("gm", AddressKind.LEVEL)
    for address, kind in [
        ("function:A|B", AddressKind.RECALL),
        ("function:", AddressKind.RECALL),
        ("widget:Master", AddressKind.LEVEL),
        ("stop-group", AddressKind.RECALL),
        ("gm", AddressKind.MUTE),
        ("QLC+SYS|REBOOT", AddressKind.RECALL),
    ]:
        with pytest.raises(InvalidAddress):
            driver.check_address(address, kind)
    assert driver.capabilities == (
        Capability.RECALL | Capability.LEVEL | Capability.READ | Capability.SUBSCRIBE
        | Capability.HEALTH | Capability.DISCOVER
    )  # fmt: skip
    # The Grand Master is write-only on 4.x: its writes are never confirmed (ControlService hint).
    assert driver.can_confirm("function:Gym Full") and driver.can_confirm("function#12")
    assert not driver.can_confirm("gm")


def test_config_rejects_credentials_query_and_wrong_paths() -> None:
    with pytest.raises(ValueError, match="secret"):
        QlcWsConfig(url="ws://automation:pw@10.0.0.5:9999/qlcplusWS")
    with pytest.raises(ValueError, match="query"):
        QlcWsConfig(url="ws://10.0.0.5:9999/qlcplusWS?x=1")
    # QLC+ 4.x answers any other path with its VC page, and each fetch adds duplicate push wiring.
    for url in ["ws://10.0.0.5:9999", "ws://10.0.0.5:9999/", "ws://10.0.0.5:9999/qlcplusWS/"]:
        with pytest.raises(ValueError, match="path must be /qlcplusWS"):
            QlcWsConfig(url=url)
    with pytest.raises(ValueError, match="backoff"):
        QlcWsConfig(url="ws://10.0.0.5:9999/qlcplusWS", backoff_min_s=5, backoff_max_s=1)


def test_a_secret_needs_a_username() -> None:
    cfg = QlcWsConfig(url="ws://10.0.0.5:9999/qlcplusWS")
    with pytest.raises(DriverConfigError, match="no username"):
        QlcWsDriver("qlc_ws", cfg, DriverContext(secret="pw"))


async def test_start_returns_at_once_against_an_unroutable_host(fake_clock: FakeClock) -> None:
    driver = QlcWsDriver(
        "qlc_ws", QlcWsConfig(url="ws://192.0.2.1:9999/qlcplusWS"), DriverContext(clock=fake_clock)
    )
    began = time.monotonic()
    await driver.start(lambda _e: None)
    try:
        assert time.monotonic() - began < 0.5
        assert driver.health().status is Health.UNKNOWN
        with pytest.raises(DeviceUnavailable):
            await driver.recall("function:Gym Full")
        with pytest.raises(DeviceUnavailable):
            await driver.set_level("gm", 0.5)
        assert await driver.read("function:Gym Full") is None
    finally:
        await driver.stop()


async def test_connection_arguments(
    sim: QlcWsSimulator, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No client pings (QLC+ 4.13 never answers them), no proxy, no compression, a 5 s open
    timeout and Basic auth from the device's secret. A real-time ping test would need 20 s."""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_connect = ws_module.connect

    def recording_connect(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(ws_module, "connect", recording_connect)
    driver = await harness.driver(sim)
    await until(lambda: driver.health().status is Health.ONLINE)
    args, kwargs = calls[0]
    assert args == (sim.url,)
    assert kwargs["ping_interval"] is None
    assert kwargs["proxy"] is None
    assert kwargs["compression"] is None
    assert kwargs["open_timeout"] == 5
    assert kwargs["additional_headers"] == {"Authorization": basic(PASSWORD)}


# --------------------------------------------------------------------------- catalog and pushes
async def test_catalog_resync_reports_watched_functions(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator
) -> None:
    driver, events = online
    assert driver.connected
    assert sorted(points(events)) == sorted((a, False, True) for a in LOOKS)
    assert HealthEvent("qlc_ws", driver.health()) in events
    assert driver.binding_errors == {}
    status_reads = [f for f in sim.received if f.startswith("QLC+API|getFunctionStatus")]
    assert sorted(status_reads) == [f"QLC+API|getFunctionStatus|{i}" for i in (1, 2, 3, 4)]  # watched only
    assert sim.received[:2] == [COUNT, LIST]  # the list is cross-checked against the count


async def test_function_pushes_become_confirmed_events_for_watched_functions(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator
) -> None:
    _, events = online
    events.clear()
    await sim.external_set_function(2, True)  # someone at the desk
    await sim.external_set_function(5, True)  # unwatched chaser
    await sim.push("FUNCTION|2|Running")  # duplicate push
    await sim.push("FUNCTION|6|Running")  # a chaser step: unwatched
    await sim.external_set_function(2, False)
    await sim.external_set_function(3, True)  # sentinel: frames on one socket arrive in order
    await until(lambda: ("function:Gym Game", True, True) in points(events))
    assert points(events) == [
        ("function:Gym Half", True, True),
        ("function:Gym Half", False, True),
        ("function:Gym Game", True, True),
    ]


async def test_read_and_discover(online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator) -> None:
    driver, _ = online
    await sim.external_set_function(1, True)
    event = await driver.read("function:Gym Full")
    assert event == PointEvent("qlc_ws", "function:Gym Full", True, True)
    assert await driver.read("function#4") == PointEvent("qlc_ws", "function#4", False, True)
    assert await driver.read("function:Nope") is None
    assert await driver.read("gm") is None  # nothing held yet (write-only on 4.x)
    found = await driver.discover()
    assert found[0].address == "gm" and found[0].kind is AddressKind.LEVEL
    by_label = {p.label: p for p in found[1:]}
    assert by_label["Gym Full"].address == "function:Gym Full"
    assert by_label["Color Chase"].group == "Chaser"
    assert by_label["Gym Off"].group == "Scene" and by_label["Gym Off"].detail == "id 4"
    assert len(found) == 1 + len(FUNCTIONS)


async def test_a_stale_status_reply_never_overwrites_a_newer_push(harness: Harness) -> None:
    sim = await harness.sim(RacingSim, functions=FUNCTIONS, password=PASSWORD)
    assert isinstance(sim, RacingSim)
    events: list[DriverEvent] = []
    driver = await harness.driver(sim, events, watch=WATCH)
    await until(lambda: driver.health().status is Health.ONLINE)

    # read(): the reply says Stopped, the push right behind it says Running; Running is the truth.
    sim.start_after_status_of = 2
    assert await driver.read("function:Gym Half") == PointEvent("qlc_ws", "function:Gym Half", True, True)
    assert driver._status[2] is True

    # The resync after a watch change: the push wins there too, with no stale event after it.
    sim.start_after_status_of = 5
    driver.watch({**WATCH, "function:Color Chase": AddressKind.RECALL})
    await until(lambda: ("function:Color Chase", True, True) in points(events))
    await sim.external_set_function(3, True)  # sentinel
    await until(lambda: ("function:Gym Game", True, True) in points(events))
    assert [p for p in points(events) if p[0] == "function:Color Chase"] == [
        ("function:Color Chase", True, True)
    ]

    # Exclusivity never depends on cached state: every other member gets a stop.
    await driver.recall("function:Gym Full", group=LOOKS)
    await until(lambda: sim.running == {1, 5})


async def test_a_cancelled_read_never_answers_the_next_request(harness: Harness) -> None:
    sim = await harness.sim(GatedSim, functions=FUNCTIONS, password=PASSWORD)
    assert isinstance(sim, GatedSim)
    driver = await harness.driver(sim, watch=WATCH)
    await until(lambda: driver.health().status is Health.ONLINE)
    await sim.external_set_function(1, True)
    await until(lambda: driver._status.get(1) is True)

    sim.gate, sim.gated = asyncio.Event(), "QLC+API|getFunctionStatus|1"
    first = asyncio.create_task(driver.read("function:Gym Full"))
    await until(lambda: sim.received[-1] == "QLC+API|getFunctionStatus|1")
    first.cancel()  # e.g. an admin request aborted while QLC+ is slow
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(driver.read("function:Gym Half"))
    await until(lambda: driver._pending is not None)  # on the wire behind the unanswered one
    sim.gate.set()  # QLC+ answers "Running" (for function 1), then "Stopped" (function 2)
    assert await second == PointEvent("qlc_ws", "function:Gym Half", False, True)
    assert driver._status == {1: True, 2: False, 3: False, 4: False}
    assert sim.handshakes == 1  # handled without recycling the socket


async def test_pushes_before_the_list_never_use_the_previous_sessions_ids(
    harness: Harness, fake_clock: FakeClock
) -> None:
    sim = await harness.sim(PushOnConnectSim, functions=FUNCTIONS, password=PASSWORD)
    assert isinstance(sim, PushOnConnectSim)
    events: list[DriverEvent] = []
    driver = await harness.driver(sim, events, watch=WATCH)
    await until(lambda: driver.health().status is Health.ONLINE)
    await sim.restart()
    # QLC+ comes back with another project: ids 1 and 2 swapped, id 1 running, pushed at once.
    sim.functions = {1: "Gym Half", 2: "Gym Full", 3: "Gym Game", 4: "Gym Off"}
    sim.running = {1}
    sim.connect_push = "FUNCTION|1|Running"
    await until(lambda: driver.health().status is Health.OFFLINE)
    events.clear()
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    assert ("function:Gym Full", True, True) not in points(events)  # never mapped through old ids
    assert ("function:Gym Half", True, True) in points(events)
    assert ("function:Gym Full", False, True) in points(events)


async def test_a_push_for_an_unknown_id_refreshes_the_catalog(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    sim.functions = {**{i: n for i, n in FUNCTIONS.items() if i != 6}, 9: "Gym Extra"}  # same count
    await sim.push("FUNCTION|9|Running")
    lists = sim.received.count(LIST)
    await beat(fake_clock, sim, driver)
    assert sim.received.count(LIST) == lists + 1  # not the 12th beat: the push did it
    driver.watch({**WATCH, "function:Gym Extra": AddressKind.RECALL})
    assert driver.binding_errors == {}


# --------------------------------------------------------------------------- commands
async def test_exclusive_recall_starts_target_then_stops_the_others(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator
) -> None:
    driver, events = online
    events.clear()
    await driver.recall("function:Gym Full", group=LOOKS)
    await until(lambda: ("function:Gym Full", True, True) in points(events))
    assert sim.running == {1}
    sent_before = len(sim.received)
    await driver.recall("function:Gym Half", group=LOOKS)
    await until(lambda: ("function:Gym Full", False, True) in points(events))
    assert sim.running == {2}
    # Start first (fades cross), then stop every other member: QLC+ ignores a stop for a stopped one.
    assert sim.received[sent_before:] == [
        "QLC+API|setFunctionStatus|2|1",
        "QLC+API|setFunctionStatus|1|0",
        "QLC+API|setFunctionStatus|3|0",
        "QLC+API|setFunctionStatus|4|0",
    ]
    assert points(events)[-2:] == [("function:Gym Half", True, True), ("function:Gym Full", False, True)]


async def test_recall_by_id_and_unknown_group_members(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    """A member that cannot be resolved is never skipped quietly: the target starts and every other
    member is stopped, then the recall raises RecallIncomplete and the member becomes a binding error
    (also when only a command binding uses it) until the show file is fixed."""
    driver, events = online
    await sim.external_set_function(5, True)  # running but unwatched
    await until(lambda: driver._status.get(5) is True)
    group = ["function#3", "function:Color Chase", "function:Missing", "bad|address"]
    with pytest.raises(RecallIncomplete) as info:
        await driver.recall("function#3", group=group)
    assert info.value.started and info.value.unstopped == ("function:Missing", "bad|address")
    await until(lambda: sim.running == {3})
    assert sim.received[-2:] == ["QLC+API|setFunctionStatus|3|1", "QLC+API|setFunctionStatus|5|0"]
    assert driver.binding_errors == {
        "function:Missing": "QLC+ has no function named 'Missing'",
        "bad|address": "'bad|address' is not a QLC+ function address",
    }
    errors = [(e.address, e.error) for e in events if isinstance(e, BindingErrorEvent)]
    assert ("function:Missing", "QLC+ has no function named 'Missing'") in errors
    # a catalog refresh that still lacks it keeps the error (it is not a watched address)
    sim.functions = {**FUNCTIONS, 8: "Spare"}
    await beat(fake_clock, sim, driver)
    assert "function:Missing" in driver.binding_errors
    sim.functions = {**FUNCTIONS, 8: "Spare", 9: "Missing"}  # the show file is fixed
    await beat(fake_clock, sim, driver)
    assert "function:Missing" not in driver.binding_errors
    await driver.recall("function#3", group=["function:Missing"])  # complete again: no exception
    await until(lambda: "QLC+API|setFunctionStatus|9|0" in sim.received)


def _failing_stops(driver: QlcWsDriver, *, close: bool) -> Callable[[], None]:
    """Make the next stop frame fail as if the socket dropped (closing it when ``close``); returns a
    function that restores the real send."""
    original = driver._send

    async def send(message: str) -> None:
        if message.endswith("|0"):
            driver._send = original  # type: ignore[method-assign]
            if close and driver._ws is not None:
                await driver._ws.close()
            raise DeviceUnavailable("QLC+ connection closed")
        await original(message)

    driver._send = send  # type: ignore[method-assign]
    return lambda: setattr(driver, "_send", original)


def _session_frames(sim: QlcWsSimulator, sent_before: int) -> list[str]:
    """Frames of the session that started after ``sent_before``: from its function list on."""
    frames = sim.received[sent_before:]
    return frames[frames.index(LIST) :]


async def test_a_drop_between_the_start_and_the_stops_owes_them_to_the_next_connect(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    for function_id in (1, 2, 3):  # three looks running at once (a mixed stage)
        await sim.external_set_function(function_id, True)
    await until(lambda: all(driver._status.get(f) for f in (1, 2, 3)))
    _failing_stops(driver, close=True)
    with pytest.raises(RecallIncomplete) as info:
        await driver.recall("function:Gym Off", group=LOOKS)
    assert info.value.started
    assert info.value.unstopped == ("function:Gym Full", "function:Gym Half", "function:Gym Game")
    await until(lambda: driver.health().status is Health.OFFLINE)
    assert sim.running == {1, 2, 3, 4}  # the start went out, no stop did
    sent_before = len(sim.received)
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.connected)
    await until(lambda: sim.running == {4})
    frames = _session_frames(sim, sent_before)
    stops = [
        "QLC+API|setFunctionStatus|1|0",
        "QLC+API|setFunctionStatus|2|0",
        "QLC+API|setFunctionStatus|3|0",
    ]
    # right after the list: the target's status first (it still runs), then the stops, then the reads
    assert frames[1:5] == ["QLC+API|getFunctionStatus|4", *stops]
    assert driver._owed == []


async def _owe_three_stops(driver: QlcWsDriver, sim: QlcWsSimulator) -> None:
    """Three looks run; a recall of Gym Off starts it, then the socket drops before any stop."""
    for function_id in (1, 2, 3):
        await sim.external_set_function(function_id, True)
    await until(lambda: all(driver._status.get(f) for f in (1, 2, 3)))
    _failing_stops(driver, close=True)
    with pytest.raises(RecallIncomplete):
        await driver.recall("function:Gym Off", group=LOOKS)
    await until(lambda: driver.health().status is Health.OFFLINE)
    assert [o.members for o in driver._owed] == [
        ("function:Gym Full", "function:Gym Half", "function:Gym Game")
    ]


def _stops_in(frames: list[str]) -> list[str]:
    return [f for f in frames if f.startswith("QLC+API|setFunctionStatus") and f.endswith("|0")]


async def test_owed_stops_are_dropped_when_their_target_no_longer_runs(
    online: tuple[QlcWsDriver, list[DriverEvent]],
    sim: QlcWsSimulator,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """While the link was down someone moved on: the target stopped and another member runs. The owed
    stops must not hit that newer look: the target's status is read first, and they are dropped."""
    driver, _ = online
    await _owe_three_stops(driver, sim)
    await sim.external_set_function(4, False)  # the target was stopped at the desk ...
    await sim.external_set_function(1, False)
    await sim.external_set_function(3, False)  # ... and only Gym Half (a member) runs now
    sent_before = len(sim.received)
    with caplog.at_level("WARNING", logger="automation_server.drivers.qlcplus.ws"):
        await wait_for_backoff(fake_clock)
        await until(lambda: driver.connected)
    frames = _session_frames(sim, sent_before)
    assert frames[1] == "QLC+API|getFunctionStatus|4"  # the target, before anything is stopped
    assert _stops_in(frames) == []
    assert sim.running == {2} and driver._owed == []
    assert "no longer running" in caplog.text


async def test_owed_stops_are_dropped_after_a_project_reload(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    await _owe_three_stops(driver, sim)
    sim.functions = {**FUNCTIONS, 9: "New look"}  # another function list: a project (re)load
    sent_before = len(sim.received)
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.connected)
    assert _stops_in(_session_frames(sim, sent_before)) == [] and driver._owed == []


async def test_owed_stops_follow_what_is_still_bound_and_newer_recalls(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    """A reload that unbinds an owed address drops its stop; a newer recall that covers an address
    (as target or group member) drops that one stop only."""
    driver, _ = online
    await _owe_three_stops(driver, sim)
    bound = {a: AddressKind.RECALL for a in LOOKS if a != "function:Gym Game"}
    driver.command_points(bound)  # Gym Game is no look any more
    assert [o.members for o in driver._owed] == [("function:Gym Full", "function:Gym Half")]
    driver._supersede_owed({"function:Gym Half", "function:Step 1"})  # a newer recall covered Half
    assert [o.members for o in driver._owed] == [("function:Gym Full",)]
    sent_before = len(sim.received)
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.connected)
    assert _stops_in(_session_frames(sim, sent_before)) == ["QLC+API|setFunctionStatus|1|0"]
    driver.command_points({})  # nothing bound at all: nothing can stay owed
    assert driver._owed == []


async def test_command_only_looks_are_resolved_at_connect(
    sim: QlcWsSimulator, harness: Harness, fake_clock: FakeClock
) -> None:
    """A look that is only ever sent to (never watched) is checked against every function list: a
    missing one is a binding error before anyone selects anything, and clears once it exists."""
    driver = QlcWsDriver("qlc_ws", QlcWsConfig(url=sim.url, username="automation"),
                         DriverContext(clock=fake_clock, secret=PASSWORD))  # fmt: skip
    driver.command_points({"function:Gym Full": AddressKind.RECALL, "function:Missing": AddressKind.RECALL})
    driver.watch({"function:Gym Full": AddressKind.RECALL})
    harness.drivers.append(driver)
    await driver.start(lambda _e: None)
    await until(lambda: driver.health().status is Health.ONLINE)
    assert driver.binding_errors == {"function:Missing": "QLC+ has no function named 'Missing'"}
    assert not any(f.startswith("QLC+API|setFunctionStatus") for f in sim.received)
    sim.functions = {**FUNCTIONS, 9: "Missing"}
    await beat(fake_clock, sim, driver)
    assert driver.binding_errors == {}
    driver.command_points({"function:Gone too": AddressKind.RECALL})  # a reload: checked at once
    assert driver.binding_errors == {"function:Gone too": "QLC+ has no function named 'Gone too'"}


async def test_owed_stops_are_dropped_when_a_newer_recall_of_the_group_went_out(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    await driver.recall("function:Gym Full", group=LOOKS)
    await until(lambda: sim.running == {1})
    _failing_stops(driver, close=False)  # a send failed, the socket stays up
    with pytest.raises(RecallIncomplete):
        await driver.recall("function:Gym Half", group=LOOKS)
    assert driver._owed  # Full, Game and Off are owed
    await driver.recall("function:Gym Full", group=LOOKS)  # someone chose Full again: it supersedes
    assert driver._owed == []
    await until(lambda: sim.running == {1})
    sent_before = len(sim.received)
    await sim.restart()
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.connected)
    frames = _session_frames(sim, sent_before)
    assert not any(f.startswith("QLC+API|setFunctionStatus") for f in frames)  # nothing stale went out


async def test_grand_master_is_rounded_clamped_and_assumed(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, events = online
    driver.watch({**WATCH, "gm": AddressKind.LEVEL})
    await driver.set_level("gm", 0.5)
    await until(lambda: sim.grand_master == 128)
    assert ("gm", 128 / 255, False) in points(events)  # write-only: reported as assumed
    assert driver.health().last_seen is not None
    assert await driver.read("gm") == PointEvent("qlc_ws", "gm", 128 / 255, False)
    await fake_clock.advance(0.1)
    await driver.set_level("gm", 1.7)
    await until(lambda: sim.grand_master == 255)
    await fake_clock.advance(0.1)
    await driver.set_level("gm", -0.2)
    await until(lambda: sim.grand_master == 0)
    with pytest.raises(ValueError):
        await driver.set_level("gm", float("nan"))
    assert [f for f in sim.received if f.startswith("GM_VALUE")] == [
        "GM_VALUE|128",
        "GM_VALUE|255",
        "GM_VALUE|0",
    ]


async def test_grand_master_pushes_are_confirmed_and_deduplicated(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator
) -> None:
    driver, events = online
    driver.watch({**WATCH, "gm": AddressKind.LEVEL})
    sim.vc_page_fetches = 2  # someone opened QLC+'s own web page twice: every GM push now comes twice
    await driver.set_level("gm", 0.5)
    await sim.external_set_function(3, True)  # sentinel after the pushes
    await until(lambda: ("function:Gym Game", True, True) in points(events))
    gm_events = [p for p in points(events) if p[0] == "gm"]
    assert gm_events == [("gm", 128 / 255, False), ("gm", 128 / 255, True)]
    assert await driver.read("gm") == PointEvent("qlc_ws", "gm", 128 / 255, True)
    # Someone moves the GM at the desk: read() reports it, but the server keeps owning the value it
    # re-asserts (QLC+ 5 also pushes the 255 a project load resets it to).
    await sim.push("GM_VALUE|255|100%")
    await until(lambda: ("gm", 1.0, True) in points(events))
    assert await driver.read("gm") == PointEvent("qlc_ws", "gm", 1.0, True)
    assert driver._gm_held == 128
    assert sim.http_paths == ["/qlcplusWS"]  # the driver itself never fetched the page


async def test_grand_master_writes_are_coalesced(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    for step in range(1, 11):
        await driver.set_level("gm", step / 10)
    await fake_clock.advance(0.1)
    await until(lambda: sim.grand_master == 255)
    gm_frames = [f for f in sim.received if f.startswith("GM_VALUE")]
    assert gm_frames[0] == "GM_VALUE|26" and gm_frames[-1] == "GM_VALUE|255" and len(gm_frames) == 2


async def test_stop_delivers_the_final_grand_master_value(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator
) -> None:
    driver, _ = online
    await driver.set_level("gm", 0.2)
    await driver.set_level("gm", 0.8)  # pending behind the coalescing interval
    await driver.stop()  # e.g. the admin's "Apply" restarts the device
    await until(lambda: sim.grand_master == 204)
    assert [f for f in sim.received if f.startswith("GM_VALUE")] == ["GM_VALUE|51", "GM_VALUE|204"]


# --------------------------------------------------------------------------- restarts and failures
async def test_grand_master_reasserted_after_qlc_restart(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    await driver.set_level("gm", 0.5)
    await until(lambda: sim.grand_master == 128)
    await sim.restart()
    assert sim.grand_master == 255
    await until(lambda: driver.health().status is Health.OFFLINE)
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    await until(lambda: sim.grand_master == 128)
    assert sim.handshakes == 2


async def test_a_project_reload_is_resynced_and_surfaced(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, events = online
    await driver.set_level("gm", 0.25)
    await until(lambda: sim.grand_master == 64)
    await driver.recall("function:Gym Full")
    await until(lambda: ("function:Gym Full", True, True) in points(events))
    events.clear()
    await sim.load_project({**FUNCTIONS, 7: "Extra"})  # same socket, new count, GM back to 255
    await beat(fake_clock, sim, driver)  # heartbeat: count changed -> catalog refresh -> re-assert
    await until(lambda: sim.grand_master == 64)
    # A DEGRADED -> ONLINE blip, so ControlService's reassert_on (the seed's GM over OSC) and its
    # post-ONLINE read() run as they would after a reconnect.
    await until(lambda: len(healths(events)) == 2)
    assert healths(events) == [(Health.DEGRADED, CATALOG_CHANGED), (Health.ONLINE, "")]
    assert ("function:Gym Full", False, True) in points(events)  # the load stopped it
    assert sim.handshakes == 1
    events.clear()
    for _ in range(12):  # nothing changes (the 12th beat refreshes): no further blips
        await beat(fake_clock, sim, driver)
    assert healths(events) == []


async def test_renumbered_functions_are_resolved_again(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    await sim.restart(renumber=True)
    await until(lambda: driver.health().status is Health.OFFLINE)
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.connected)
    await driver.recall("function:Gym Full", group=LOOKS)
    await until(lambda: sim.running == {101})
    assert "QLC+API|setFunctionStatus|101|1" in sim.received


async def test_periodic_refresh_catches_a_swap_with_the_same_count(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    sim.functions = {fid + 10: name for fid, name in FUNCTIONS.items()}  # same names and count, new ids
    for _ in range(11):
        await beat(fake_clock, sim, driver)
    assert "QLC+API|getFunctionStatus|11" not in sim.received
    await fake_clock.advance(5.0)  # 12th beat: full refresh
    await until(lambda: "QLC+API|getFunctionStatus|11" in sim.received)
    await driver.recall("function:Gym Full")
    await until(lambda: sim.running == {11})


async def test_hung_qlc_is_detected_and_reconnected(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator, fake_clock: FakeClock
) -> None:
    driver, _ = online
    sim.hang = True
    await fake_clock.advance(5.0)  # heartbeat goes out ...
    await until(lambda: sim.received[-1] == COUNT)
    await fake_clock.advance(3.0)  # ... and is not answered within 3 s
    await until(lambda: driver.health().status is Health.OFFLINE)
    assert "timed out" in driver.health().detail
    sim.hang = False
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.health().status is Health.ONLINE)
    assert sim.handshakes == 2


async def test_bad_credentials_are_an_error_and_retried(
    sim: QlcWsSimulator, fake_clock: FakeClock, harness: Harness
) -> None:
    events: list[DriverEvent] = []
    driver = await harness.driver(sim, events, secret="wrong")
    await until(lambda: driver.health().status is Health.ERROR)
    assert driver.health().detail == "bad credentials"
    assert sim.handshakes == 0 and sim.auth_failures == 1
    await wait_for_backoff(fake_clock)
    await until(lambda: sim.auth_failures == 2)  # keeps retrying
    assert driver.health().status is Health.ERROR
    assert sum(isinstance(e, HealthEvent) for e in events) == 1  # reported once, not per attempt
    sim.password = "wrong"  # the admin fixes the password file
    await wait_for_backoff(fake_clock)
    await until(lambda: driver.health().status is Health.ONLINE)


async def test_credentials_never_reach_the_log(
    sim: QlcWsSimulator, harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)  # as with --verbose
    driver = await harness.driver(sim, watch=WATCH)
    await until(lambda: driver.health().status is Health.ONLINE)
    await driver.recall("function:Gym Full")
    await until(lambda: sim.running == {1})
    token = base64.b64encode(f"automation:{PASSWORD}".encode()).decode()
    assert caplog.records  # debug logging really was on
    assert token not in caplog.text and PASSWORD not in caplog.text
    assert "Authorization" not in caplog.text


async def test_missing_password_or_username_is_named_in_the_error(
    sim: QlcWsSimulator, harness: Harness
) -> None:
    no_password = await harness.driver(sim, secret=None)
    no_username = await harness.driver(sim, secret=None, username=None)
    await until(lambda: no_password.health().status is Health.ERROR)
    await until(lambda: no_username.health().status is Health.ERROR)
    assert no_password.health().detail == "bad credentials (no password configured)"
    assert no_username.health().detail == "bad credentials (no username configured)"


async def test_unauthenticated_access_is_flagged(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    sim = await harness.sim(functions=FUNCTIONS)  # QLC+ started without --web-auth
    driver = await harness.driver(sim, secret=None, username=None)
    await until(lambda: driver.health().status is Health.ONLINE)
    assert driver.health().detail == UNAUTHENTICATED
    assert any(
        "without authentication" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    )


async def test_connection_refused_is_offline(harness: Harness) -> None:
    sim = await harness.sim(functions=FUNCTIONS)
    await sim.stop()  # nothing listens on that port any more
    driver = await harness.driver(sim)
    await until(lambda: driver.health().status is Health.OFFLINE)
    assert driver.health().detail.startswith("cannot connect")


async def test_a_web_page_instead_of_an_upgrade_is_an_error(harness: Harness) -> None:
    sim = await harness.sim(PageOnlySim, functions=FUNCTIONS)
    driver = await harness.driver(sim)
    await until(lambda: driver.health().status is Health.ERROR)
    assert driver.health().detail == "not the QLC+ WebSocket endpoint (HTTP 200)"


async def test_simulator_serves_the_vc_page_for_any_other_path(harness: Harness) -> None:
    """As QLC+ 4.x does (fall-through to getVCHTML()), so a driver requesting a wrong path shows up
    as VC page fetches, each of which wires duplicate pushes on real QLC+."""
    sim = await harness.sim(functions=FUNCTIONS)
    for path in ["", "/", "/qlcplusWS/"]:
        with pytest.raises(InvalidStatus) as refused:
            async with connect(f"ws://{sim.host}:{sim.port}{path}", ping_interval=None, proxy=None):
                pass
        assert refused.value.response.status_code == 200
    assert sim.vc_page_fetches == 3 and sim.http_paths == ["/", "/", "/qlcplusWS/"]
    harness.mark(sim)


async def test_qlc_413_flavor_without_pings(fake_clock: FakeClock, harness: Harness) -> None:
    sim = await harness.sim(functions=FUNCTIONS, flavor="4.13")
    # The 4.13 flavor never answers a WebSocket ping, so a client relying on pings would hang up ...
    async with connect(sim.url, ping_interval=None, compression=None, proxy=None) as raw:
        pong = await raw.ping()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(pong, 0.2)
        await raw.send("QLC+API|getWidgetStatus|99")
        assert await raw.recv() == "QLC+API|getWidgetStatus|"
    assert sim.pings_received == 1 and sim.handshakes == 1
    harness.mark(sim)
    # ... while the driver keeps its session alive with getFunctionsNumber (that it never pings at
    # all is asserted on its connect() arguments in test_connection_arguments).
    driver = await harness.driver(sim, secret=None)
    await until(lambda: driver.health().status is Health.ONLINE)
    for _ in range(3):
        await beat(fake_clock, sim, driver)
    assert driver.health().status is Health.ONLINE and sim.handshakes == 2
    assert sim.pings_received == 1


async def test_qlc_4144_flavor_answers_pings(harness: Harness) -> None:
    sim = await harness.sim(functions=FUNCTIONS)
    async with connect(sim.url, ping_interval=None, compression=None, proxy=None) as raw:
        await asyncio.wait_for(await raw.ping(), 2.0)
    assert sim.pings_received == 1


# --------------------------------------------------------------------------- name problems
async def test_duplicate_and_missing_names_are_binding_errors(
    fake_clock: FakeClock, harness: Harness
) -> None:
    sim = await harness.sim(functions={1: "Gym Full", 2: "Gym Full", 3: "Gym Half", 4: "gym game "})
    events: list[DriverEvent] = []
    driver = await harness.driver(sim, events, watch={**WATCH, "function#9": AddressKind.RECALL}, secret=None)
    await until(lambda: driver.health().status is Health.ONLINE)
    errors = driver.binding_errors
    assert set(errors) == {"function:Gym Full", "function:Gym Game", "function:Gym Off", "function#9"}
    assert "2 functions named 'Gym Full' (ids 1, 2)" in errors["function:Gym Full"]
    # A near match is a hint, never a resolution (QLC+ names are case-sensitive).
    assert errors["function:Gym Game"] == "QLC+ has no function named 'Gym Game' (did you mean 'gym game '?)"
    assert errors["function:Gym Off"] == "QLC+ has no function named 'Gym Off'"
    assert errors["function#9"] == "QLC+ has no function with id 9"
    assert points(events) == [("function:Gym Half", False, True)]  # never guesses
    with pytest.raises(DeviceUnavailable, match="2 functions"):
        await driver.recall("function:Gym Full")
    # The show file is fixed: the next catalog refresh clears the errors.
    sim.functions = {1: "Gym Full", 3: "Gym Half", 4: "Gym Game", 5: "Gym Off", 9: "Spare"}
    await fake_clock.advance(5.0)
    await until(lambda: driver.binding_errors == {})
    cleared = [e for e in events if isinstance(e, BindingErrorEvent) and e.error is None]
    assert {e.address for e in cleared} == set(errors)


async def test_pipe_in_a_name_makes_the_list_unreadable(
    fake_clock: FakeClock, harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    sim = await harness.sim(functions={1: "Gym|Full", 2: "Gym Half"})
    events: list[DriverEvent] = []
    watch = {"function:Gym Half": AddressKind.RECALL, "function#2": AddressKind.RECALL}
    driver = await harness.driver(sim, events, watch=watch, secret=None)
    await until(lambda: driver.health().status is Health.DEGRADED)
    assert "contains '|'" in driver.health().detail
    assert "contains '|'" in driver.binding_errors["function:Gym Half"]
    assert ("function#2", False, True) in points(events)  # an explicit id is not a guess
    with pytest.raises(DeviceUnavailable):
        await driver.discover()
    # Unreadable is a steady state: not re-fetched (or re-logged) on every heartbeat.
    lists = sim.received.count(LIST)
    sim.functions = {1: "Gym Full", 2: "Gym Half"}  # renamed: the count does not change
    for _ in range(11):
        await beat(fake_clock, sim, driver)
    assert sim.received.count(LIST) == lists
    assert sum("contains '|'" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING) == 1
    await fake_clock.advance(5.0)  # the 12th beat refreshes and finds the fixed list
    await until(lambda: driver.health().status is Health.ONLINE)
    assert driver.binding_errors == {}


async def test_pipes_that_keep_the_field_count_even_are_caught(harness: Harness) -> None:
    """``Front|7|Back`` parses as ids 1 and 7: only the getFunctionsNumber cross-check reveals it."""
    sim = await harness.sim(functions={1: "Front|7|Back", 2: "Gym Half"})
    events: list[DriverEvent] = []
    watch = {name: AddressKind.RECALL for name in ["function:Front", "function:Back", "function:Gym Half"]}
    driver = await harness.driver(sim, events, watch=watch, secret=None)
    await until(lambda: driver.health().status is Health.DEGRADED)
    assert set(driver.binding_errors) == set(watch)
    assert all("contains '|'" in error for error in driver.binding_errors.values())
    with pytest.raises(DeviceUnavailable):
        await driver.recall("function:Back")  # would have sent setFunctionStatus|7|1
    assert not any(f.startswith("QLC+API|setFunctionStatus") for f in sim.received)
    assert points(events) == []


async def test_watch_changes_resolve_at_once(
    online: tuple[QlcWsDriver, list[DriverEvent]], sim: QlcWsSimulator
) -> None:
    driver, events = online
    await sim.external_set_function(5, True)
    driver.watch({"function:Color Chase": AddressKind.RECALL, "function:Nope": AddressKind.RECALL})
    await until(lambda: ("function:Color Chase", True, True) in points(events))
    assert set(driver.binding_errors) == {"function:Nope"}
    driver.watch(WATCH)
    assert driver.binding_errors == {}
