"""The X32 protocol simulator (architecture §5.5): replies, no echo to the sender, ``/xremote`` slots and
TTL, ``/node``, ``/load``, packet loss, and the ``automation-server simulate x32`` entry point."""

from __future__ import annotations

import asyncio
import logging
import random
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from automation_server.clock import FakeClock
from automation_server.core.mapping import float32, x32_quantize, x32_step
from automation_server.drivers.common.osc import OscMessage, decode, encode
from automation_server.simulators import SIMULATORS
from automation_server.simulators.x32 import X32Simulator, default_state, serve


# ---------------------------------------------------------------------- helpers
class _Client(asyncio.DatagramProtocol):
    """A raw OSC client: one connected socket, every decoded reply in ``inbox``."""

    def __init__(self) -> None:
        self.inbox: list[OscMessage] = []
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.DatagramTransport)
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        message = decode(data)
        if message is not None:
            self.inbox.append(message)

    def send(self, address: str, *args: int | float | str) -> None:
        assert self.transport is not None
        self.transport.sendto(encode(address, *args))

    @property
    def sockname(self) -> tuple[str, int]:
        assert self.transport is not None
        name = self.transport.get_extra_info("sockname")
        return (name[0], name[1])

    def got(self, address: str) -> list[OscMessage]:
        return [m for m in self.inbox if m.address == address]


