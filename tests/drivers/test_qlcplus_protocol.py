"""QLC+ WebSocket wire format (pure), registry wiring and the standalone simulator entry points."""

from __future__ import annotations

import asyncio
import re
import socket
import time

import pytest
from websockets.asyncio.client import connect

from automation_server.drivers.base import Driver, DriverConfigError, DriverContext, EmptyConfig
from automation_server.drivers.common.osc import encode
from automation_server.drivers.qlcplus.osc import QlcOscConfig, QlcOscDriver
from automation_server.drivers.qlcplus.protocol import (
    FORBIDDEN,
    READ_COMMANDS,
    ApiReply,
    FunctionPush,
    GmPush,
    QlcProtocolError,
    api_request,
    gm_command,
    level_to_gm,
    parse_count,
    parse_frame,
    parse_function_list,
    parse_function_status,
    resolve_function,
    set_function_status,
)
from automation_server.drivers.qlcplus.ws import QlcWsConfig, QlcWsDriver
from automation_server.drivers.registry import load_registry
from automation_server.simulators import qlcplus_osc, qlcplus_ws


# --------------------------------------------------------------------------- building requests
def test_requests_are_allowlisted_and_integer_only() -> None:
    assert api_request("getFunctionsList") == "QLC+API|getFunctionsList"
    assert api_request("getFunctionStatus", 12) == "QLC+API|getFunctionStatus|12"
    assert set_function_status(3, True) == "QLC+API|setFunctionStatus|3|1"
    assert set_function_status(3, False) == "QLC+API|setFunctionStatus|3|0"
    assert gm_command(0) == "GM_VALUE|0" and gm_command(255) == "GM_VALUE|255"
    for forbidden in sorted(FORBIDDEN | {"setFunctionStatus", "getWidgetStatus", "getChannelsValues"}):
        with pytest.raises(ValueError):
            api_request(forbidden)
    assert not FORBIDDEN & READ_COMMANDS
    for bad in (1.0, True, -1, "3"):
        with pytest.raises(TypeError):
            api_request("getFunctionStatus", bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            set_function_status(bad, True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        set_function_status(1, 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gm_command(256)  # 4.x would wrap it to 0 (blackout)
    with pytest.raises(TypeError):
        gm_command(80.5)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("level", "gm"),
    [(0.0, 0), (1.0, 255), (0.5, 128), (0.25, 64), (1 / 255, 1), (1.5, 255), (-0.1, 0)],
)
def test_level_to_grand_master(level: float, gm: int) -> None:
    assert level_to_gm(level) == gm


def test_level_to_grand_master_rejects_non_finite() -> None:
    for bad in (float("nan"), float("inf")):
        with pytest.raises(ValueError):
            level_to_gm(bad)


# --------------------------------------------------------------------------- parsing frames
def test_parse_frame() -> None:
    assert parse_frame("QLC+API|getFunctionsNumber|4") == ApiReply("getFunctionsNumber", ("4",))
    assert parse_frame("QLC+API|getFunctionsList") == ApiReply("getFunctionsList", ())
    assert parse_frame("QLC+API|foo|") == ApiReply("foo", ("",))
    assert parse_frame("FUNCTION|7|Running") == FunctionPush(7, True)
    assert parse_frame("FUNCTION|7|Stopped") == FunctionPush(7, False)
    assert parse_frame("GM_VALUE|128|50%") == GmPush(128)
    for ignored in [
        "FUNCTION|x|Running",
        "FUNCTION|7|Paused",
        "FUNCTION|7",
        "GM_VALUE|300|x",
        "GM_VALUE|-1",
        "10|SLIDER|128|50%",
        "ALERT|hello",
        "",
        "QLC+API",
    ]:
        assert parse_frame(ignored) is None, ignored


def test_parse_function_list() -> None:
    assert parse_function_list(()) == {}
    assert parse_function_list(("",)) == {}
    assert parse_function_list(("0", "Full", "5", "Half")) == {0: "Full", 5: "Half"}
    with pytest.raises(QlcProtocolError, match=r"contains '\|'"):
        parse_function_list(("1", "Gym", "Full", "2", "Half"))  # "Gym|Full": odd count
    with pytest.raises(QlcProtocolError, match=r"contains '\|'"):
        parse_function_list(("1", "A", "B", "2"))  # even count, but "B" sits where an id belongs
    with pytest.raises(QlcProtocolError, match="twice"):
        parse_function_list(("1", "A", "1", "B"))


def test_function_list_is_checked_against_the_count() -> None:
    """``Front|7|Back`` keeps the field count even and puts digits where an id belongs: only the
    ``getFunctionsNumber`` count reveals it (every extra ``|`` adds entries)."""
    payload = ("1", "Front", "7", "Back", "2", "Gym Half")  # {1: "Front|7|Back", 2: "Gym Half"}
    assert parse_function_list(payload) == {1: "Front", 7: "Back", 2: "Gym Half"}  # looks fine alone
    with pytest.raises(QlcProtocolError, match=r"contains '\|'.*3 entries.*reports 2"):
        parse_function_list(payload, expected=2)
    with pytest.raises(QlcProtocolError, match="reports 2"):
        parse_function_list(("10", "Wash", "99", "Gym Full", "11", "Gym Half"), expected=2)
    assert parse_function_list(("0", "Full", "5", "Half"), expected=2) == {0: "Full", 5: "Half"}
    assert parse_function_list((), expected=0) == {}


def test_parse_count_and_status() -> None:
    assert parse_count(("12",)) == 12
    for bad in [(), ("",), ("x",), ("-1",)]:
        with pytest.raises(QlcProtocolError):
            parse_count(bad)
    assert parse_function_status(("Running",)) is True
    assert parse_function_status(("Stopped",)) is False
    assert parse_function_status(("Undefined",)) is None
    with pytest.raises(QlcProtocolError):
        parse_function_status(())


def test_name_resolution_never_guesses() -> None:
    catalog = {0: "Full", 1: "Half Court", 2: "Half Court", 3: "Wash", 4: "WASH", 5: "Gym Off "}
    assert resolve_function("function:Full", catalog).function_id == 0
    # QLC+ names are case-sensitive: two names that differ only in case are two unique names.
    assert resolve_function("function:Wash", catalog).function_id == 3
    assert resolve_function("function:WASH", catalog).function_id == 4
    ambiguous = resolve_function("function:Half Court", catalog)
    assert ambiguous.function_id is None and "2 functions named 'Half Court' (ids 1, 2)" in (
        ambiguous.error or ""
    )
    missing = resolve_function("function:Nope", catalog)
    assert missing.function_id is None and missing.error == "QLC+ has no function named 'Nope'"
    # A near match (case, surrounding spaces) is a hint in the error, never a resolution.
    near = resolve_function("function:gym off", catalog)
    assert near.function_id is None
    assert near.error == "QLC+ has no function named 'gym off' (did you mean 'Gym Off '?)"
    both = resolve_function("function:wash", catalog)
    assert both.function_id is None and "(did you mean 'WASH' or 'Wash'?)" in (both.error or "")
    assert resolve_function("function#3", catalog).function_id == 3
    assert resolve_function("function#9", catalog).error == "QLC+ has no function with id 9"
    assert resolve_function("function#9", None).function_id == 9  # explicit ids survive an unreadable list
    assert "unreadable" in (resolve_function("function:Full", None).error or "")
    assert resolve_function("gm", catalog).function_id is None


# --------------------------------------------------------------------------- wiring
def test_registry_builds_both_drivers_without_a_loop() -> None:
    registry = load_registry(include_entry_points=False)
    ws_cls, osc_cls = registry.get("qlcplus.ws"), registry.get("qlcplus.osc")
    assert ws_cls is QlcWsDriver and osc_cls is QlcOscDriver
    ws_driver = ws_cls("qlc_ws", QlcWsConfig(url="ws://192.0.2.1:9999/qlcplusWS"), DriverContext())
    osc_driver = osc_cls("qlc_osc", QlcOscConfig(host="192.0.2.1"), DriverContext())
    assert isinstance(ws_driver, Driver) and isinstance(osc_driver, Driver)
    assert "s3cret" not in repr(DriverContext(secret="s3cret"))


def test_drivers_reject_the_wrong_config_model() -> None:
    with pytest.raises(DriverConfigError):
        QlcWsDriver("qlc_ws", EmptyConfig())
    with pytest.raises(DriverConfigError):
        QlcOscDriver("qlc_osc", EmptyConfig())


class Output:
    """Accumulates captured stdout (``readouterr`` consumes what it returns)."""

    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys
        self.text = ""

    async def wait_for(self, needle: str, within: float = 5.0) -> str:
        deadline = time.monotonic() + within
        while True:
            self.text += self.capsys.readouterr().out
            if needle in self.text:
                return self.text
            if time.monotonic() > deadline:
                raise AssertionError(f"{needle!r} not printed; got {self.text!r}")
            await asyncio.sleep(0.005)


async def test_standalone_ws_simulator(capsys: pytest.CaptureFixture[str]) -> None:
    output = Output(capsys)
    task = asyncio.create_task(qlcplus_ws.serve("127.0.0.1", 0))
    try:
        text = await output.wait_for("Color Chase")
        url = re.search(r"ws://\S+/qlcplusWS", text)
        assert url is not None and "no auth" in text
        async with connect(url.group(0), ping_interval=None, compression=None, proxy=None) as ws:
            await ws.send("QLC+API|getFunctionsNumber")
            assert await ws.recv() == "QLC+API|getFunctionsNumber|5"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_standalone_osc_simulator(capsys: pytest.CaptureFixture[str]) -> None:
    output = Output(capsys)
    task = asyncio.create_task(qlcplus_osc.serve("127.0.0.1", 0))
    try:
        match = re.search(r"udp://127\.0\.0\.1:(\d+)", await output.wait_for("udp://"))
        assert match is not None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(encode("/look/full", 1.0), ("127.0.0.1", int(match.group(1))))
            text = await output.wait_for("/look/full")
        assert "input channel" in text
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
