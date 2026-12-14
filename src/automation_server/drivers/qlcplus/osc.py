"""``qlcplus.osc``: commands to QLC+'s OSC input plugin over UDP (architecture §5.4).

- Port = 7700 + (universe − 1). Paths are any ``/[a-z0-9/_-]+`` (:data:`PATH_RE`); the show-controller
  ``/show/look/<slug>`` prefix lives in seed data, not here.
- Recall: pulse ``1.0``, wait ``pulse_hold_s`` (0.05), send ``0.0`` (floats). Bound to Toggle buttons in
  a Solo Frame, so QLC+ provides exclusivity and ``group`` is ignored (``recall_group_note`` says so
  in validation). A second pulse turns the look off, so ``idempotent_recall`` stays False: the server
  never re-sends a look that is already active. Pulses on one path never overlap, and the release is
  sent even if the caller is cancelled mid-pulse.
- Level: float 0..1 (clamped) to the path (VC slider or Grand Master input binding), coalesced per
  address at ``level_hz``.
- Optional feedback listener on ``feedback_port`` that accepts datagrams **only from the QLC+ host's
  IP** (others are dropped and counted in :attr:`QlcOscDriver.dropped_foreign`; the first drop from
  each source is logged, later ones only counted). With it, capabilities gain SUBSCRIBE and HEALTH,
  and feedback for watched paths becomes confirmed events: a recall path is active while its
  feedback is above 0 (button on, or "monitoring"), a level path reports the float.
  **UDP sources can be spoofed**, so the filter only keeps honest mistakes out: enable feedback only
  on an isolated lighting network with UDP 7700 and the feedback port firewalled to the QLC+ host,
  and set ``feedback_bind`` to the lighting interface's address rather than every interface. QLC+'s
  own OSC input is unauthenticated too, so the same attacker could drive the looks directly.
- A host *name* is re-resolved every ``resolve_every_s`` (300 s); when its address changes (a DHCP
  lease, a re-pointed DNS name) the command socket and the feedback filter move with it.
- Health: UNKNOWN (nothing to probe); ONLINE while feedback is recent (``feedback_fresh_s``); with
  ``health_from`` it borrows a sibling device's health (via ``DriverContext.health_of`` at start and
  ``sibling_health_changed`` afterwards) **capped at DEGRADED**: a sibling that is OFFLINE or in ERROR
  shows here as DEGRADED "no feedback", because commands may still get through over OSC, so the
  controls stay available; so does a DISABLED sibling (OSC-only mode). Without ``health_from`` and
  without ``feedback_port`` nothing can ever report back: once the command socket is open the device
  is DEGRADED "send only" (never "connecting" forever). OFFLINE only when the command socket cannot be
  opened (for example the host name does not resolve); DEGRADED when the feedback listener cannot bind.

UDP gives no delivery guarantee and QLC+ never acknowledges input (QLC+ research §3), so without
feedback every command is one-way and the service marks it ASSUMED. ``start()`` never waits: name
resolution and both sockets are opened by a background task that retries with backoff.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import re
import socket
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field

from automation_server.drivers.base import (
    AddressKind,
    BaseDriver,
    Capability,
    DeviceHealth,
    DeviceUnavailable,
    DriverConfigError,
    DriverContext,
    Health,
    InvalidAddress,
    Sink,
)
from automation_server.drivers.common.backoff import Backoff, Jitter
from automation_server.drivers.common.coalesce import Coalescer
from automation_server.drivers.common.osc import OscMessage, decode, encode
from automation_server.drivers.qlcplus.hashing import qlc_ui_channel

__all__ = ["PATH_RE", "QlcOscConfig", "QlcOscDriver"]

log = logging.getLogger(__name__)

PATH_RE: Final = re.compile(r"^/[a-z0-9/_-]{1,200}$")
ALL_INTERFACES: Final = "0.0.0.0"  # noqa: S104 - QLC+ sends feedback from the LAN; sources are filtered
LEVEL_STEPS: Final = 255  # QLC+ turns a float f into (char)(255·f)
MAX_LOGGED_SOURCES: Final = 32
"""Foreign feedback sources that get one log line each; any further drops are only counted."""


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class QlcOscConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = Field(min_length=1, max_length=253)
    port: int = Field(7700, ge=1, le=65535)
    pulse_hold_s: float = Field(0.05, ge=0.01, le=1.0)
    feedback_port: int | None = Field(None, ge=1, le=65535)
    health_from: str | None = None
    """Device id whose health this device borrows, capped at DEGRADED."""
    level_hz: float = Field(30.0, gt=0, le=60.0)
    feedback_bind: str = Field(ALL_INTERFACES, min_length=1, max_length=253)
    """Local address the feedback listener binds (default: every IPv4 interface; prefer the
    lighting network interface's address)."""
    feedback_fresh_s: float = Field(60.0, gt=0, le=3600)
    """Feedback counts as recent (health ONLINE) for this long after the last datagram. QLC+ only
    sends feedback when a bound widget changes, so silence alone is not an outage."""
    resolve_every_s: float = Field(300.0, ge=1, le=86_400)
    """How often a host *name* is resolved again (an IP address is never re-resolved)."""


class _Datagrams(asyncio.DatagramProtocol):
    """Hands datagrams to a callback; socket errors (ICMP unreachable…) are logged, never raised."""

    def __init__(self, name: str, on_datagram: Callable[[bytes, Any], None] | None = None) -> None:
        self._name = name
        self._on_datagram = on_datagram

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if self._on_datagram is not None:
            self._on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        log.debug("%s: socket error: %s", self._name, exc)


class QlcOscDriver(BaseDriver):
    kind: ClassVar[str] = "qlcplus.osc"
    config_model: ClassVar[type[BaseModel]] = QlcOscConfig
    recall_group_note: ClassVar[str] = (
        "QLC+ OSC ignores the look group: every look of this control, hidden ones included, must be a "
        "Toggle button in one QLC+ Solo Frame, or two looks can run at once"
    )
    base_capabilities: ClassVar[Capability] = Capability.RECALL | Capability.LEVEL
    icon: ClassVar[str] = "lightbulb"
    address_hints: ClassVar[Mapping[AddressKind, str]] = {
        AddressKind.RECALL: "An OSC path bound to a Virtual Console button, e.g. /look/full",
        AddressKind.LEVEL: "An OSC path bound to a Virtual Console slider, e.g. /master",
        AddressKind.MUTE: "QLC+ has no mutes",
    }

    @classmethod
    def address_hint(cls, kind: AddressKind, address: str) -> str:
        """With a path typed: the QLC+ input channel to bind the Virtual Console widget to."""
        if not address:
            return cls.address_hints.get(kind, "")
        if not PATH_RE.fullmatch(address):
            return "Not a valid OSC path: use lowercase /segments, e.g. /look/full"
        return f"QLC+ input channel {qlc_ui_channel(address)} (bind the Virtual Console widget to it)."

    def describe_endpoint(self) -> str:
        config = self.config
        return f"{config.host}:{config.port}" if isinstance(config, QlcOscConfig) else ""

    def __init__(self, device_id: str, config: BaseModel, context: DriverContext | None = None) -> None:
        super().__init__(device_id, config, context)
        if not isinstance(config, QlcOscConfig):
            raise DriverConfigError(f"{self.kind} needs a QlcOscConfig, got {type(config).__name__}")
        self._cfg = config
        self._transport: asyncio.DatagramTransport | None = None
        self._listener: asyncio.DatagramTransport | None = None
        self._host_ips: frozenset[str] = frozenset()
        self._send_error: str | None = None
        self._listen_error: str | None = None
        self._last_feedback: float | None = None
        """Monotonic time of the last accepted feedback datagram."""
        self._feedback_fresh = False
        self._expiry: asyncio.Task[None] | None = None
        self._sibling: DeviceHealth | None = None
        self._reported: dict[str, bool | int] = {}
        self._pulse_locks: dict[str, asyncio.Lock] = {}
        self._coalescer: Coalescer[str, float] | None = None
        self._stopping = False
        self._foreign_logged: set[str] = set()
        self.dropped_foreign = 0
        """Feedback datagrams dropped because they did not come from the QLC+ host."""
        self.dropped_malformed = 0
        """Feedback datagrams from the QLC+ host that were not valid OSC messages."""

    # ------------------------------------------------------------------ protocol
    @property
    def capabilities(self) -> Capability:
        caps = self.base_capabilities
        config = self.config
        if isinstance(config, QlcOscConfig) and config.feedback_port is not None:
            caps |= Capability.SUBSCRIBE | Capability.HEALTH
        return caps

    def check_address(self, address: str, kind: AddressKind) -> None:
        if kind not in (AddressKind.RECALL, AddressKind.LEVEL) or not PATH_RE.fullmatch(address):
            raise InvalidAddress(f"qlcplus.osc: {address!r} is not a valid {kind} path")

    def can_confirm(self, address: str) -> bool:
        """Whether commands to ``address`` can ever be confirmed: only with a feedback listener
        (QLC+ never acknowledges OSC input). A hint for ``ControlService`` §7.3 step 5."""
        return self._cfg.feedback_port is not None

    @property
    def ready(self) -> bool:
        """True once the command socket is open."""
        return self._transport is not None and not self._transport.is_closing()

    def input_channel(self, address: str) -> int:
        """The QLC+ input channel an OSC path maps to, as the QLC+ UI shows it (raw CRC-16 + 1), so
        an integrator can bind VC widgets without auto-detect."""
        if not PATH_RE.fullmatch(address):
            raise InvalidAddress(f"qlcplus.osc: {address!r} is not a valid path")
        return qlc_ui_channel(address)

    async def start(self, sink: Sink) -> None:
        await super().start(sink)
        self._stopping = False
        interval = 1.0 / self._cfg.level_hz
        self._coalescer = Coalescer(
            self._send_level, interval=interval, clock=self.clock, name=f"{self.device_id}:level"
        )
        if self._cfg.health_from:
            self._sibling = self.context.health_of(self._cfg.health_from)
        self._update_health()
        self._spawn(self._open(), name=f"{self.kind}:{self.device_id}:open")

    async def stop(self) -> None:
        # Feedback first and before any await: a datagram arriving while tasks are being cancelled
        # would otherwise spawn a freshness timer that nothing cancels.
        self._stopping = True
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        if self._coalescer is not None:
            await self._coalescer.aclose(flush=True)  # the final level still goes out
            self._coalescer = None
        await super().stop()
        for transport in (self._transport, self._listener):
            if transport is not None:
                transport.close()
        self._transport = self._listener = None

    def sibling_health_changed(self, device_id: str, health: DeviceHealth) -> None:
        if device_id == self._cfg.health_from:
            self._sibling = health
            self._update_health()

    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None:
        """Pulse ``1.0`` → ``pulse_hold_s`` → ``0.0``; ``group`` is ignored (the Solo Frame is exclusive)."""
        self.check_address(address, AddressKind.RECALL)
        self._require_transport()
        lock = self._pulse_locks.setdefault(address, asyncio.Lock())
        async with lock:
            self._send(address, 1.0)
            try:
                await self.clock.sleep(self._cfg.pulse_hold_s)
            finally:
                try:
                    self._send(address, 0.0)
                except DeviceUnavailable:
                    log.debug("%s: socket closed before the release of %s", self.device_id, address)

    async def set_level(self, address: str, value: float) -> None:
        self.check_address(address, AddressKind.LEVEL)
        self._require_transport()
        if not math.isfinite(value):
            raise ValueError(f"level must be finite, got {value!r}")
        if self._coalescer is None:
            raise DeviceUnavailable("driver is not started")
        self._coalescer.submit(address, min(1.0, max(0.0, float(value))))

    # ------------------------------------------------------------------ sockets
    async def _open(self) -> None:
        """Resolve the host, open the command socket, then start the feedback listener (optional)
        and keep following the host name's address."""
        cfg = self._cfg
        backoff = Backoff(base=0.5, cap=30.0, jitter=Jitter.FULL)
        while self._transport is None:
            try:
                infos = await self._resolve()
                self._host_ips = frozenset(str(info[4][0]) for info in infos)
                transport = await self._connect(infos[0][4])
            except OSError as exc:
                self._send_error = f"cannot reach {cfg.host}:{cfg.port}: {exc}"
                self._update_health()
                await self.clock.sleep(backoff.next())
                continue
            self._transport = transport
            self._send_error = None
            self._update_health()
        if cfg.feedback_port is not None:
            self._spawn(self._listen(cfg.feedback_port), name=f"{self.kind}:{self.device_id}:listen")
        if not _is_ip_literal(cfg.host):
            await self._follow_host()

    async def _resolve(self) -> list[Any]:
        cfg = self._cfg
        infos = await asyncio.get_running_loop().getaddrinfo(
            cfg.host, cfg.port, family=socket.AF_INET, type=socket.SOCK_DGRAM
        )
        if not infos:
            raise OSError(f"{cfg.host} has no IPv4 address")
        return list(infos)

    async def _connect(self, remote: Any) -> asyncio.DatagramTransport:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Datagrams(f"{self.device_id}:send"), remote_addr=remote
        )
        return transport

    async def _follow_host(self) -> None:
        """Re-resolve the host name periodically; move the command socket and the feedback source
        filter when its address set changes. A failed lookup keeps the current address."""
        cfg = self._cfg
        while True:
            await self.clock.sleep(cfg.resolve_every_s)
            try:
                infos = await self._resolve()
                ips = frozenset(str(info[4][0]) for info in infos)
                if ips == self._host_ips:
                    continue
                transport = await self._connect(infos[0][4])
            except OSError as exc:
                log.debug(
                    "%s: re-resolving %s failed (keeping the old address): %s", self.device_id, cfg.host, exc
                )
                continue
            old, self._transport, self._host_ips = self._transport, transport, ips
            log.info("%s: %s now resolves to %s", self.device_id, cfg.host, ", ".join(sorted(ips)))
            if old is not None:
                old.close()

    async def _listen(self, port: int) -> None:
        loop = asyncio.get_running_loop()
        backoff = Backoff(base=0.5, cap=30.0, jitter=Jitter.FULL)
        while self._listener is None and not self._stopping:
            try:
                listener, _ = await loop.create_datagram_endpoint(
                    lambda: _Datagrams(f"{self.device_id}:feedback", self._on_feedback),
                    local_addr=(self._cfg.feedback_bind, port),
                    family=socket.AF_INET,
                )
            except OSError as exc:
                self._listen_error = f"cannot listen for feedback on UDP {port}: {exc.strerror or exc}"
                self._update_health()
                await self.clock.sleep(backoff.next())
                continue
            if self._stopping:
                listener.close()
                return
            self._listener = listener
            self._listen_error = None
            self._update_health()

    def _require_transport(self) -> asyncio.DatagramTransport:
        transport = self._transport
        if transport is None or transport.is_closing():
            raise DeviceUnavailable(self._send_error or "OSC socket is not open yet")
        return transport

    def _send(self, address: str, value: float) -> None:
        self._require_transport().sendto(encode(address, float(value)))

    def _send_level(self, address: str, value: float) -> None:
        self._send(address, value)

    # ------------------------------------------------------------------ feedback
    def _on_feedback(self, data: bytes, addr: Any) -> None:
        if self._stopping:
            return
        if not isinstance(addr, tuple) or not addr or addr[0] not in self._host_ips:
            self.dropped_foreign += 1
            source = str(addr[0]) if isinstance(addr, tuple) and addr else "unknown"
            if source not in self._foreign_logged and len(self._foreign_logged) < MAX_LOGGED_SOURCES:
                self._foreign_logged.add(source)
                log.warning(
                    "%s: dropped OSC feedback from %s: only the QLC+ host may send it "
                    "(further datagrams from that source are counted, not logged)",
                    self.device_id,
                    source,
                )
            return
        message = decode(data)
        if message is None:
            self.dropped_malformed += 1
            return
        self._last_feedback = self.clock.monotonic()
        if not self._feedback_fresh:
            self._feedback_fresh = True
            if self._expiry is None or self._expiry.done():
                name = f"{self.kind}:{self.device_id}:fresh"
                self._expiry = self._spawn(self._expire_feedback(), name=name)
        self._update_health(last_seen=self.clock.time())
        self._map_feedback(message)

    def _map_feedback(self, message: OscMessage) -> None:
        kind = self.watched.get(message.address)
        value = message.first
        if kind is None or isinstance(value, bool) or not isinstance(value, float):
            return  # QLC+ feedback is always a single float in 0..1
        level = min(1.0, max(0.0, value))
        if kind is AddressKind.RECALL:
            active = level > 0.0
            if self._reported.get(message.address) != active:
                self._reported[message.address] = active
                self._emit_point(message.address, active, confirmed=True)
        elif kind is AddressKind.LEVEL:
            step = round(level * LEVEL_STEPS)
            if self._reported.get(message.address) != step:
                self._reported[message.address] = step
                self._emit_point(message.address, level, confirmed=True)

    async def _expire_feedback(self) -> None:
        while self._last_feedback is not None:
            remaining = self._last_feedback + self._cfg.feedback_fresh_s - self.clock.monotonic()
            if remaining <= 0:
                break
            await self.clock.sleep(remaining)
        self._feedback_fresh = False
        self._update_health()

    # ------------------------------------------------------------------ health
    def _compute_health(self) -> tuple[Health, str]:
        if self._send_error is not None:
            return Health.OFFLINE, self._send_error
        if self._feedback_fresh:
            return Health.ONLINE, "feedback received"
        if self._listen_error is not None:
            return Health.DEGRADED, self._listen_error
        sibling, name = self._sibling, self._cfg.health_from
        if name and sibling is not None:
            if sibling.status is Health.ONLINE:
                return Health.ONLINE, f"health from {name}"
            if sibling.status in (Health.DEGRADED, Health.OFFLINE, Health.ERROR, Health.DISABLED):
                # OSC-only mode (the read-back device switched off) is a deliberate, working setup:
                # commands go out, nothing confirms them (architecture §5.4) — never "connecting".
                return Health.DEGRADED, f"no feedback ({name} is {sibling.status})"
        if not name and self._cfg.feedback_port is None and self._transport is not None:
            return Health.DEGRADED, "send only: no feedback configured"
        return Health.UNKNOWN, ""

    def _update_health(self, *, last_seen: float | None = None) -> None:
        status, detail = self._compute_health()
        self._set_health(status, detail, last_seen=last_seen)
