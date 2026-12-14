"""``x32.osc``: Behringer X32/M32 over OSC/UDP (architecture §5.3).

Productionizes ``docs/research/x32-osc-lab/x32lib.py`` and keeps its tested behaviours:

- **One datagram endpoint.** ``connected_socket = true`` (default) uses ``remote_addr=(host, 10023)``,
  so the kernel only delivers datagrams from the console's IP:port. The unconnected fallback binds the
  local interface that routes to the console and **drops every datagram whose source IP is not the
  console's** (compared as parsed addresses, so any spelling of an IPv6 address matches).
- **Codec** :mod:`automation_server.drivers.common.osc`: explicit type tags (faders always ``,f``,
  switches ``,i``) and a decoder that never raises. Every argument is type-checked before it is mapped.
- **Keepalive.** ``/xremote`` + ``/xinfo`` every ``keepalive_s`` (2 s). Any valid datagram counts as
  life. When an expected ``/xinfo`` answer is late, ``/xinfo`` is re-probed every ``query_timeout_s``
  until a datagram arrives, so one or two lost packets never cost the connection; after
  ``offline_after_s`` (6 s) of silence the console is OFFLINE. When it answers again the driver sends
  ``/xremote`` at once and re-GETs every watched point (≤ ``max_in_flight`` = 20 GETs in flight,
  ``query_timeout_s`` 0.3 s × ``query_retries`` 3).
- **Own reconnects.** If the socket closes, or the console stays OFFLINE for ``2 × offline_after_s``
  (then with backoff up to 60 s), the endpoint is closed and re-opened: the host name is resolved again
  and the local interface is picked again, so a DHCP move of the console or the server recovers.
- **Lease watchdog.** Every ``lease_check_s`` (30 s) the watched points are re-read. A value that
  changed *without a push* means the console is not serving our ``/xremote`` lease (it serves at most
  four clients): health goes DEGRADED ("no live updates") and the points are polled every ``poll_s``
  (2 s). Drift does **not** count when a push arrived since the previous check (the lease is served;
  a single packet was lost), when a recall may have changed values without pushes (our own ``/load``,
  or ``/-show/prepos/current`` changed), or for a point whose own-write confirmation went unanswered
  (its cached value is dropped). DEGRADED clears on the next unsolicited push, or after a whole
  ``lease_check_s`` of polls without a missed change.
- **Replies versus pushes.** The X32 cannot tell them apart on the wire. The driver counts the GETs it
  sent per address: a datagram is a *reply* while GETs are outstanding (late and duplicate replies
  included, for ``2 × query_timeout_s`` after the last GET). Replies are never push evidence and never
  override one of our writes still being confirmed. Concurrent GETs of one address share one request;
  when every caller has gone away the request is dropped at once, so it cannot swallow a later push.
- **Levels.** Clamp to 0..1, quantize to the 1024-step grid (``floor(f·1023 + 0.5)/1023``), coalesce per
  address at ``fader_hz`` (~30 Hz, :class:`~automation_server.drivers.common.coalesce.Coalescer`).
  Values from the console are cached as float32 and compared by **step index**, so float32/double
  noise never produces a change event. Pushed changes are emitted at most ``fader_hz`` per address
  (leading and trailing, latest value), so a flood of datagrams cannot flood the control service.
- **Own-write confirmation.** The console does not echo our own SETs. ``confirm_delay_s`` (250 ms)
  after the *trailing* send on an address the driver GETs it and emits ``PointEvent(confirmed=True)``.
  The SET is re-sent (up to ``write_retries`` times) **only** when the console still holds the value
  from before the write, or one of our own earlier values from the same drag: that means our SET was
  lost. Any other value is another writer (the desk, another client, a scene recall) and is adopted:
  last writer wins. A push for the address while the write is in flight, or a successful recall, ends
  the write the same way. When the console's value was unknown before the write, nothing is re-sent.
  An unanswered confirm emits nothing: the service's confirm timer then reports the control as
  unconfirmed. Residual race (accepted): when the confirm GET's reply is lost and, within that GET's
  retry window, someone sets a *switch* back to its previous value, that push is indistinguishable
  from the lost reply and our SET is re-sent once.
- **Mute polarity by address.** ``…/mix/on`` and ``/dca/N/on`` are *on* switches (1 = unmuted, so
  muting sends 0); ``/config/mute/N`` is a mute group (1 = muting).
- **Recall.** ``scene:N`` / ``snippet:N`` (N = 0-99, no leading zeros) are sent as ``/load ,si scene N``;
  the console answers ``/load ,si scene 1`` (0 = failed → :class:`RecallFailed`). Loads are serialized
  (the reply does not say which slot it is for), wait ``load_timeout_s`` (1 s) for the status and are
  re-sent at most once (``load_resend``). ``recall_settle_s`` (0.3 s) after the status, because the
  load is "not necessarily fully completed when the status is returned" (PGM p.52 fn 41), every watched
  point is re-read, the recall point is reported active (``True``) and the previously active one of
  the same type, plus any ``group`` siblings, inactive; a second re-read follows one second later.
  A load that never answers still triggers the re-reads (it may have happened) and raises
  ``DeviceUnavailable``. Limitation: a scene recalled at the desk or by another client is not reported
  (the console exposes only the *highlighted* show line, ``/-show/prepos/current``, which is not
  necessarily the loaded scene); its fader changes still arrive as pushes or re-reads.
- **Allowlist.** :data:`ADDRESS_PATTERNS` is the only set of addresses a binding may use, and
  :meth:`X32Driver._send` refuses anything outside it (plus the keepalive GETs, name GETs,
  ``/-show/prepos/current`` GETs and the scene/snippet ``/load``). Dangerous ``/-action/*`` commands
  are never sent.
- **Discover** reads ``…/config/name`` for every channel, aux in, FX return, bus, matrix, main and DCA.
- **Never blocks start-up.** :meth:`X32Driver.start` only spawns tasks: name resolution and socket
  setup happen in the background (with backoff on failure). A host name the resolver refuses outright
  is a configuration error (Health ERROR).

UNVERIFIED on hardware (architecture §17): that replies come from UDP 10023 (the connected socket
depends on it), the safe SET → confirming-GET delay, how long a ``/load`` takes to answer and to
complete (``load_timeout_s``, ``recall_settle_s``), whether a recall pushes its changes, and whether
``/-show/prepos/current`` answers a GET and follows desk-side scene loads.

Security note: UDP source filtering is not authentication. Any LAN host that can forge the console's
IP can inject state or talk to the console directly (the X32 has no authentication). Deploy the console
and the server on an isolated VLAN with anti-spoofing, and keep kiosks off that VLAN.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import math
import re
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from automation_server.core.mapping import clamp01, float32, x32_quantize, x32_same_step, x32_step
from automation_server.drivers.base import (
    AddressKind,
    BaseDriver,
    Capability,
    DeviceUnavailable,
    DiscoveredPoint,
    DriverConfigError,
    DriverContext,
    Health,
    InvalidAddress,
    PointEvent,
    PointValue,
    Sink,
)
from automation_server.drivers.common.backoff import Backoff, Jitter
from automation_server.drivers.common.coalesce import Coalescer
from automation_server.drivers.common.osc import OscArg, OscMessage, decode, encode

__all__ = [
    "ADDRESS_PATTERNS",
    "NAME_PATTERN",
    "PREPOS_ADDRESS",
    "X32_PORT",
    "RecallFailed",
    "X32Config",
    "X32Driver",
    "X32Stats",
    "address_kind",
    "level_from_native",
    "level_to_native",
    "mute_from_native",
    "mute_to_native",
    "parse_recall",
]

log = logging.getLogger(__name__)

X32_PORT: Final = 10023

_STRIP: Final = (
    r"(ch/(0[1-9]|[12][0-9]|3[0-2])|auxin/0[1-8]|fxrtn/0[1-8]|bus/(0[1-9]|1[0-6])|mtx/0[1-6]|main/(st|m))"
)
_SLOT: Final = r"(0|[1-9][0-9]?)"
"""0-99 without leading zeros, so every slot has exactly one address (no ``scene:5`` / ``scene:05``)."""

ADDRESS_PATTERNS: Final[dict[AddressKind, tuple[re.Pattern[str], ...]]] = {
    AddressKind.LEVEL: (
        re.compile(rf"^/{_STRIP}/mix/fader$", re.ASCII),
        re.compile(r"^/dca/[1-8]/fader$", re.ASCII),
    ),
    AddressKind.MUTE: (
        re.compile(rf"^/{_STRIP}/mix/on$", re.ASCII),
        re.compile(r"^/dca/[1-8]/on$", re.ASCII),
        re.compile(r"^/config/mute/[1-6]$", re.ASCII),
    ),
    AddressKind.RECALL: (
        re.compile(rf"^scene:{_SLOT}$", re.ASCII),
        re.compile(rf"^snippet:{_SLOT}$", re.ASCII),
    ),
}
"""The allowlist from architecture §5.3, split by address kind (always matched with ``fullmatch``)."""

NAME_PATTERN: Final = re.compile(rf"^/({_STRIP}|dca/[1-8])/config/name$", re.ASCII)
"""Name addresses the driver may GET (never SET) for :meth:`X32Driver.discover`."""

PREPOS_ADDRESS: Final = "/-show/prepos/current"
"""The highlighted show line (``,i``); GET only, used as evidence of desk-side scene loads."""

_PROBES: Final = frozenset({"/xremote", "/xinfo"})
"""Argument-less control messages the driver sends (keepalive and liveness)."""
_REPLY_ONLY: Final = frozenset({"/xinfo", "/load"})
"""Addresses that only ever arrive as answers to our requests (never counted as /xremote pushes)."""
_LOAD_TYPES: Final = ("scene", "snippet")
_NAME_DISPLAY_MAX: Final = 32
_RECALL_RESYNC_AGAIN_S: Final = 1.0
"""Delay of the second re-read after a recall (a slow load; UNVERIFIED on hardware)."""
_REOPEN_CAP_S: Final = 60.0

_STRIPS: Final[tuple[tuple[str, str, str], ...]] = (
    *((f"/ch/{n:02d}", f"Ch {n:02d}", "Channels") for n in range(1, 33)),
    *((f"/auxin/{n:02d}", f"Aux In {n}", "Aux inputs") for n in range(1, 9)),
    *((f"/fxrtn/{n:02d}", f"FX Return {n}", "FX returns") for n in range(1, 9)),
    *((f"/bus/{n:02d}", f"Bus {n:02d}", "Mix buses") for n in range(1, 17)),
    *((f"/mtx/{n:02d}", f"Matrix {n}", "Matrices") for n in range(1, 7)),
    ("/main/st", "Main LR", "Main"),
    ("/main/m", "Main M/C", "Main"),
)
"""``(prefix, label, group)`` for strips with ``mix/fader``, ``mix/on`` and ``config/name``."""
_DCAS: Final = range(1, 9)

_HOST_LABEL: Final = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?", re.ASCII)
_SCOPE_ID: Final = re.compile(r"[A-Za-z0-9_.-]{1,32}", re.ASCII)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


# ---------------------------------------------------------------------- pure helpers
def address_kind(address: object) -> AddressKind | None:
    """The kind of an allowlisted address, or ``None`` when the address is not allowed."""
    if not isinstance(address, str):
        return None
    for kind, patterns in ADDRESS_PATTERNS.items():
        if any(p.fullmatch(address) for p in patterns):
            return kind
    return None


def parse_recall(address: str) -> tuple[str, int]:
    """``"scene:5"`` → ``("scene", 5)``. Raises :class:`InvalidAddress` for anything else."""
    if address_kind(address) is not AddressKind.RECALL:
        raise InvalidAddress(f"x32.osc: {address!r} is not a scene/snippet address")
    kind, _, number = address.partition(":")
    return kind, int(number)


def level_to_native(value: float) -> float:
    """Normalized level → on-grid fader float: clamp to 0..1, then round to the nearest of 1024 steps.

    Anything but a finite number is refused with ``ValueError`` (NaN, ±inf, bools, and ints too large
    for a float): such a value must never reach a fader.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"x32.osc: level must be a finite number, got {value!r}")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("x32.osc: level is out of range") from None
    if not math.isfinite(number):
        raise ValueError(f"x32.osc: level must be a finite number, got {value!r}")
    return x32_quantize(clamp01(number))


