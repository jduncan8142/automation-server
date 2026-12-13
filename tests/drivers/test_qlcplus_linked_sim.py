"""``simulate qlcplus``: one simulated QLC+ (OSC input + web API, linked) built from a site seed
(Wave 4 F30). The real ``qlcplus.osc`` and ``qlcplus.ws`` drivers run against it the way the site
pack wires them: commands over OSC, confirmation through the web API's read-back."""

from __future__ import annotations

import asyncio
import base64
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from automation_server.db.seed import load_seed_file
from automation_server.drivers.base import (
    AddressKind,
    DeviceUnavailable,
    DriverContext,
    DriverEvent,
    Health,
    PointEvent,
)
from automation_server.drivers.common.osc import encode
from automation_server.drivers.qlcplus.osc import QlcOscConfig, QlcOscDriver
from automation_server.drivers.qlcplus.ws import QlcWsConfig, QlcWsDriver
from automation_server.simulators import SIMULATORS
from automation_server.simulators.qlcplus import DEMO_SHOW, QlcPlusSimulator, show_from_seed

SEED = Path(__file__).resolve().parents[2] / "examples" / "sample-site" / "seed.toml"
PASSWORD = "linked-sim-pw"
LOOKS = ["function:Gym Full", "function:Gym Half", "function:Gym Game", "function:Gym Off"]
FULL, HALF = "/show/look/gym-full", "/show/look/gym-half"


async def until(predicate: Callable[[], bool], within: float = 5.0) -> None:
    deadline = time.monotonic() + within
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


def reports(events: list[DriverEvent]) -> list[tuple[str, object, bool]]:
    return [(e.address, e.value, e.confirmed) for e in events if isinstance(e, PointEvent)]


def test_the_show_comes_from_the_seed() -> None:
    show = show_from_seed(load_seed_file(SEED))
    assert dict(show.functions) == {0: "Gym Full", 1: "Gym Half", 2: "Gym Game", 3: "Gym Off"}
    assert show.frames == ((FULL, HALF, "/show/look/gym-game", "/show/look/gym-off"),)
    assert dict(show.buttons) == {FULL: 0, HALF: 1, "/show/look/gym-game": 2, "/show/look/gym-off": 3}
    assert show.gm_paths == {"/gym/master"}
    assert show.username == "automation"
    assert show_from_seed(load_seed_file(SEED), gm_paths=["/gm"]).gm_paths == {"/gm"}


def test_a_seed_without_qlcplus_devices_is_refused() -> None:
    demo = load_seed_file(SEED.parents[1] / "demo" / "seed.toml")
    with pytest.raises(ValueError, match=r"no qlcplus\.osc or qlcplus\.ws device"):
        show_from_seed(demo)


@pytest.fixture
async def linked() -> AsyncIterator[tuple[QlcPlusSimulator, QlcOscDriver, QlcWsDriver, list[DriverEvent]]]:
    sim = QlcPlusSimulator(show_from_seed(load_seed_file(SEED)), password=PASSWORD)
    await sim.start()
    events: list[DriverEvent] = []
    ws = QlcWsDriver(
        "qlc_ws", QlcWsConfig(url=sim.ws.url, username="automation"), DriverContext(secret=PASSWORD)
    )
    ws.watch(dict.fromkeys(LOOKS, AddressKind.RECALL))
    osc = QlcOscDriver("qlc_osc", QlcOscConfig(host="127.0.0.1", port=sim.osc.port))
    await ws.start(events.append)
    await osc.start(lambda _event: None)
    try:
        await until(lambda: ws.health().status is Health.ONLINE)
        yield sim, osc, ws, events
    finally:
        await osc.stop()
        await ws.stop()
        await sim.stop()


async def recall(osc: QlcOscDriver, path: str) -> None:
    """``recall`` once the driver's socket is open (``start()`` never waits for it)."""
    deadline = time.monotonic() + 5
    while True:
        try:
            await osc.recall(path)
            return
        except DeviceUnavailable:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.01)


