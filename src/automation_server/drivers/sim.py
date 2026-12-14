"""``sim``: an in-process simulated device with every capability (architecture §5.5).

Drives the demo instance and UI work without hardware. Config: ``latency_ms``, ``drop_rate``,
``start_offline`` and ``health_from``. :meth:`SimDriver.inject_external` simulates someone at the desk;
the admin "Simulate" card can switch it offline (:meth:`SimDriver.set_online`), inject changes and add
latency (:meth:`SimDriver.set_latency`). It reaches them through the driver-neutral
:attr:`SimDriver.simulation` hook (``drivers.base.Simulation``), never by importing this class.

Behaviour:

- **Addresses:** any string matching :data:`ADDRESS_RE` for every kind (the demo seed uses OSC-like paths
  such as ``/look/full`` and ``/main/st/mix/fader``).
- **Own writes are confirmed.** ``recall``/``set_level``/``set_mute`` change the simulated device after
  ``latency_ms`` and then emit a confirmed :class:`PointEvent` for the written address (always, even when
  the value did not change, like a console answering a confirm-GET). A command lost to ``drop_rate``, or
  one still in flight when the device goes offline, is never applied and never confirmed.
- **Recall groups are exclusive:** recalling one point reports the other points of ``group`` inactive
  (``False``, emitted only when they change). Recalling the active point again is harmless
  (``idempotent_recall``, like ``qlcplus.ws``); ``idempotent_recall = false`` in the config models a
  toggle path such as ``qlcplus.osc``, where the server never re-sends an active look.
- **Offline:** commands raise :class:`DeviceUnavailable` (the driver knows they would be lost) and
  ``read()`` returns ``None`` (no answer).
- **``health_from``:** borrows a sibling device's health capped at DEGRADED, like ``qlcplus.osc``
  (sibling ONLINE → ONLINE, UNKNOWN → UNKNOWN, DEGRADED/OFFLINE/ERROR/DISABLED → DEGRADED "no feedback").
- ``read()`` answers with the simulated value; a point never written answers with its kind's default
  (recall ``False``, level ``0.0``, mute ``False``) when it is watched, otherwise ``None``.

``history`` keeps the last commands the device received (for tests and the admin card).
"""

from __future__ import annotations

import collections
import random
import re
from collections.abc import Mapping, Sequence
from typing import ClassVar, Final, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from automation_server.core.mapping import clamp01
from automation_server.core.model import DeviceId
from automation_server.drivers.base import (
    AddressKind,
    BaseDriver,
    Capability,
    DeviceHealth,
    DeviceUnavailable,
    DiscoveredPoint,
    DriverContext,
    Health,
    InvalidAddress,
    PointEvent,
    PointValue,
    Simulation,
    Sink,
)

__all__ = ["ADDRESS_RE", "SimCommand", "SimConfig", "SimDriver"]

ADDRESS_RE: Final = re.compile(r"^[A-Za-z0-9/][A-Za-z0-9/_.:#-]{0,127}$")
HISTORY_SIZE: Final = 1000

_DEFAULTS: Final[Mapping[AddressKind, PointValue]] = {
    AddressKind.RECALL: False,
    AddressKind.LEVEL: 0.0,
    AddressKind.MUTE: False,
}
_MISSING: Final = object()
_BORROW_DOWN: Final = frozenset({Health.DEGRADED, Health.OFFLINE, Health.ERROR, Health.DISABLED})


class SimConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    latency_ms: int = Field(0, ge=0, le=10_000)
    """Delay before a command takes effect (and is confirmed) and before ``read()`` answers."""
    drop_rate: float = Field(0.0, ge=0.0, le=1.0)
    """Probability that a command is silently lost (and therefore never confirmed)."""
    start_offline: bool = False
    health_from: DeviceId | None = None
    """Device id whose health this device borrows, capped at DEGRADED (like ``qlcplus.osc``)."""
    idempotent_recall: bool = True
    """False models a toggle path (``qlcplus.osc``): an active look is never re-sent."""


SimOp = Literal["recall", "level", "mute"]


class SimCommand(NamedTuple):
    """One command the simulated device received."""

    op: SimOp
    address: str
    value: PointValue


