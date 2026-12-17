"""The live JSON protocol over WebSocket (architecture §7.6). One schema serves panels and admin.

Client → server messages are validated by :func:`parse_client_message`; anything invalid raises
:class:`ProtocolError` (a ``pydantic.ValidationError`` subclass) and the socket handler closes with
1008. Server → client messages are built with the ``*_message`` helpers and serialized with
:func:`dump`.

``hello.section`` is a hint, never a grant: what a socket may operate is decided by its credential and
a live elevation, not by what it claims.

**Sequence numbers.** Every ``state`` message carries the control's ``seq``. A client keeps the last
seq it applied per control and drops ``state`` messages with a lower one. A ``snapshot`` (after
``hello``, every reconnect and every overflow) **replaces all baselines**: the client adopts the
snapshot's seqs as-is, even when they are lower than what it saw before (a restarted server).
Server seqs start from the process start time in milliseconds, so they normally keep increasing across
restarts too.

**Panel sockets get no technical detail.** ``health`` messages and snapshot health sent to panel
sockets are built with ``include_detail=False`` (status only); the admin socket gets the detail.

**Scene groups on panel sockets** (issue #13). A panel socket gets a scene group as the placement it
operates shows it (``core.looks.panel_view``): when the live look is one that placement hides, ``value``
is ``null`` and ``other`` is ``true`` — the "another look" sentinel; the hidden key is never sent. A
mixed-look ``error`` names only shown looks ("Previous look still running", "Several looks running:
Full, another look", …). ``mixed`` is ``true`` for a scene group in ERROR because other looks run next
to the shown one (that look itself is reported running: panels show its tile active with a warning).
Both fields default to ``false`` and older clients ignore them (``null`` was already a valid value);
admin sockets always get the real value and full text.

**Ack codes.** ``ack.code`` is the machine-readable failure (:data:`CommandCode`: ``forbidden``,
``unknown_control``, ``invalid``, ``broken``, ``unavailable``, ``device_error``, ``rate``) and
``ack.error`` the human-readable text a panel may show in a toast.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictStr,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError

from automation_server.core.model import CommandCode, CommandOp, Section, Theme
from automation_server.core.state import ControlState, Status
from automation_server.drivers.base import DeviceHealth, Health

__all__ = [
    "CLOSE_FORBIDDEN",
    "CLOSE_POLICY",
    "CLOSE_SERVICE_RESTART",
    "CLOSE_TRY_AGAIN",
    "CLOSE_UNAUTHORIZED",
    "MAX_CLIENT_MESSAGE_BYTES",
    "NEEDS_SETUP",
    "AckMsg",
    "ActivityMsg",
    "AuditEntryPayload",
    "AuditMsg",
    "ClientMessage",
    "CmdMsg",
    "CommandCode",
    "ElevationInfo",
    "ElevationMsg",
    "ErrorCode",
    "ErrorMsg",
    "HealthMsg",
    "HealthPayload",
    "HelloMsg",
    "PingMsg",
    "PongMsg",
    "PresenceInfo",
    "PresenceMsg",
    "ProtocolError",
    "ReloadMsg",
    "ServerMessage",
    "SleepMsg",
    "SnapshotMsg",
    "StateMsg",
    "StatePayload",
    "ThemeMsg",
    "WakeMsg",
    "ack_message",
    "dump",
    "error_message",
    "health_message",
    "parse_client_message",
    "snapshot_message",
    "state_message",
]

# --------------------------------------------------------------------------- close codes
CLOSE_POLICY: Final = 1008  # invalid frame / policy violation
CLOSE_SERVICE_RESTART: Final = 1012  # server shutting down; clients reconnect
CLOSE_UNAUTHORIZED: Final = 4401  # terminal: unpaired / revoked / logged out
CLOSE_FORBIDDEN: Final = 4403  # terminal: credential valid but not for this resource
CLOSE_TRY_AGAIN: Final = 1013  # too many sockets from one address: not terminal, back off and retry

NEEDS_SETUP: Final = "Needs setup"
"""The error panels see for a broken control: the real reason can name addresses or carry driver text,
so only admin sockets get it (snapshots and pushes alike)."""

MAX_CLIENT_MESSAGE_BYTES: Final = 4096
"""Client frames are tiny; anything larger is rejected before JSON parsing."""

# Strict members tried left to right: JSON ``true`` stays a bool, JSON ``1`` becomes 1.0 (a level),
# never ``True`` (which lax bool parsing would produce and turn a full-scale fader into a mute).
StateValueField = Annotated[StrictBool | StrictFloat | StrictStr | None, Field(union_mode="left_to_right")]


class _Msg(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


# --------------------------------------------------------------------------- client → server
class HelloMsg(_Msg):
    type: Literal["hello"] = "hello"
    build: str = Field("", max_length=64)
    section: Section = Section.MAIN


class PingMsg(_Msg):
    type: Literal["ping"] = "ping"


class CmdMsg(_Msg):
    type: Literal["cmd"] = "cmd"
    id: int = Field(strict=True, ge=0, le=2**31 - 1)
    """Client-chosen correlation id echoed in the ``ack``."""
    control: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    op: CommandOp
    value: StateValueField = None

    @model_validator(mode="after")
    def _value_matches_op(self) -> Self:
        value = self.value
        match self.op:
            case CommandOp.SELECT | CommandOp.FORCE_SELECT:
                if not isinstance(value, str) or not 1 <= len(value) <= 32:
                    raise ValueError(f"{self.op} needs an option key string")
            case CommandOp.SET:
                if value is None or isinstance(value, str):
                    raise ValueError("set needs a number (level) or a boolean (mute)")
            case CommandOp.TOGGLE:
                if value is not None:
                    raise ValueError("toggle takes no value")
        return self


class ActivityMsg(_Msg):
    """Sent at most every 15 s while someone touches the advanced page; keeps elevation alive."""

    type: Literal["activity"] = "activity"


ClientMessage = Annotated[HelloMsg | PingMsg | CmdMsg | ActivityMsg, Field(discriminator="type")]
_CLIENT_ADAPTER: TypeAdapter[HelloMsg | PingMsg | CmdMsg | ActivityMsg] = TypeAdapter(ClientMessage)


class ProtocolError(ValidationError):
    """A client frame failed validation. Handlers close the socket with :data:`CLOSE_POLICY`."""


def parse_client_message(
    raw: str | bytes | bytearray | Mapping[str, Any],
) -> HelloMsg | PingMsg | CmdMsg | ActivityMsg:
    """Validate one inbound frame (JSON text/bytes or an already-decoded mapping).

    Raises :class:`ProtocolError` for oversize frames, invalid JSON, unknown ``type`` values, unknown
    fields, wrong types and op/value mismatches.
    """
    try:
        if isinstance(raw, str | bytes | bytearray):
            size = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
            if size > MAX_CLIENT_MESSAGE_BYTES:
                error = PydanticCustomError(
                    "message_too_large",
                    "message is {size} bytes; the limit is {limit}",
                    {"size": size, "limit": MAX_CLIENT_MESSAGE_BYTES},
                )
                details: InitErrorDetails = {"type": error, "loc": (), "input": f"<{size} bytes>"}
                raise ProtocolError.from_exception_data("ClientMessage", [details])
            return _CLIENT_ADAPTER.validate_json(raw)
        return _CLIENT_ADAPTER.validate_python(raw)
    except ProtocolError:
        raise
    except ValidationError as exc:
        raise ProtocolError.from_exception_data(exc.title, _init_details(exc)) from None


def _init_details(exc: ValidationError) -> list[InitErrorDetails]:
    details: list[InitErrorDetails] = []
    for err in exc.errors(include_url=False):
        item: InitErrorDetails = {"type": err["type"], "loc": err["loc"], "input": err["input"]}
        if "ctx" in err:
            item["ctx"] = err["ctx"]
        details.append(item)
    return details


# --------------------------------------------------------------------------- server → client
class StatePayload(_Msg):
    """One control's state inside a snapshot."""

    value: StateValueField = None
    status: Status
    available: bool
    origin: str | None = None
    seq: int
    error: str | None = None
    other: bool = False
    """Panel sockets: the live look is one this placement hides (``value`` is then ``null``)."""
    mixed: bool = False
    """ERROR because other looks run next to the shown (running) one."""