async def test_osc_commands_are_confirmed_through_the_web_api(
    linked: tuple[QlcPlusSimulator, QlcOscDriver, QlcWsDriver, list[DriverEvent]],
) -> None:
    sim, osc, _ws, events = linked
    await recall(osc, FULL)  # the VC Toggle button starts "Gym Full"; the web API pushes it
    await until(lambda: ("function:Gym Full", True, True) in reports(events))
    assert sim.ws.running == {0} and sim.osc.active == FULL
    events.clear()
    await recall(osc, HALF)  # the Solo Frame releases Full
    await until(lambda: ("function:Gym Half", True, True) in reports(events))
    assert ("function:Gym Full", False, True) in reports(events)
    assert sim.ws.running == {1}


async def test_a_desk_side_stop_turns_the_button_off(
    linked: tuple[QlcPlusSimulator, QlcOscDriver, QlcWsDriver, list[DriverEvent]],
) -> None:
    """The next pulse must start the look again, not toggle an already-stopped look "off"."""
    sim, osc, _ws, events = linked
    await recall(osc, HALF)
    await until(lambda: sim.ws.running == {1})
    await sim.ws.external_set_function(1, False)  # stopped at the lighting PC
    assert sim.osc.active is None
    events.clear()
    await recall(osc, HALF)
    await until(lambda: ("function:Gym Half", True, True) in reports(events))
    assert sim.ws.running == {1} and sim.osc.active == HALF


async def test_the_grand_master_input_sets_the_web_api_grand_master(
    linked: tuple[QlcPlusSimulator, QlcOscDriver, QlcWsDriver, list[DriverEvent]],
) -> None:
    sim, osc, _ws, _events = linked
    await until(lambda: sim.osc.port != 0)
    await osc.set_level("/gym/master", 0.5)
    await until(lambda: sim.ws.grand_master == 127)  # (char)(255 * 0.5)


async def test_quick_presses_never_interleave() -> None:
    sim = QlcPlusSimulator(DEMO_SHOW)
    await sim.start()
    try:
        sim.osc.external_press("/look/full")
        sim.osc.external_press("/look/half")
        sim.osc.external_press("/look/game")
        assert sim.ws.running == {2} and sim.osc.active == "/look/game"
        await asyncio.sleep(0.01)  # the pushes go out; nothing flips back
        assert sim.ws.running == {2} and sim.osc.active == "/look/game"
    finally:
        await sim.stop()


def _free_port(kind: int) -> int:
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_cli_simulate_qlcplus_serves_the_seed_show(tmp_path: Path) -> None:
    """``automation-server simulate qlcplus --seed FILE`` (separate process): the web API lists the
    seed's functions behind Basic auth, and an OSC pulse on a look's path starts its function."""
    assert SIMULATORS["qlcplus"] == "automation_server.simulators.qlcplus:serve"
    osc_port, ws_port = _free_port(socket.SOCK_DGRAM), _free_port(socket.SOCK_STREAM)
    password_file = tmp_path / "qlc_web_password"
    password_file.write_text(PASSWORD + "\n")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "automation_server", "simulate", "qlcplus", "--seed", str(SEED),
        "--osc-port", str(osc_port), "--ws-port", str(ws_port), "--password-file", str(password_file),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    auth = "Basic " + base64.b64encode(f"automation:{PASSWORD}".encode()).decode()
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                ws = await connect(
                    f"ws://127.0.0.1:{ws_port}/qlcplusWS", additional_headers={"Authorization": auth}
                )
                break
            except OSError:
                assert proc.returncode is None and time.monotonic() < deadline
                await asyncio.sleep(0.05)
        async with ws:
            await ws.send("QLC+API|getFunctionsList")
            listing = await asyncio.wait_for(ws.recv(), 5)
            assert listing == "QLC+API|getFunctionsList|0|Gym Full|1|Gym Half|2|Gym Game|3|Gym Off"
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.sendto(encode("/show/look/gym-game", 1.0), ("127.0.0.1", osc_port))
                udp.sendto(encode("/show/look/gym-game", 0.0), ("127.0.0.1", osc_port))
            assert await asyncio.wait_for(ws.recv(), 5) == "FUNCTION|2|Running"
    finally:
        if proc.returncode is None:
            proc.terminate()
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
    text = out.decode()
    assert "Solo Frame 1:" in text and "/show/look/gym-game (QLC+ input channel" in text
    assert "Grand Master: /gym/master" in text