def level_from_native(native: float) -> float:
    """Console fader float (float32) → normalized level on the grid (``step/1023``)."""
    return x32_quantize(native)


def _is_mute_group(address: str) -> bool:
    return address.startswith("/config/mute/")


def mute_to_native(address: str, muted: bool) -> int:
    """``True`` = muted → the ``,i`` the console expects at ``address`` (polarity by address)."""
    if _is_mute_group(address):
        return 1 if muted else 0  # mute group: 1 = engaged (muting)
    return 0 if muted else 1  # …/mix/on and /dca/N/on: 1 = ON (unmuted)


def mute_from_native(address: str, native: int) -> bool:
    """The console's ``,i`` at ``address`` → ``True`` when muted."""
    return native == 1 if _is_mute_group(address) else native == 0


def _to_native(kind: AddressKind, value: object) -> float | int | None:
    """Type-check a value from the network; ``None`` when it does not fit the address kind."""
    if kind is AddressKind.LEVEL:
        return float32(clamp01(value)) if type(value) is float else None
    if kind is AddressKind.MUTE:
        return value if type(value) is int and value in (0, 1) else None
    return None


def _same(kind: AddressKind, a: float | int, b: float | int) -> bool:
    if kind is AddressKind.LEVEL:
        return x32_same_step(float(a), float(b))
    return a == b


def _value_key(kind: AddressKind, native: float | int) -> int:
    """A comparable identity for a native value: the step index for levels, the int for switches."""
    return x32_step(float(native)) if kind is AddressKind.LEVEL else int(native)