async def until(predicate: Callable[[], bool], within: float = 2.0) -> None:
    """Poll with tiny real sleeps (socket I/O on loopback); fake time does not move."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.001)


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0.001)


@pytest.fixture
async def sim(fake_clock: FakeClock) -> AsyncIterator[X32Simulator]:
    simulator = X32Simulator(clock=fake_clock, rng=random.Random(7))
    await simulator.start()
    yield simulator
    await simulator.stop()


@pytest.fixture
async def connect(sim: X32Simulator) -> AsyncIterator[Callable[[], Awaitable[_Client]]]:
    clients: list[_Client] = []

    async def factory() -> _Client:
        loop = asyncio.get_running_loop()
        _, client = await loop.create_datagram_endpoint(_Client, remote_addr=sim.address)
        clients.append(client)
        return client

    yield factory
    for client in clients:
        if client.transport is not None:
            client.transport.close()
    await asyncio.sleep(0)


# ---------------------------------------------------------------------- tests
def test_default_state_covers_the_driver_allowlist() -> None:
    state = default_state()
    assert state["/ch/32/mix/fader"] == x32_quantize(0.75) and x32_step(state["/ch/32/mix/fader"]) == 767
    assert state["/main/m/mix/on"] == 1 and state["/dca/8/on"] == 1 and state["/config/mute/6"] == 0
    assert state["/bus/16/config/name"] == "" and "/mtx/06/mix/fader" in state and "/fxrtn/08/mix/on" in state
    assert "/ch/33/mix/fader" not in state and "/dca/9/on" not in state


def test_constructor_validates_options() -> None:
    with pytest.raises(ValueError):
        X32Simulator(loss=1.0)
    with pytest.raises(ValueError):
        X32Simulator(xremote_ttl_s=0)


async def test_identity_replies(sim: X32Simulator, connect: Callable[[], Awaitable[_Client]]) -> None:
    client = await connect()
    for probe in ("/info", "/xinfo", "/status"):
        client.send(probe)
    await until(lambda: len(client.inbox) == 3)
    assert client.got("/info")[0].args == ("V2.05", "osc-server", "X32", "4.06")
    assert client.got("/xinfo")[0].args == ("127.0.0.1", "X32-SIM", "X32", "4.06")
    assert client.got("/status")[0].args == ("active", "127.0.0.1", "osc-server")


async def test_get_set_quantizes_and_ignores_type_mismatch(
    sim: X32Simulator, connect: Callable[[], Awaitable[_Client]]
) -> None:
    client = await connect()
    client.send("/ch/01/mix/fader", 0.5)  # off-grid: stored on the 1024-step grid
    client.send("/ch/01/mix/fader", 1)  # ,i to a fader: ignored
    client.send("/ch/01/mix/on", 0.0)  # ,f to a switch: ignored
    client.send("/ch/01/config/name", "A very long channel name")
    client.send("/ch/01/mix/fader")
    client.send("/ch/01/config/name")
    await until(lambda: len(client.inbox) == 2)
    fader, name = client.got("/ch/01/mix/fader")[0], client.got("/ch/01/config/name")[0]
    assert isinstance(fader.first, float) and fader.first == float32(512 / 1023)
    assert name.first == "A very long "  # 12 characters
    assert sim.state["/ch/01/mix/on"] == 1
    client.send("/ch/99/mix/fader")  # unknown address: silence
    client.send("/-action/initall")  # never modelled
    await settle()
    assert len(client.inbox) == 2


async def test_set_is_pushed_to_other_subscribers_but_never_echoed(
    sim: X32Simulator, connect: Callable[[], Awaitable[_Client]]
) -> None:
    a, b, c = await connect(), await connect(), await connect()
    a.send("/xremote")
    b.send("/xremote")
    await until(lambda: len(sim.subscribers()) == 2)
    b.send("/main/st/mix/on", 0)
    await until(lambda: bool(a.got("/main/st/mix/on")))
    await settle()
    assert a.got("/main/st/mix/on")[0].args == (0,)
    assert not b.got("/main/st/mix/on"), "the sender must not get its own SET back"
    assert not c.inbox, "a client without /xremote gets nothing"
    b.send("/main/st/mix/on", 0)  # unchanged: nothing is pushed
    await settle()
    assert len(a.got("/main/st/mix/on")) == 1


async def test_xremote_ttl_expiry_and_renewal(
    sim: X32Simulator, fake_clock: FakeClock, connect: Callable[[], Awaitable[_Client]]
) -> None:
    client = await connect()
    client.send("/xremote")
    await until(lambda: client.sockname in sim.subscribers())
    await fake_clock.advance(9.9)
    sim.set_external("/dca/1/fader", 0.25)
    await until(lambda: bool(client.got("/dca/1/fader")))
    await fake_clock.advance(0.2)  # 10.1 s after the only /xremote
    assert client.sockname not in sim.subscribers()
    sim.set_external("/dca/1/fader", 0.5)
    await settle()
    assert len(client.got("/dca/1/fader")) == 1
    client.send("/xremote")  # renewal
    await until(lambda: client.sockname in sim.subscribers())
    sim.set_external("/dca/1/fader", 0.6)
    await until(lambda: len(client.got("/dca/1/fader")) == 2)


async def test_only_four_xremote_slots(
    sim: X32Simulator, fake_clock: FakeClock, connect: Callable[[], Awaitable[_Client]]
) -> None:
    clients = [await connect() for _ in range(5)]
    for client in clients[:4]:
        client.send("/xremote")
    await until(lambda: len(sim.subscribers()) == 4)
    clients[4].send("/xremote")
    await settle()
    assert clients[4].sockname not in sim.subscribers()
    sim.set_external("/main/st/mix/fader", 0.1)
    await until(lambda: all(c.got("/main/st/mix/fader") for c in clients[:4]))
    await settle()
    assert not clients[4].inbox, "a fifth client is silently ignored"
    await fake_clock.advance(10.5)  # the four leases expire
    clients[4].send("/xremote")
    await until(lambda: clients[4].sockname in sim.subscribers())


async def test_node_reply_uses_the_slashless_address(
    sim: X32Simulator, connect: Callable[[], Awaitable[_Client]]
) -> None:
    raw: list[bytes] = []

    class Raw(_Client):
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            raw.append(data)
            super().datagram_received(data, addr)

    loop = asyncio.get_running_loop()
    transport, client = await loop.create_datagram_endpoint(Raw, remote_addr=sim.address)
    try:
        sim.state["/dca/1/config/name"] = "MICS"
        client.send("/node", "dca/1/config")
        await until(lambda: bool(raw))
        assert raw[0].startswith(b"node\x00\x00\x00\x00")
        assert client.inbox[0].address == "/node" and client.inbox[0].first == '/dca/1/config "MICS"\n'
    finally:
        transport.close()
        await asyncio.sleep(0)


async def test_load_scene_and_snippet_status(fake_clock: FakeClock) -> None:
    sim = X32Simulator(
        clock=fake_clock, scenes={5: {"/main/st/mix/fader": 0.25, "/ch/01/mix/on": 0}}, snippets={}
    )
    await sim.start()
    loop = asyncio.get_running_loop()
    transport, client = await loop.create_datagram_endpoint(_Client, remote_addr=sim.address)
    try:
        client.send("/load", "scene", 5)
        client.send("/load", "snippet", 1)  # no snippets defined: fails
        await until(lambda: len(client.got("/load")) == 2)
        assert [m.args for m in client.got("/load")] == [("scene", 1), ("snippet", 0)]
        assert x32_step(sim.state["/main/st/mix/fader"]) == x32_step(0.25)
        assert sim.state["/ch/01/mix/on"] == 0 and sim.state["/-show/prepos/current"] == 5
        client.inbox.clear()
        client.send("/load", "scene", 6)  # empty slot
        client.send("/load", "libchan", 1)  # not modelled: fails
        client.send("/load", "scene", 100)  # out of range
        await until(lambda: len(client.inbox) == 3)
        assert [m.first for m in client.inbox] == ["scene", "libchan", "scene"]
        assert all(m.args[1] == 0 for m in client.inbox)
    finally:
        transport.close()
        await sim.stop()


async def test_load_pushes_only_when_configured(fake_clock: FakeClock) -> None:
    sim = X32Simulator(clock=fake_clock, push_on_load=True)
    sim.scenes = {1: {"/dca/2/fader": 0.1}}
    await sim.start()
    loop = asyncio.get_running_loop()
    transport, client = await loop.create_datagram_endpoint(_Client, remote_addr=sim.address)
    try:
        client.send("/xremote")
        client.send("/load", "scene", 1)
        await until(lambda: bool(client.got("/dca/2/fader")) and bool(client.got("/load")))
    finally:
        transport.close()
        await sim.stop()


def _osc_string(raw: bytes) -> bytes:
    raw += b"\x00"
    return raw + b"\x00" * (-len(raw) % 4)


async def test_non_ascii_names_are_ignored(
    sim: X32Simulator, connect: Callable[[], Awaitable[_Client]], caplog: pytest.LogCaptureFixture
) -> None:
    client = await connect()
    assert client.transport is not None
    name = "/ch/01/config/name"
    # Hand-built: our encoder refuses non-ASCII, but another client's software may send UTF-8.
    client.transport.sendto(_osc_string(name.encode()) + _osc_string(b",s") + _osc_string("Café".encode()))
    client.send(name)
    await until(lambda: bool(client.got(name)))
    assert sim.state[name] == "" and client.got(name)[0].first == "", "the name stays readable"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    with pytest.raises(TypeError):
        sim.set_external(name, "Café")
    with pytest.raises(TypeError):
        sim.set_external(name, "tab\there")
    sim.set_external(name, "Pulpit")
    assert sim.state[name] == "Pulpit"


async def test_drop_replies_for_suppresses_replies_but_not_pushes(
    sim: X32Simulator, connect: Callable[[], Awaitable[_Client]]
) -> None:
    a, b = await connect(), await connect()
    a.send("/xremote")
    await until(lambda: len(sim.subscribers()) == 1)
    sim.drop_replies_for.add("/main/st/mix/fader")
    a.send("/main/st/mix/fader")
    a.send("/info")
    await until(lambda: bool(a.got("/info")))
    await settle()
    assert not a.got("/main/st/mix/fader"), "the GET reply is dropped"
    b.send("/main/st/mix/fader", 0.25)
    await until(lambda: bool(a.got("/main/st/mix/fader")))  # pushes still reach subscribers


async def test_set_external_validates(sim: X32Simulator) -> None:
    with pytest.raises(KeyError):
        sim.set_external("/ch/40/mix/fader", 0.5)
    with pytest.raises(TypeError):
        sim.set_external("/ch/01/mix/on", "ON")
    sim.set_external("/ch/01/mix/on", False)
    assert sim.state["/ch/01/mix/on"] == 0


async def test_packet_loss_is_applied_in_both_directions(fake_clock: FakeClock) -> None:
    sim = X32Simulator(clock=fake_clock, loss=0.5, rng=random.Random(3))
    await sim.start()
    loop = asyncio.get_running_loop()
    transport, client = await loop.create_datagram_endpoint(_Client, remote_addr=sim.address)
    try:
        for _ in range(200):
            client.send("/info")
        await settle()
        received, answered = len(sim.received), len(client.inbox)
        assert 60 < received < 140, received
        assert answered < received and answered > 20
    finally:
        transport.close()
        await sim.stop()


async def test_restart_reuses_the_port_and_forgets_subscribers(
    sim: X32Simulator, connect: Callable[[], Awaitable[_Client]]
) -> None:
    client = await connect()
    client.send("/xremote")
    await until(lambda: bool(sim.subscribers()))
    port = sim.port
    await sim.stop()
    assert not sim.running and not sim.clients
    await sim.start()
    assert sim.port == port and sim.subscribers() == []
    client.send("/info")
    await until(lambda: bool(client.got("/info")))


async def test_serve_runs_until_cancelled(capsys: pytest.CaptureFixture[str]) -> None:
    task = asyncio.create_task(serve(port=0))
    await until(lambda: "listening on udp://" in capsys.readouterr().out or task.done(), within=5)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_cli_simulate_x32_answers_info() -> None:
    """``automation-server simulate x32 --port N`` serves the real protocol (separate process)."""
    assert SIMULATORS["x32"] == "automation_server.simulators.x32:serve"
    port = _free_udp_port()
    command = [sys.executable, "-m", "automation_server", "simulate", "x32", "--port", str(port)]
    with (
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc,  # noqa: S603
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock,
    ):
        try:
            sock.settimeout(0.2)
            reply: OscMessage | None = None
            deadline = time.monotonic() + 20
            while reply is None and time.monotonic() < deadline and proc.poll() is None:
                sock.sendto(encode("/info"), ("127.0.0.1", port))
                try:
                    reply = decode(sock.recv(1024))
                except TimeoutError:
                    continue
            assert reply is not None and reply.address == "/info", proc.poll()
            assert reply.args[2] == "X32"
        finally:
            proc.terminate()
            proc.communicate(timeout=10)