class HealthPayload(_Msg):
    status: Health
    detail: str = ""


class ElevationInfo(_Msg):
    active: bool
    expires_in: int | None = None
    """Seconds until the elevation ends (idle or absolute, whichever is sooner)."""


class SnapshotMsg(_Msg):
    """Full state after ``hello``, reconnect or queue overflow. Replaces every seq baseline the client
    holds (see the module docstring)."""

    type: Literal["snapshot"] = "snapshot"
    build: str
    now: int
    """Server epoch milliseconds (corrects kiosk clocks without RTC/NTP)."""
    state: dict[str, StatePayload] = Field(default_factory=dict)
    health: dict[str, HealthPayload] = Field(default_factory=dict)
    elevation: ElevationInfo = Field(default_factory=lambda: ElevationInfo(active=False))


class StateMsg(_Msg):
    type: Literal["state"] = "state"
    control: str
    value: StateValueField = None
    status: Status
    available: bool
    origin: str | None = None
    seq: int
    error: str | None = None
    other: bool = False
    """See :class:`StatePayload`."""
    mixed: bool = False
    """See :class:`StatePayload`."""


class HealthMsg(_Msg):
    type: Literal["health"] = "health"
    device: str
    status: Health
    detail: str = ""


class AckMsg(_Msg):
    type: Literal["ack"] = "ack"
    id: int
    ok: bool
    applied: StateValueField = None
    noop: bool = False
    error: str | None = None
    """Human-readable, safe to show on a panel ("Lights offline"). With ``ok`` and not ``noop`` it is a
    warning: the command was sent, but not completely ("Look applied, but these could not be stopped:
    …"); older clients ignore it."""
    code: CommandCode | None = None
    """Machine-readable failure code (``rate`` when the token bucket refused the command)."""