def _report(address: str, kind: AddressKind, native: float | int) -> PointValue:
    if kind is AddressKind.LEVEL:
        return level_from_native(float(native))
    return mute_from_native(address, int(native))


def _clean_text(value: object) -> str:
    """A console-supplied string made safe for display: printable characters only, bounded length."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable()).strip()[:_NAME_DISPLAY_MAX]


def _sendable(address: str, args: tuple[OscArg, ...]) -> bool:
    """The outbound allowlist: nothing else ever leaves the driver."""
    kind = address_kind(address)
    if kind is AddressKind.LEVEL:
        return not args or (len(args) == 1 and type(args[0]) is float)
    if kind is AddressKind.MUTE:
        return not args or (len(args) == 1 and type(args[0]) is int and args[0] in (0, 1))
    if address in _PROBES or address == PREPOS_ADDRESS or NAME_PATTERN.fullmatch(address):
        return not args
    if address == "/load":
        return len(args) == 2 and args[0] in _LOAD_TYPES and type(args[1]) is int and 0 <= int(args[1]) <= 99
    return False


def _reply_key(message: OscMessage) -> str:
    """The key a reply resolves: its address, refined by load type for ``/load``."""
    if message.address == "/load" and message.args and isinstance(message.args[0], str):
        return f"/load:{message.args[0]}"
    return message.address


def _ip_of(text: object) -> IPAddress | None:
    """A parsed IP address without its ``%scope``, so every spelling of one address compares equal."""
    try:
        return ipaddress.ip_address(str(text).split("%", 1)[0])
    except ValueError:
        return None


def _literal_sockaddr(host: str, port: int) -> tuple[int, tuple[Any, ...]] | None:
    """``(family, sockaddr)`` for an unscoped IP literal; ``None`` for host names and scoped literals
    (the resolver fills in the scope id)."""
    if "%" in host:
        return None
    ip = _ip_of(host)
    if ip is None:
        return None
    if ip.version == 4:
        return socket.AF_INET, (str(ip), port)
    return socket.AF_INET6, (str(ip), port, 0, 0)


def _host_port(sockaddr: tuple[Any, ...]) -> tuple[str, int]:
    """A socket address as the ``(host, port)`` pair asyncio wants, keeping an IPv6 scope id."""
    host = str(sockaddr[0])
    if len(sockaddr) >= 4 and sockaddr[3] and "%" not in host:
        host = f"{host}%{sockaddr[3]}"
    return host, int(sockaddr[1])


def _local_sockaddr_for(family: int, remote: tuple[Any, ...]) -> tuple[str, int]:
    """The local interface address (port 0) the kernel would use to reach ``remote``; sends nothing."""
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        probe.connect(remote)
        name = probe.getsockname()
        return _host_port((name[0], 0, *name[2:]))


# ---------------------------------------------------------------------- config / errors
class X32Config(BaseModel):
    """``x32.osc`` device config (the device row's ``config`` JSON).

    Timing fields have floors so a typo cannot flood the console (its UDP handling is easily
    overrun, PGM p.6/p.54).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = Field(min_length=1, max_length=253)
    port: int = Field(X32_PORT, ge=1, le=65535)
    connected_socket: bool = True
    keepalive_s: float = Field(2.0, ge=0.5, le=9.0)
    offline_after_s: float = Field(6.0, le=120.0)
    """Must be at least ``2 × keepalive_s``."""
    query_timeout_s: float = Field(0.3, ge=0.05, le=5.0)
    query_retries: int = Field(3, ge=1, le=10)
    max_in_flight: int = Field(20, ge=1, le=100)
    fader_hz: float = Field(30.0, ge=5.0, le=60.0)
    confirm_delay_s: float = Field(0.25, ge=0.05, le=2.0)
    write_retries: int = Field(2, ge=0, le=10)
    """How often a SET is re-sent when its confirming GET shows that the SET was lost."""
    lease_check_s: float = Field(30.0, ge=5.0, le=600.0)
    poll_s: float = Field(2.0, ge=0.5, le=60.0)
    load_timeout_s: float = Field(1.0, ge=0.1, le=10.0)
    """How long to wait for the status of a ``/load``."""
    load_resend: bool = True
    """Re-send an unanswered ``/load`` once (a lost reply then loads the slot twice)."""
    recall_settle_s: float = Field(0.3, ge=0.0, le=5.0)
    """Wait after a ``/load`` status before re-reading watched points."""

    @field_validator("host")
    @classmethod
    def _plain_host(cls, value: str) -> str:
        address, percent, scope = value.partition("%")
        ip = _ip_of(address) if address else None
        if ip is not None:
            if percent and (ip.version != 6 or not _SCOPE_ID.fullmatch(scope)):
                raise ValueError("only an IPv6 address may carry a %scope (an interface name or number)")
            return value
        name = value.removesuffix(".")
        if not name or len(name) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in name.split(".")):
            raise ValueError(
                "host must be an IP address or a host name (ASCII letters, digits, '-' and '_', "
                "labels of 1-63 characters; no scheme, path or port)"
            )
        return value

    @model_validator(mode="after")
    def _timing(self) -> X32Config:
        if self.offline_after_s < 2 * self.keepalive_s:
            raise ValueError("offline_after_s must be at least twice keepalive_s")
        return self


class RecallFailed(DeviceUnavailable):
    """The console answered a scene/snippet load with status 0 (empty slot, or the load was refused)."""


@dataclass(slots=True)
class X32Stats:
    """Counters for the admin UI and tests."""

    dropped_foreign: int = 0
    """Datagrams from another source IP (unconnected fallback only)."""
    malformed: int = 0
    """Datagrams that did not decode, or carried a value of the wrong type."""
    socket_errors: int = 0
    """``error_received`` calls (e.g. ICMP port unreachable while the console is down)."""
    handler_errors: int = 0
    """Unexpected exceptions while handling a datagram (a bug; logged)."""
    reopens: int = 0
    """Times the endpoint was closed and opened again (socket lost, or OFFLINE for long)."""


@dataclass(slots=True)
class _Write:
    """One of our writes to an address, from the first send until it is confirmed or superseded."""

    native: float | int
    """The target value (the latest one, for a drag)."""
    previous: float | int | None
    """The console's value before the write, if it was known."""
    sent: set[int] = field(default_factory=set)
    """:func:`_value_key` of every value we put on the wire for this write (a drag sends several)."""
    attempts: int = 0


@dataclass(slots=True)
class _Expect:
    """GETs of one address whose replies may still arrive."""

    count: int
    until: float


@dataclass(slots=True)
class _Pending:
    """One in-flight GET shared by every caller that wants that address now."""

    task: asyncio.Task[OscMessage | None]
    users: int = 0


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, owner: X32Driver) -> None:
        self._owner = owner
        self.transport: asyncio.BaseTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        self._owner._on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        # A connected socket reports ICMP port-unreachable here (host up, nothing on 10023). A hint
        # only: a powered-off console sends nothing, so the heartbeat stays the authority.
        self._owner.stats.socket_errors += 1
        log.debug("x32.osc: socket error %r", exc)

    def connection_lost(self, exc: Exception | None) -> None:
        if self.transport is not None:
            self._owner._on_connection_lost(self.transport, exc)