class SimDriver(BaseDriver):
    kind: ClassVar[str] = "sim"
    config_model: ClassVar[type[BaseModel]] = SimConfig
    address_hints: ClassVar[Mapping[AddressKind, str]] = dict.fromkeys(
        AddressKind, "Any path, e.g. /look/full or /main/st/mix/fader"
    )

    def describe_endpoint(self) -> str:
        return f"in-process · {self.latency_ms} ms latency" if self.latency_ms else "in-process"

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
        super().__init__(device_id, config, context)
        cfg = config if isinstance(config, SimConfig) else SimConfig()
        self._latency_s = cfg.latency_ms / 1000.0
        self._drop_rate = cfg.drop_rate
        self._health_from = cfg.health_from
        self.idempotent_recall = cfg.idempotent_recall  # per device: false models a toggle path
        self._online = not cfg.start_offline
        self._started = False
        self._values: dict[str, PointValue] = {}
        self._sibling: DeviceHealth | None = None
        self._rng = random.Random()  # noqa: S311 - simulated packet loss, not cryptography
        self.history: collections.deque[SimCommand] = collections.deque(maxlen=HISTORY_SIZE)

    # ------------------------------------------------------------------ protocol
    def check_address(self, address: str, kind: AddressKind) -> None:
        if not ADDRESS_RE.fullmatch(address):
            raise InvalidAddress(f"sim: invalid address {address!r}")

    async def start(self, sink: Sink) -> None:
        await super().start(sink)
        self._started = True
        self._refresh_health()

    async def stop(self) -> None:
        self._started = False
        await super().stop()

    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None:
        self._accept("recall", address, True)
        changes: dict[str, PointValue] = {other: False for other in group if other != address}
        changes[address] = True
        self._deliver(address, changes)

    async def set_level(self, address: str, value: float) -> None:
        level = clamp01(float(value))
        self._accept("level", address, level)
        self._deliver(address, {address: level})

    async def set_mute(self, address: str, muted: bool) -> None:
        self._accept("mute", address, bool(muted))
        self._deliver(address, {address: bool(muted)})

    async def read(self, address: str) -> PointEvent | None:
        if not self._answering():
            return None
        await self.clock.sleep(self._latency_s)
        if not self._answering():
            return None
        value = self.value(address)
        if value is None:
            return None
        return PointEvent(self.device_id, address, value, True)

    async def discover(self) -> list[DiscoveredPoint]:
        points = dict(self.watched)
        return [
            DiscoveredPoint(address=address, kind=kind, label=address, group="sim")
            for address, kind in sorted(points.items())
        ]

    def sibling_health_changed(self, device_id: str, health: DeviceHealth) -> None:
        if device_id == self._health_from:
            self._sibling = health
            self._refresh_health()

    # ------------------------------------------------------------------ simulation controls
    @property
    def simulation(self) -> Simulation:
        """This driver is its own :class:`~automation_server.drivers.base.Simulation`."""
        return self

    @property
    def online(self) -> bool:
        return self._online

    @property
    def latency_ms(self) -> int:
        return round(self._latency_s * 1000)

    @property
    def drop_rate(self) -> float:
        """Share of commands silently lost (0..1; :meth:`set_drop_rate`)."""
        return self._drop_rate

    def value(self, address: str) -> PointValue:
        """The simulated device's current value (the kind's default for an unwritten watched point)."""
        if address in self._values:
            return self._values[address]
        kind = self.watched.get(address)
        return None if kind is None else _DEFAULTS[kind]

    def inject_external(self, address: str, value: PointValue) -> None:
        """Pretend someone changed ``address`` at the device (emits a confirmed PointEvent)."""
        if isinstance(value, float | int) and not isinstance(value, bool):
            value = clamp01(float(value))
        self._values[address] = value
        if self._answering():
            self._emit_point(address, value)

    def set_online(self, online: bool) -> None:
        """Switch the simulated device online/offline (health events follow)."""
        self._online = bool(online)
        self._refresh_health()

    def set_latency(self, latency_ms: int) -> None:
        self._latency_s = max(0, min(int(latency_ms), 10_000)) / 1000.0

    def set_drop_rate(self, drop_rate: float) -> None:
        self._drop_rate = clamp01(float(drop_rate))

    # ------------------------------------------------------------------ internals
    def _answering(self) -> bool:
        return self._started and self._online

    def _accept(self, op: SimOp, address: str, value: PointValue) -> None:
        if not self._answering():
            raise DeviceUnavailable(f"sim {self.device_id}: device is offline")
        self.history.append(SimCommand(op, address, value))

    def _deliver(self, address: str, changes: dict[str, PointValue]) -> None:
        if self._drop_rate > 0.0 and self._rng.random() < self._drop_rate:
            return  # lost on the wire: never applied, never confirmed
        self._spawn(self._apply_later(address, changes), name=f"sim:{self.device_id}:{address}")

    async def _apply_later(self, address: str, changes: dict[str, PointValue]) -> None:
        await self.clock.sleep(self._latency_s)
        if not self._answering():
            return
        for point, value in changes.items():
            previous = self._values.get(point, _MISSING)
            self._values[point] = value
            if point == address or previous != value:
                self._emit_point(point, value)

    def _refresh_health(self) -> None:
        if not self._started:
            return
        if not self._online:
            self._set_health(Health.OFFLINE, "simulated offline")
            return
        now = self.clock.time()
        if self._health_from is None:
            self._set_health(Health.ONLINE, last_seen=now)
            return
        borrowed = self._sibling or self.context.health_of(self._health_from)
        status = borrowed.status if borrowed is not None else Health.UNKNOWN
        if status in _BORROW_DOWN:
            self._set_health(Health.DEGRADED, f"no feedback ({self._health_from} {status})", last_seen=now)
        else:
            self._set_health(status, last_seen=now)