class ElevationMsg(_Msg):
    """Elevation ended (``active: false``): the advanced page runs ``location.replace('/panel/<slug>')``."""

    type: Literal["elevation"] = "elevation"
    active: bool
    expires_in: int | None = None


class ReloadMsg(_Msg):
    """The admin changed this panel's layout (or a nightly housekeeping reload)."""

    type: Literal["reload"] = "reload"


class ThemeMsg(_Msg):
    type: Literal["theme"] = "theme"
    mode: Theme


class SleepMsg(_Msg):
    """Reserved for schedules (v1.1)."""

    type: Literal["sleep"] = "sleep"


class WakeMsg(_Msg):
    """Reserved for schedules (v1.1)."""

    type: Literal["wake"] = "wake"


class PongMsg(_Msg):
    """Reply to ``ping`` (any traffic resets the client heartbeat)."""

    type: Literal["pong"] = "pong"


ErrorCode = Literal["unpaired", "revoked", "forbidden", "unauthorized", "invalid", "rate", "overload"]


class ErrorMsg(_Msg):
    """Terminal for ``unpaired``/``revoked``/``forbidden``/``unauthorized`` (then close 4401/4403)."""

    type: Literal["error"] = "error"
    code: ErrorCode
    message: str = ""


class PresenceInfo(_Msg):
    """One connected socket, for the admin dashboard."""

    conn: str
    kind: Literal["panel", "admin"]
    panel: str | None = None
    ip: str | None = None
    user_agent: str = ""
    build: str = ""
    connected_at: float
    last_seen: float
    user: str | None = None


class PresenceMsg(_Msg):
    """Admin only: the current connection list (sent on change)."""

    type: Literal["presence"] = "presence"
    connections: list[PresenceInfo] = Field(default_factory=list)


class AuditEntryPayload(_Msg):
    id: int | None = None
    ts: str
    actor_type: str
    actor_id: str | None = None
    action: str
    target: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class AuditMsg(_Msg):
    """Admin only: new audit rows (live audit tail)."""

    type: Literal["audit"] = "audit"
    entries: list[AuditEntryPayload] = Field(default_factory=list)


ServerMessage = (
    SnapshotMsg
    | StateMsg
    | HealthMsg
    | AckMsg
    | ElevationMsg
    | ReloadMsg
    | ThemeMsg
    | SleepMsg
    | WakeMsg
    | PongMsg
    | ErrorMsg
    | PresenceMsg
    | AuditMsg
)


# --------------------------------------------------------------------------- builders
def state_payload(state: ControlState) -> StatePayload:
    return StatePayload(
        value=state.value,
        status=state.status,
        available=state.available,
        origin=state.origin,
        seq=state.seq,
        error=state.error,
        other=state.other,
        mixed=state.mixed,
    )


def state_message(control_id: str, state: ControlState) -> StateMsg:
    return StateMsg(
        control=control_id,
        value=state.value,
        status=state.status,
        available=state.available,
        origin=state.origin,
        seq=state.seq,
        error=state.error,
        other=state.other,
        mixed=state.mixed,
    )


def health_message(device_id: str, health: DeviceHealth, *, include_detail: bool = True) -> HealthMsg:
    """``include_detail=False`` for panel sockets: the detail may name hosts or carry error text."""
    return HealthMsg(device=device_id, status=health.status, detail=health.detail if include_detail else "")


def snapshot_message(
    *,
    build: str,
    now_ms: int,
    states: Mapping[str, ControlState],
    health: Mapping[str, DeviceHealth],
    elevation_active: bool = False,
    elevation_expires_in: float | None = None,
    include_detail: bool = True,
) -> SnapshotMsg:
    """``include_detail=False`` for panel sockets (health status only)."""
    return SnapshotMsg(
        build=build,
        now=now_ms,
        state={cid: state_payload(s) for cid, s in states.items()},
        health={
            did: HealthPayload(status=h.status, detail=h.detail if include_detail else "")
            for did, h in health.items()
        },
        elevation=ElevationInfo(
            active=elevation_active,
            expires_in=None if elevation_expires_in is None else max(0, int(elevation_expires_in)),
        ),
    )


def ack_message(
    cmd_id: int,
    *,
    ok: bool,
    applied: Any = None,
    noop: bool = False,
    error: str | None = None,
    code: CommandCode | None = None,
) -> AckMsg:
    return AckMsg(id=cmd_id, ok=ok, applied=applied, noop=noop, error=error, code=code)


def error_message(code: ErrorCode, message: str = "") -> ErrorMsg:
    return ErrorMsg(code=code, message=message)


def dump(message: ServerMessage) -> str:
    """Serialize a server message to compact JSON text."""
    return message.model_dump_json()