# ---------------------------------------------------------------------- driver
class X32Driver(BaseDriver):
    """Behringer X32/M32 over OSC/UDP; see the module docstring for behaviour and configuration."""

    kind: ClassVar[str] = "x32.osc"
    idempotent_recall = False  # a scene load resets the console: never repeat one
    config_model: ClassVar[type[BaseModel]] = X32Config
    icon: ClassVar[str] = "sliders-vertical"
    address_hints: ClassVar[Mapping[AddressKind, str]] = {
        AddressKind.LEVEL: "A fader: /ch/01/mix/fader, /bus/01/mix/fader, /dca/1/fader, /main/st/mix/fader…",
        AddressKind.MUTE: "A mute: /ch/01/mix/on, /dca/1/on, /main/st/mix/on or a mute group /config/mute/1",
        AddressKind.RECALL: "A console scene or snippet: scene:0 … scene:99, snippet:0 … snippet:99",
    }

    def describe_endpoint(self) -> str:
        config = self.config
        return f"{config.host}:{config.port}" if isinstance(config, X32Config) else ""

    base_capabilities: ClassVar[Capability] = (
        Capability.RECALL
        | Capability.LEVEL
        | Capability.MUTE
        | Capability.READ
        | Capability.SUBSCRIBE
        | Capability.HEALTH
        | Capability.DISCOVER
    )

    def __init__(self, device_id: str, config: BaseModel, context: DriverContext | None = None) -> None:
        if not isinstance(config, X32Config):
            raise DriverConfigError(f"x32.osc needs an X32Config, got {type(config).__name__}")
        super().__init__(device_id, config, context)
        self.cfg: X32Config = config
        self.stats = X32Stats()
        self.console_info: dict[str, str] = {}
        """From the last ``/xinfo`` reply: ``ip``, ``name``, ``model``, ``firmware``."""
        self._transport: asyncio.DatagramTransport | None = None
        self._remote: tuple[Any, ...] | None = None  # set in unconnected mode only
        self._console_ip: IPAddress | None = None
        self._connect_task: asyncio.Task[Any] | None = None
        self._stopping = False
        self._started_at = -math.inf
        self._last_rx = -math.inf
        self._last_push = -math.inf
        self._last_recall = -math.inf
        self._last_check = -math.inf
        self._prepos: int | None = None
        self._degraded = False
        self._quiet_polls = 0
        self._rx_event: asyncio.Event | None = None
        self._slots: asyncio.Semaphore | None = None
        self._load_lock: asyncio.Lock | None = None
        self._coalescer: Coalescer[str, float] | None = None
        self._cache: dict[str, float | int] = {}
        self._reported: set[str] = set()
        self._writes: dict[str, _Write] = {}
        self._confirm_due: dict[str, float] = {}
        self._confirm_tasks: dict[str, asyncio.Task[Any]] = {}
        self._waiters: dict[str, asyncio.Future[OscMessage]] = {}
        self._requests: dict[str, _Pending] = {}
        self._expect: dict[str, _Expect] = {}
        self._push_next: dict[str, float] = {}
        self._push_trailing: dict[str, asyncio.Task[Any]] = {}
        self._recall_state: dict[str, bool] = {}
        self._recall_seq: dict[str, int] = {}

    # ------------------------------------------------------------------ protocol surface
    def check_address(self, address: str, kind: AddressKind) -> None:
        patterns = ADDRESS_PATTERNS.get(kind, ())
        if not isinstance(address, str) or not any(p.fullmatch(address) for p in patterns):
            raise InvalidAddress(f"x32.osc: {address!r} is not an allowed {kind} address")

    async def start(self, sink: Sink) -> None:
        """Spawn the connection, keepalive, liveness and lease tasks and return at once.

        Starting a running driver restarts it (stop first), so tasks are never duplicated.
        """
        if self._tasks or self._transport is not None:
            await self.stop()
        await super().start(sink)
        self._stopping = False
        self._degraded = False
        self._quiet_polls = 0
        for state in (self._cache, self._reported, self._writes, self._recall_state, self._expect):
            state.clear()
        self._push_next.clear()
        self._prepos = None
        self._rx_event = asyncio.Event()
        self._slots = asyncio.Semaphore(self.cfg.max_in_flight)
        self._load_lock = asyncio.Lock()
        self._coalescer = Coalescer(
            self._send_level,
            interval=1.0 / self.cfg.fader_hz,
            clock=self.clock,
            name=f"x32.osc:{self.device_id}",
        )
        now = self.clock.monotonic()
        self._started_at = now
        self._last_check = now
        self._last_rx = self._last_push = self._last_recall = -math.inf
        self._ensure_connecting()
        self._spawn(self._keepalive_loop(), name=f"x32.osc:{self.device_id}:keepalive")
        self._spawn(self._liveness_loop(), name=f"x32.osc:{self.device_id}:liveness")
        self._spawn(self._lease_loop(), name=f"x32.osc:{self.device_id}:lease")

    async def stop(self) -> None:
        self._stopping = True
        if self._coalescer is not None:
            await self._coalescer.aclose(flush=True)  # the final level always goes out
            self._coalescer = None
        await super().stop()  # cancels every task; the sink is detached from here on
        self._set_health(Health.UNKNOWN)  # a stopped driver knows nothing (and a restart starts fresh)
        for waiter in self._waiters.values():
            waiter.cancel()
        for registry in (self._waiters, self._requests, self._confirm_tasks, self._confirm_due):
            registry.clear()
        self._push_trailing.clear()
        self._expect.clear()
        self._connect_task = None
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()
            await asyncio.sleep(0)  # let the transport's close callback release the socket

    def watch(self, points: Mapping[str, AddressKind]) -> None:
        """Remember what to resync/poll/report; newly watched points are read at once when online."""
        new = [address for address in points if address not in self._watched]
        super().watch(points)
        self._reported &= set(points)
        if new and self._online and not self._stopping:
            readable = self._readable({address: points[address] for address in new})
            if readable:
                self._spawn(self._resync(readable), name=f"x32.osc:{self.device_id}:watch")

    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None:
        """Load ``scene:N`` / ``snippet:N`` and wait for the console's ``/load`` status reply.

        Raises :class:`RecallFailed` when the console answers 0 and ``DeviceUnavailable`` when it never
        answers (the load may still have happened, so watched points are re-read anyway). Loads are
        serialized: the status reply does not say which slot it is for. The re-reads and the recall
        point's ``True`` (plus ``False`` for the previous slot and ``group`` siblings) follow in the
        background after ``recall_settle_s``.
        """
        self.check_address(address, AddressKind.RECALL)
        self._require_available()
        kind, number = parse_recall(address)
        lock = self._load_lock
        if lock is None:  # pragma: no cover - _require_available implies start() ran
            raise DeviceUnavailable(f"{self.device_id}: driver is not running")
        async with lock:
            self._require_available()
            attempts = 2 if self.cfg.load_resend else 1
            reply = await self._exchange(
                "/load", (kind, number), f"/load:{kind}", self.cfg.load_timeout_s, attempts, bounded=False
            )
        if reply is None:
            # It may still have loaded: re-read, never call the changes drift, and do not report an
            # earlier recall of this type as active any more.
            seq = self._next_recall_seq(kind)
            self._spawn(self._after_recall(None, kind, (), seq), name=f"x32.osc:{self.device_id}:recall")
            raise DeviceUnavailable(
                f"{self.device_id}: no status for the {kind} {number} load (it may still have loaded)"
            )
        status = reply.args[1] if len(reply.args) >= 2 else None
        if type(status) is not int or status != 1:
            raise RecallFailed(f"{self.device_id}: the console did not load {kind} {number}")
        seq = self._next_recall_seq(kind)
        self._writes.clear()  # the recall is newer than any write still being confirmed: never re-send
        self._spawn(
            self._after_recall(address, kind, tuple(group), seq), name=f"x32.osc:{self.device_id}:recall"
        )

    def _next_recall_seq(self, kind: str) -> int:
        """Note that a load of ``kind`` (may have) happened; only the latest one reports its state."""
        self._last_recall = self.clock.monotonic()
        seq = self._recall_seq[kind] = self._recall_seq.get(kind, 0) + 1
        return seq

    async def set_level(self, address: str, value: float) -> None:
        self.check_address(address, AddressKind.LEVEL)
        native = level_to_native(value)
        self._require_available()
        if self._coalescer is None:
            raise DeviceUnavailable(f"{self.device_id}: driver is not running")
        self._begin_write(address, native)
        self._coalescer.submit(address, native)

    async def set_mute(self, address: str, muted: bool) -> None:
        self.check_address(address, AddressKind.MUTE)
        self._require_available()
        native = mute_to_native(address, bool(muted))
        self._begin_write(address, native)
        if not self._send_write(address, AddressKind.MUTE, native):
            self._writes.pop(address, None)
            raise DeviceUnavailable(f"{self.device_id}: the console socket is not open")

    async def read(self, address: str) -> PointEvent | None:
        """GET a level or mute now (the event is returned, not emitted). Recall points are not readable
        on the console, so they return ``None``."""
        kind = address_kind(address)
        if kind is None:
            raise InvalidAddress(f"x32.osc: {address!r} is not an allowed address")
        if kind is AddressKind.RECALL or self._transport is None:
            return None
        try:
            native = await self._get_native(address, kind)
        except TimeoutError:
            return None
        self._cache[address] = native
        if address in self._watched:
            self._reported.add(address)
        return PointEvent(self.device_id, address, _report(address, kind, native), True)

    async def discover(self) -> list[DiscoveredPoint]:
        """Every fader/mute the allowlist accepts, labelled with the console's names where it has them."""
        self._require_available()
        strips = [
            (f"{p}/mix/fader", f"{p}/mix/on", f"{p}/config/name", label, group) for p, label, group in _STRIPS
        ]
        strips += [
            (f"/dca/{n}/fader", f"/dca/{n}/on", f"/dca/{n}/config/name", f"DCA {n}", "DCAs") for n in _DCAS
        ]
        names = await asyncio.gather(*(self._get_name(strip[2]) for strip in strips))
        points: list[DiscoveredPoint] = []
        for (fader, on, _, label, group), name in zip(strips, names, strict=True):
            shown = f"{label} ({name})" if name else label
            points.append(DiscoveredPoint(fader, AddressKind.LEVEL, shown, group, "fader"))
            points.append(DiscoveredPoint(on, AddressKind.MUTE, shown, group, "mute"))
        points += [
            DiscoveredPoint(f"/config/mute/{n}", AddressKind.MUTE, f"Mute group {n}", "Mute groups", "mute")
            for n in range(1, 7)
        ]
        return points

    # ------------------------------------------------------------------ diagnostics
    @property
    def local_address(self) -> tuple[str, int] | None:
        """The driver's own UDP ``(ip, port)``, once the socket is open."""
        if self._transport is None:
            return None
        sockname = self._transport.get_extra_info("sockname")
        return (str(sockname[0]), int(sockname[1])) if sockname else None

    @property
    def degraded(self) -> bool:
        """True while pushes are known to be missing and watched points are polled."""
        return self._degraded

    # ------------------------------------------------------------------ connection / liveness
    @property
    def _online(self) -> bool:
        return self._transport is not None and self._health.status in (Health.ONLINE, Health.DEGRADED)

    def _ensure_connecting(self) -> None:
        if self._stopping or self._transport is not None:
            return
        if self._connect_task is None or self._connect_task.done():
            self._connect_task = self._spawn(
                self._connection_loop(), name=f"x32.osc:{self.device_id}:connect"
            )

    async def _connection_loop(self) -> None:
        backoff = Backoff(base=0.5, cap=10.0)
        while self._transport is None and not self._stopping:
            try:
                await self._open()
            except ValueError as exc:  # incl. UnicodeError from the IDNA codec: the host name is unusable
                self._set_health(Health.ERROR, f"cannot resolve {self.cfg.host!r}: {exc}")
                return
            except OSError as exc:  # includes socket.gaierror (name resolution)
                self._set_health(
                    Health.OFFLINE, f"cannot open a UDP socket to {self.cfg.host}:{self.cfg.port}: {exc}"
                )
                await self.clock.sleep(backoff.next())
        self._keepalive()  # say hello at once instead of waiting for the next keepalive tick

    async def _open(self) -> None:
        loop = asyncio.get_running_loop()
        host, port = self.cfg.host, self.cfg.port
        literal = _literal_sockaddr(host, port)
        if literal is None:  # a host name (or scoped literal): resolve in the executor, never blocking
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
            if not infos:
                raise OSError(f"no address for {host}")
            family, _, _, _, sockaddr = infos[0]
        else:
            family, sockaddr = literal
        console_ip = _ip_of(sockaddr[0])
        if self.cfg.connected_socket:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _Protocol(self), remote_addr=_host_port(sockaddr), family=family
            )
            remote = None
        else:
            local = _local_sockaddr_for(family, sockaddr)
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _Protocol(self), local_addr=local, family=family
            )
            remote = sockaddr
        if self._stopping or self._transport is not None:  # stop() ran, or another open won
            transport.close()
            return
        self._remote = remote
        self._console_ip = console_ip
        self._transport = transport

    def _reopen(self) -> None:
        """Close the endpoint and open a new one (re-resolving the host, re-picking the interface)."""
        transport, self._transport = self._transport, None
        self.stats.reopens += 1
        if transport is not None:
            transport.close()
        self._ensure_connecting()

    def _on_connection_lost(self, transport: asyncio.BaseTransport, exc: Exception | None) -> None:
        if transport is not self._transport:
            return  # we closed it ourselves (stop or reopen)
        log.warning("%s: the UDP endpoint closed (%r); opening a new one", self.device_id, exc)
        self._transport = None
        self.stats.reopens += 1
        self._ensure_connecting()

    def _keepalive(self) -> None:
        self._send("/xremote")  # no reply; renews the 10 s push lease
        self._send("/xinfo")  # always answers: the liveness probe

    async def _keepalive_loop(self) -> None:
        while True:
            await self.clock.sleep(self.cfg.keepalive_s)
            self._keepalive()

    async def _liveness_loop(self) -> None:
        rx_event = self._rx_event
        if rx_event is None:  # pragma: no cover - start() always creates it
            return
        reopen = Backoff(
            base=2 * self.cfg.offline_after_s,
            cap=max(_REOPEN_CAP_S, 2 * self.cfg.offline_after_s),
            jitter=Jitter.NONE,
        )
        while True:
            now = self.clock.monotonic()
            silent_since = max(self._started_at, self._last_rx)
            offline_at = silent_since + self.cfg.offline_after_s
            if now < offline_at:
                reopen.reset()
                probe_at = silent_since + self.cfg.keepalive_s + self.cfg.query_timeout_s
                if now >= probe_at and self._health.status is not Health.OFFLINE:
                    self._send("/xinfo")  # an answer is late: probe again now, not at the next keepalive
                    wait = self.cfg.query_timeout_s
                else:
                    wait = probe_at - now if now < probe_at else offline_at - now
                await self.clock.sleep(min(wait, offline_at - now))
                continue
            if self._health.status not in (Health.OFFLINE, Health.ERROR):
                self._go_offline()
            rx_event.clear()
            if await self._wait_event(rx_event, reopen.next()):
                continue  # a datagram arrived
            if not self._stopping and self._health.status is Health.OFFLINE:
                self._reopen()

    async def _wait_event(self, event: asyncio.Event, seconds: float) -> bool:
        """Wait up to ``seconds`` of driver-clock time for ``event``; return whether it is set."""
        if event.is_set():
            return True
        waiter = asyncio.ensure_future(event.wait())
        sleeper = asyncio.ensure_future(self.clock.sleep(seconds))
        try:
            await asyncio.wait((waiter, sleeper), return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
            sleeper.cancel()
        return event.is_set()

    async def _lease_loop(self) -> None:
        while True:
            await self.clock.sleep(self.cfg.poll_s if self._degraded else self.cfg.lease_check_s)
            if not self._online:
                continue
            points = self._readable(self._watched)
            if not points:
                continue
            since, self._last_check = self._last_check, self.clock.monotonic()
            drift = await self._resync(points)
            await self._check_prepos()
            if not self._online:
                continue
            served = self._last_push > since  # a push since the previous check: the lease is served
            recalled = self._last_recall > since  # a recall may change values without any push
            if drift and not served and not recalled:
                self._quiet_polls = 0
                if not self._degraded:
                    self._degraded = True
                    detail = f"no live updates (/xremote not served); polling every {self.cfg.poll_s:g} s"
                    self._set_health(Health.DEGRADED, detail)
            elif self._degraded:
                self._quiet_polls += 1
                if self._quiet_polls * self.cfg.poll_s >= self.cfg.lease_check_s:
                    log.info(
                        "%s: no missed update for %g s; not degraded", self.device_id, self.cfg.lease_check_s
                    )
                    self._clear_degraded()

    def _clear_degraded(self) -> None:
        self._quiet_polls = 0
        if self._degraded:
            self._degraded = False
            if self._health.status is Health.DEGRADED:
                self._set_health(Health.ONLINE, self._online_detail())

    def _go_online(self) -> None:
        self._degraded = False
        self._quiet_polls = 0
        self._set_health(Health.ONLINE, self._online_detail(), last_seen=self.clock.time())
        self._send("/xremote")  # pushes during the outage were lost: resubscribe at once
        self._spawn(self._recover(), name=f"x32.osc:{self.device_id}:resync")

    async def _recover(self) -> None:
        points = self._readable(self._watched)
        if points:
            await self._resync(points)
        await self._check_prepos()  # the baseline for spotting desk-side scene loads

    def _go_offline(self) -> None:
        self._degraded = False
        self._quiet_polls = 0
        self._writes.clear()
        self._set_health(
            Health.OFFLINE,
            f"no reply from {self.cfg.host}:{self.cfg.port} for {self.cfg.offline_after_s:g} s",
        )

    def _online_detail(self) -> str:
        info = self.console_info
        if not info:
            return ""
        return " ".join(part for part in (info.get("model"), info.get("name"), info.get("firmware")) if part)

    def _require_available(self) -> None:
        if self._transport is None or self._stopping:
            raise DeviceUnavailable(f"{self.device_id}: the console socket is not open")
        if self._health.status is Health.OFFLINE:
            raise DeviceUnavailable(f"{self.device_id}: console offline")

    # ------------------------------------------------------------------ receive path
    def _on_datagram(self, data: bytes, addr: tuple[Any, ...]) -> None:
        try:
            self._handle_datagram(data, addr)
        except Exception:  # a datagram must never take the protocol down
            self.stats.handler_errors += 1
            log.exception("%s: failed to handle a datagram", self.device_id)

    def _handle_datagram(self, data: bytes, addr: tuple[Any, ...]) -> None:
        if self._remote is not None and (not addr or _ip_of(addr[0]) != self._console_ip):
            self.stats.dropped_foreign += 1  # unconnected fallback: only the console may talk to us
            return
        message = decode(data)
        if message is None:
            self.stats.malformed += 1
            return
        self._last_rx = self.clock.monotonic()
        if self._rx_event is not None:
            self._rx_event.set()
        if message.address == "/xinfo":
            self._note_info(message)
        if self._health.status in (Health.ONLINE, Health.DEGRADED):
            self._set_health(self._health.status, self._health.detail, last_seen=self.clock.time())
        elif not self._stopping:
            self._go_online()
        self._dispatch(message)

    def _note_info(self, message: OscMessage) -> None:
        fields = [_clean_text(arg) for arg in message.args[:4]]
        if len(fields) == 4:
            self.console_info = dict(zip(("ip", "name", "model", "firmware"), fields, strict=True))
            if self._health.status is Health.ONLINE:
                self._set_health(Health.ONLINE, self._online_detail())

    def _dispatch(self, message: OscMessage) -> None:
        address = message.address
        kind = address_kind(address)
        if kind is AddressKind.LEVEL or kind is AddressKind.MUTE:
            native = _to_native(kind, message.first) if len(message.args) == 1 else None
            if native is None:
                self.stats.malformed += 1
                return
            in_window = self._expect_window(address)
            expected = self._take_expected(address)
            if self._resolve(message):
                return
            if expected:
                self._on_late_reply(address, kind, native)
            elif self._duplicate(address, kind, native, in_window):
                pass  # a duplicate of a reply we just had: the console only pushes changes
            else:
                self._on_push(address, kind, native)
            return
        if address in _REPLY_ONLY:
            self._resolve(message)
            return
        expected = self._take_expected(address)
        if self._resolve(message) or expected:
            return
        if address == PREPOS_ADDRESS and len(message.args) == 1 and type(message.first) is int:
            self._note_prepos(int(message.first))
        self._note_push()  # unsolicited parameter traffic: our /xremote lease is being served

    def _duplicate(self, address: str, kind: AddressKind, native: float | int, in_window: bool) -> bool:
        """A repeat of the value a GET just returned. Not while one of our writes is in flight: then the
        cache holds the value from before the write, and a push of it is a real change to report."""
        cached = self._cache.get(address)
        return (
            in_window and cached is not None and address not in self._writes and _same(kind, cached, native)
        )

    def _resolve(self, message: OscMessage) -> bool:
        waiter = self._waiters.pop(_reply_key(message), None)
        if waiter is None or waiter.done():
            return False
        waiter.set_result(message)
        return True

    def _expect_reply(self, address: str) -> None:
        """A GET of ``address`` went out: its reply must not be taken for a push."""
        now = self.clock.monotonic()
        pending = self._expect.get(address)
        if pending is None or now > pending.until:
            pending = self._expect[address] = _Expect(0, now)
        pending.count += 1
        pending.until = now + 2 * self.cfg.query_timeout_s

    def _expect_window(self, address: str) -> bool:
        pending = self._expect.get(address)
        return pending is not None and self.clock.monotonic() <= pending.until

    def _take_expected(self, address: str) -> bool:
        """Consume one expected reply for ``address``; ``False`` when none is outstanding."""
        pending = self._expect.get(address)
        if pending is None:
            return False
        if self.clock.monotonic() > pending.until:
            del self._expect[address]
            return False
        if pending.count <= 0:
            return False
        pending.count -= 1
        return True

    def _on_late_reply(self, address: str, kind: AddressKind, native: float | int) -> None:
        """A late or duplicate answer to one of our GETs: no push evidence, and never allowed to
        override a write of ours that is still being confirmed (its confirming GET decides)."""
        if address in self._writes or address in self._confirm_due:
            return
        self._apply(address, kind, native)

    def _on_push(self, address: str, kind: AddressKind, native: float | int) -> None:
        self._note_push()
        # The console never echoes ours: another writer won. Panels show our optimistic value, so the
        # push is reported even when it equals the value cached before our write.
        superseded = self._writes.pop(address, None) is not None
        self._apply(address, kind, native, force=superseded, throttle=True)

    def _note_push(self) -> None:
        self._last_push = self.clock.monotonic()
        self._clear_degraded()

    def _note_prepos(self, value: int) -> None:
        if self._prepos is not None and value != self._prepos:
            self._last_recall = self.clock.monotonic()  # a scene was loaded elsewhere
        self._prepos = value

    def _apply(
        self,
        address: str,
        kind: AddressKind,
        native: float | int,
        *,
        force: bool = False,
        throttle: bool = False,
    ) -> bool:
        """Cache a console value; emit it when it changed (by step) on a watched point, or when forced
        (a confirmation). Pushes are emitted through the per-address rate limit (``throttle``).
        Returns whether it differed from the cache."""
        old = self._cache.get(address)
        changed = old is None or not _same(kind, old, native)
        self._cache[address] = native
        if force or (address in self._watched and (changed or address not in self._reported)):
            if throttle and not force:
                self._emit_push(address)
            else:
                self._emit_cached(address)
        return changed

    def _emit_cached(self, address: str) -> None:
        kind = address_kind(address)
        native = self._cache.get(address)
        if native is None or (kind is not AddressKind.LEVEL and kind is not AddressKind.MUTE):
            return
        self._reported.add(address)
        self._emit_point(address, _report(address, kind, native), confirmed=True)

    def _emit_push(self, address: str) -> None:
        """At most ``fader_hz`` pushed events per address: leading at once, then the latest value."""
        if address in self._push_trailing:
            return  # the trailing emit will carry the latest cached value
        now = self.clock.monotonic()
        due = self._push_next.get(address, -math.inf)
        if now >= due:
            self._push_next[address] = now + 1.0 / self.cfg.fader_hz
            self._emit_cached(address)
            return
        self._push_trailing[address] = self._spawn(
            self._trailing_push(address, due - now), name=f"x32.osc:{self.device_id}:push {address}"
        )

    async def _trailing_push(self, address: str, delay: float) -> None:
        try:
            await self.clock.sleep(delay)
            self._push_next[address] = self.clock.monotonic() + 1.0 / self.cfg.fader_hz
            if address in self._watched:
                self._emit_cached(address)
        finally:
            self._push_trailing.pop(address, None)

    # ------------------------------------------------------------------ send path
    def _send(self, address: str, *args: OscArg) -> bool:
        """Send one message if the socket is open. Refuses anything outside the allowlist."""
        if not _sendable(address, args):
            raise InvalidAddress(f"x32.osc refuses to send {address!r} {args!r}")
        transport = self._transport
        if transport is None or transport.is_closing():
            return False
        data = encode(address, *args)
        if self._remote is None:
            transport.sendto(data)
        else:
            transport.sendto(data, self._remote)
        return True

    def _begin_write(self, address: str, native: float | int) -> None:
        write = self._writes.get(address)
        if write is None:
            self._writes[address] = _Write(native, self._cache.get(address))
        else:  # a drag continues the same write: keep the console's value from before it
            write.native = native
            write.attempts = 0

    def _send_write(self, address: str, kind: AddressKind, native: float | int) -> bool:
        """SET ``address``, remember the value as ours, then (re)arm its confirmation."""
        if not self._send(address, native):
            return False
        write = self._writes.get(address)
        if write is not None:
            write.sent.add(_value_key(kind, native))
        self._arm_confirm(address)
        return True

    def _send_level(self, address: str, native: float) -> None:
        """Coalescer callback: one fader SET."""
        self._send_write(address, AddressKind.LEVEL, native)

    async def _request(self, address: str) -> OscMessage:
        """GET ``address`` (``query_timeout_s`` × ``query_retries``, ≤ ``max_in_flight`` at once).

        Concurrent callers share one request. When the last caller goes away (cancelled) the request
        is dropped at once, so its waiter cannot swallow a later push. Raises ``TimeoutError``.
        """
        pending = self._requests.get(address)
        if pending is None or pending.task.done():
            task = self._spawn(
                self._exchange(address, (), address, self.cfg.query_timeout_s, self.cfg.query_retries),
                name=f"x32.osc:{self.device_id}:get {address}",
            )
            pending = self._requests[address] = _Pending(task)
            task.add_done_callback(lambda done, a=address: self._forget_request(a, done))
        pending.users += 1
        try:
            await asyncio.wait((pending.task,))
        finally:
            pending.users -= 1
            if pending.users == 0 and not pending.task.done():
                pending.task.cancel()
        if pending.task.cancelled() or (reply := pending.task.result()) is None:
            raise TimeoutError(f"{self.device_id}: no reply for {address}")
        return reply

    def _forget_request(self, address: str, task: asyncio.Task[Any]) -> None:
        pending = self._requests.get(address)
        if pending is not None and pending.task is task:
            del self._requests[address]

    async def _exchange(
        self,
        address: str,
        args: tuple[OscArg, ...],
        key: str,
        wait_s: float,
        attempts: int,
        *,
        bounded: bool = True,
    ) -> OscMessage | None:
        """Send and wait for the reply that resolves ``key``, re-sending on timeout; ``None`` when no
        reply came. ``bounded`` requests hold one of the ``max_in_flight`` slots."""
        slots = self._slots
        if slots is None:
            return None
        async with slots if bounded else contextlib.nullcontext():
            future: asyncio.Future[OscMessage] = asyncio.get_running_loop().create_future()
            self._waiters[key] = future
            try:
                for _ in range(attempts):
                    if not self._send(address, *args):
                        return None
                    if not args:
                        self._expect_reply(key)
                    if await self._await_reply(future, wait_s):
                        return future.result()
                return None
            finally:
                if self._waiters.get(key) is future:
                    del self._waiters[key]
                future.cancel()

    async def _await_reply(self, future: asyncio.Future[OscMessage], wait_s: float) -> bool:
        """Wait up to ``wait_s`` of *driver clock* time (a ``FakeClock`` in tests) for ``future``."""
        if not future.done():
            sleeper = asyncio.ensure_future(self.clock.sleep(wait_s))
            try:
                await asyncio.wait((future, sleeper), return_when=asyncio.FIRST_COMPLETED)
            finally:
                sleeper.cancel()
        return future.done() and not future.cancelled()

    async def _get_native(self, address: str, kind: AddressKind) -> float | int:
        reply = await self._request(address)
        native = _to_native(kind, reply.first)
        if native is None:  # pragma: no cover - _dispatch only resolves well-typed replies
            raise TimeoutError(f"{self.device_id}: unusable reply for {address}")
        return native

    async def _get_name(self, address: str) -> str:
        try:
            reply = await self._request(address)
        except TimeoutError:
            return ""
        return _clean_text(reply.first)

    async def _check_prepos(self) -> None:
        """Read the highlighted show line; a change since the last read counts as a recall."""
        try:
            reply = await self._request(PREPOS_ADDRESS)
        except TimeoutError:
            return
        if len(reply.args) == 1 and type(reply.first) is int:
            self._note_prepos(int(reply.first))

    # ------------------------------------------------------------------ confirmation / resync
    def _arm_confirm(self, address: str) -> None:
        if self._stopping:
            return
        self._confirm_due[address] = self.clock.monotonic() + self.cfg.confirm_delay_s
        if address not in self._confirm_tasks:
            self._confirm_tasks[address] = self._spawn(
                self._confirm(address), name=f"x32.osc:{self.device_id}:confirm {address}"
            )

    def _lost_ours(self, kind: AddressKind, write: _Write, native: float | int) -> bool:
        """The console holds what it held before the write, or one of our own earlier values: our
        latest SET was lost (rather than overwritten by someone else)."""
        key = _value_key(kind, native)
        if write.previous is not None and key == _value_key(kind, write.previous):
            return True
        return key in write.sent and key != _value_key(kind, write.native)

    async def _confirm(self, address: str) -> None:
        kind = address_kind(address)
        if kind is not AddressKind.LEVEL and kind is not AddressKind.MUTE:  # pragma: no cover
            return
        try:
            while True:
                due = self._confirm_due.get(address)
                if due is None:
                    return
                remaining = due - self.clock.monotonic()
                if remaining > 0:
                    await self.clock.sleep(remaining)
                    continue
                native: float | int | None
                try:
                    native = await self._get_native(address, kind)
                except TimeoutError:
                    native = None
                if self._confirm_due.get(address) != due:
                    continue  # a newer send went out meanwhile: confirm that one instead
                if native is None:
                    # Unconfirmed: the service's confirm timer reports it. The console may hold our value
                    # now, so the cached one is no longer known (a later read must not look like drift).
                    self._cache.pop(address, None)
                    self._writes.pop(address, None)
                    return
                write = self._writes.get(address)
                if (
                    write is not None
                    and not _same(kind, write.native, native)
                    and self._lost_ours(kind, write, native)
                    and write.attempts < self.cfg.write_retries
                ):
                    write.attempts += 1
                    log.info("%s: %s not applied yet, re-sending", self.device_id, address)
                    if self._send(address, write.native):
                        self._confirm_due[address] = self.clock.monotonic() + self.cfg.confirm_delay_s
                    continue
                self._writes.pop(address, None)  # confirmed, or another writer won: adopt the console
                self._apply(address, kind, native, force=True)
                return
        finally:
            self._confirm_tasks.pop(address, None)
            self._confirm_due.pop(address, None)

    def _readable(self, points: Mapping[str, AddressKind]) -> dict[str, AddressKind]:
        """The points that can be GET (levels and mutes), with the kind their address really has."""
        out: dict[str, AddressKind] = {}
        for address in points:
            kind = address_kind(address)
            if kind is AddressKind.LEVEL or kind is AddressKind.MUTE:
                out[address] = kind
        return out

    async def _resync(self, points: Mapping[str, AddressKind]) -> bool:
        """Re-GET ``points`` (bounded by the in-flight semaphore); emit what changed. Returns True when a
        value that was already known changed (evidence that a push was missed)."""
        results = await asyncio.gather(*(self._resync_one(a, k) for a, k in points.items()))
        return any(results)

    def _writing(self, address: str) -> bool:
        return address in self._confirm_due or address in self._writes

    async def _resync_one(self, address: str, kind: AddressKind) -> bool:
        if self._writing(address):
            return False  # our own write is in flight; its confirming GET reports it
        try:
            native = await self._get_native(address, kind)
        except TimeoutError:
            return False
        if self._writing(address):
            return False
        known = address in self._cache
        return self._apply(address, kind, native) and known

    async def _after_recall(self, address: str | None, kind: str, group: tuple[str, ...], seq: int) -> None:
        """After a load: wait for it to settle, re-read, report the recall (unless a newer load of the same
        type superseded it), then re-read once more for a slow load."""
        await self.clock.sleep(self.cfg.recall_settle_s)
        await self._recall_resync()
        if address is not None and self._recall_seq.get(kind) == seq:
            for other, active in list(self._recall_state.items()):
                if active and other != address and other.startswith(f"{kind}:"):
                    self._set_recall(other, False)
            for sibling in group:
                if sibling != address and address_kind(sibling) is AddressKind.RECALL:
                    self._set_recall(sibling, False)
            self._recall_state[address] = True
            self._emit_point(address, True, confirmed=True)  # always: this is the recall's confirmation
        await self.clock.sleep(_RECALL_RESYNC_AGAIN_S)
        await self._recall_resync()

    async def _recall_resync(self) -> None:
        points = self._readable(self._watched)
        if points and self._online:
            await self._resync(points)
        self._last_recall = self.clock.monotonic()  # values read here changed because of the recall

    def _set_recall(self, address: str, active: bool) -> None:
        if self._recall_state.get(address) is active:
            return
        self._recall_state[address] = active
        self._emit_point(address, active, confirmed=True)
