"""Live protocol: client message parsing (discriminated union) and server message builders."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from automation_server.core.model import CommandOp, Section, Theme
from automation_server.core.state import ControlState, LookIssue, LookNote, Status
from automation_server.drivers.base import DeviceHealth, Health
from automation_server.live.protocol import (
    MAX_CLIENT_MESSAGE_BYTES,
    ActivityMsg,
    CmdMsg,
    ElevationMsg,
    HelloMsg,
    PingMsg,
    ProtocolError,
    ReloadMsg,
    ThemeMsg,
    ack_message,
    dump,
    error_message,
    health_message,
    parse_client_message,
    snapshot_message,
    state_message,
)


def test_hello_ping_activity() -> None:
    hello = parse_client_message('{"type":"hello","build":"0.1.0","section":"advanced"}')
    assert isinstance(hello, HelloMsg) and hello.section is Section.ADVANCED
    assert isinstance(parse_client_message('{"type":"hello"}'), HelloMsg)
    assert isinstance(parse_client_message(b'{"type":"ping"}'), PingMsg)
    assert isinstance(parse_client_message({"type": "activity"}), ActivityMsg)


def test_cmd_set_level() -> None:
    cmd = parse_client_message('{"type":"cmd","id":17,"control":"gym.volume","op":"set","value":0.62}')
    assert isinstance(cmd, CmdMsg)
    assert cmd.id == 17 and cmd.control == "gym.volume" and cmd.op is CommandOp.SET and cmd.value == 0.62


def test_integer_one_is_a_level_not_a_mute() -> None:
    cmd = parse_client_message('{"type":"cmd","id":1,"control":"gym.volume","op":"set","value":1}')
    assert isinstance(cmd, CmdMsg)
    assert cmd.value == 1.0 and type(cmd.value) is float
    mute = parse_client_message('{"type":"cmd","id":2,"control":"gym.mute","op":"set","value":true}')
    assert isinstance(mute, CmdMsg) and mute.value is True


def test_cmd_select_and_toggle() -> None:
    sel = parse_client_message('{"type":"cmd","id":3,"control":"gym.lights","op":"select","value":"full"}')
    assert isinstance(sel, CmdMsg) and sel.value == "full"
    tog = parse_client_message('{"type":"cmd","id":4,"control":"gym.mute","op":"toggle"}')
    assert isinstance(tog, CmdMsg) and tog.value is None


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '{"type":"nope"}',
        '{"type":"ping","extra":1}',
        '{"type":"hello","section":"root"}',
        '{"type":"cmd","id":-1,"control":"a","op":"set","value":0.5}',
        '{"type":"cmd","id":1,"control":"A B","op":"set","value":0.5}',
        '{"type":"cmd","id":1,"control":"a","op":"launch","value":0.5}',
        '{"type":"cmd","id":1,"control":"a","op":"set"}',
        '{"type":"cmd","id":1,"control":"a","op":"set","value":"loud"}',
        '{"type":"cmd","id":1,"control":"a","op":"select","value":0.5}',
        '{"type":"cmd","id":1,"control":"a","op":"toggle","value":true}',
        '{"type":"cmd","id":1,"control":"a","op":"set","value":1e999}',
        '{"type":"cmd","id":"1","control":"a","op":"set","value":0.5}',
        "[]",
    ],
)
def test_invalid_frames_raise_protocol_error(raw: str) -> None:
    with pytest.raises(ProtocolError) as info:
        parse_client_message(raw)
    assert isinstance(info.value, ValidationError)
    assert info.value.errors()


def test_oversize_frame_is_rejected_before_parsing() -> None:
    raw = json.dumps({"type": "hello", "build": "x" * MAX_CLIENT_MESSAGE_BYTES})
    with pytest.raises(ProtocolError) as info:
        parse_client_message(raw)
    assert info.value.errors()[0]["type"] == "message_too_large"


def test_state_and_snapshot_builders() -> None:
    state = ControlState(value=0.5, status=Status.PENDING, available=True, origin="c42", seq=9)
    msg = json.loads(dump(state_message("gym.volume", state)))
    assert msg == {
        "type": "state",
        "control": "gym.volume",
        "value": 0.5,
        "status": "pending",
        "available": True,
        "origin": "c42",
        "seq": 9,
        "error": None,
        "other": False,
        "mixed": False,
    }
    # a panel view of a hidden live look: the sentinel, never the key; a mixed ERROR says so
    hidden = ControlState(value=None, status=Status.CONFIRMED, other=True, seq=3)
    assert json.loads(dump(state_message("gym.lights", hidden)))["other"] is True
    mixed = ControlState(
        value="full", status=Status.ERROR, note=LookNote(LookIssue.SEVERAL_RUNNING, ("full", "half")), seq=4
    )
    sent = json.loads(dump(state_message("gym.lights", mixed)))
    assert sent["mixed"] is True and "note" not in sent and "half" not in json.dumps(sent)
    snap = json.loads(
        dump(
            snapshot_message(
                build="0.1.0",
                now_ms=1792345678901,
                states={"gym.volume": state, "gym.mute": ControlState(value=True, seq=2)},
                health={"x32": DeviceHealth(Health.ONLINE)},
                elevation_active=True,
                elevation_expires_in=118.7,
            )
        )
    )
    assert snap["type"] == "snapshot" and snap["now"] == 1792345678901
    assert snap["state"]["gym.mute"]["value"] is True
    assert snap["health"] == {"x32": {"status": "online", "detail": ""}}
    assert snap["elevation"] == {"active": True, "expires_in": 118}


def test_other_server_messages() -> None:
    assert json.loads(dump(health_message("x32", DeviceHealth(Health.OFFLINE, "no reply")))) == {
        "type": "health",
        "device": "x32",
        "status": "offline",
        "detail": "no reply",
    }
    assert json.loads(dump(ack_message(17, ok=True, applied=0.62))) == {
        "type": "ack",
        "id": 17,
        "ok": True,
        "applied": 0.62,
        "noop": False,
        "error": None,
        "code": None,
    }
    rate = json.loads(dump(ack_message(18, ok=False, error="Too many commands", code="rate")))
    assert rate["code"] == "rate" and rate["error"] == "Too many commands"
    assert (
        health_message("x32", DeviceHealth(Health.ERROR, "10.0.0.5 refused"), include_detail=False).detail
        == ""
    )
    assert json.loads(dump(ElevationMsg(active=False))) == {
        "type": "elevation",
        "active": False,
        "expires_in": None,
    }
    assert json.loads(dump(ReloadMsg())) == {"type": "reload"}
    assert json.loads(dump(ThemeMsg(mode=Theme.LIGHT))) == {"type": "theme", "mode": "light"}
    assert json.loads(dump(error_message("revoked"))) == {"type": "error", "code": "revoked", "message": ""}
