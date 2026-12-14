"""The device-driver contract (architecture §5.1) and :class:`BaseDriver`.

**Contract every driver honours**

- *Normalized values.* Levels are 0..1 at this interface; the driver converts to native units.
  Mute is ``True`` = muted whatever the device polarity. Recall points report ``True`` while active.
- *Idempotent state.* Device pushes are deduplicated and emitted only on change; consumers still treat
  each :class:`PointEvent` as absolute state, never as a delta.
- *Coalesced level writes* per address (``drivers.common.coalesce``): first value at once, then at
  most one per 33-50 ms, and always the final value.
- *Own reconnects.* A driver reconnects by itself and re-syncs every watched point afterwards.
- *Never blocks start-up.* ``start()`` spawns tasks and returns; it never waits for the device.
- *No dangerous commands.* ``check_address`` is an allowlist, not a denylist.

- *Scene-group hints* (optional; ``ControlService`` reads them with ``getattr`` so plug-in drivers
  that do not define them get the safe default):

  - ``idempotent_recall`` (bool, default False): recalling the point that is already active is
    harmless and stops the group's other members again (``qlcplus.ws``: starting a running function
    is a no-op; ``sim``). Then the main screen may re-apply the shown look, and Re-send is allowed
    while it is confirmed. False for toggle paths (``qlcplus.osc``: a second pulse turns the look off)
    and for consoles where a recall resets state (``x32.osc`` scene loads).
  - ``recall_group_note`` (str, default ""): non-empty when the driver ignores ``group`` and
    exclusivity has to come from the device itself; the validator shows it once per scene group.
  - ``can_confirm(address)`` (see ``ControlService`` §7.3 step 5).
  - ``command_points(points)``: after every ``watch()``, the service passes every address the driver
    is sent commands at (``{address: kind}``, broken controls included), so a driver can check them
    before a show instead of mid-command (``qlcplus.ws`` resolves its looks' functions at connect and
    on every catalog refresh and reports the ones it cannot serve as binding errors; it also drops
    stops owed to addresses nothing binds any more). ``BaseDriver`` keeps them in
    :attr:`BaseDriver.commanded`.

- *Incomplete recalls.* A recall that started the target but could not stop every ``group`` member
  (an unresolvable member, or the link dropped between the start and the stops) raises
  :class:`RecallIncomplete` instead of returning quietly or raising :class:`DeviceUnavailable`.
  :class:`DeviceUnavailable` keeps meaning "nothing was sent".

- *Runtime binding errors.* A point the driver cannot serve (a QLC+ function name that is missing,
  duplicated or contains ``|``; architecture §5.4, §6.4) is reported with
  ``BaseDriver._emit_binding_error(address, reason)`` and cleared with ``reason=None`` once it
  resolves again. The driver never guesses.

**Construction convention.** The registry instantiates drivers as
``DriverClass(device_id, config, context)`` where ``config`` is an instance of the class's
``config_model`` (validated from the device row's ``config`` JSON) and ``context`` is a
:class:`DriverContext`. ``BaseDriver.__init__`` has exactly that signature.

``__init__`` must be cheap and **must not touch the event loop** (no ``asyncio.create_task``, no
``get_running_loop``, no sockets): ``automation-server check`` and ``core.validate`` build drivers
without a loop to call ``capabilities`` and ``check_address``. Open sockets and spawn tasks in
:meth:`Driver.start`.

**Events** go to the sink as :data:`DriverEvent`: :class:`PointEvent` (a value), :class:`HealthEvent`
(device health) and :class:`BindingErrorEvent` (a point became unusable, or usable again).
``ControlService`` consumes them in its single event-pump task:

- ``PointEvent`` → reconcile the controls bound to ``(device_id, address)``;
- ``HealthEvent`` → availability of every control bound to the device, ``reassert_on``, ``health``
  messages; the ``DeviceManager`` also forwards it to every other driver's
  :meth:`Driver.sibling_health_changed` (``health_from``);
- ``BindingErrorEvent`` → every control bound to that point is marked broken with ``error`` (merged
  into ``ControlService.broken()`` and the validation report as an ``Issue`` with code
  ``"binding_error"``) and its state is published with ``available=False`` and that error; an event
  with ``error=None`` clears it.

**Simulation hook.** A driver that can be steered from the admin *Simulate* card (the ``sim`` driver)
exposes a :class:`Simulation` from its ``simulation`` attribute; every other driver answers ``None``
(:attr:`BaseDriver.simulation`). Callers use :func:`simulation_of`, so neither ``core.simulate`` nor
the web layer needs to know which driver class it is talking to, and plug-in drivers (which need not
subclass :class:`BaseDriver`) may offer one too.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Final, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from automation_server.clock import Clock, SystemClock

__all__ = [
    "AddressKind",
    "BaseDriver",
    "BindingErrorEvent",
    "Capability",
    "DeviceHealth",
    "DeviceUnavailable",
    "DiscoveredPoint",
    "Driver",
    "DriverConfigError",
    "DriverContext",
    "DriverEvent",
    "EmptyConfig",
    "Health",
    "HealthEvent",
    "InvalidAddress",
    "NotSupported",
    "PointEvent",
    "PointValue",
    "RecallIncomplete",
    "SimulatedCommand",
    "Simulation",
    "Sink",
    "simulation_of",
]

log = logging.getLogger(__name__)


class Capability(enum.Flag):
    NONE = 0
    RECALL = enum.auto()  # fire a scene / look / preset
    LEVEL = enum.auto()  # set a normalized 0..1 level
    MUTE = enum.auto()  # set a mute (True = muted, whatever the device's polarity)
    READ = enum.auto()  # read a point on demand
    SUBSCRIBE = enum.auto()  # device pushes changes, including those made by others
    HEALTH = enum.auto()  # can tell online from offline
    DISCOVER = enum.auto()  # can list its own points for the admin UI


class AddressKind(enum.StrEnum):
    RECALL = "recall"
    LEVEL = "level"
    MUTE = "mute"


class Health(enum.StrEnum):
    ONLINE = "online"
    DEGRADED = "degraded"
    OFFLINE = "offline"
    UNKNOWN = "unknown"
    DISABLED = "disabled"
    ERROR = "error"  # misconfigured (bad credentials, bad config)

    @property
    def severity(self) -> int:
        """How bad this status is, for "the worst of" (group chips, health history, sorting):
        ERROR 5 > OFFLINE 4 > DEGRADED 3 > UNKNOWN 2 > ONLINE 1 > DISABLED 0. The one ranking; the
        kiosk page gets it in its model (``healthRank``)."""
        return _HEALTH_SEVERITY[self]


_HEALTH_SEVERITY: Final[dict[Health, int]] = {
    Health.ERROR: 5,
    Health.OFFLINE: 4,
    Health.DEGRADED: 3,
    Health.UNKNOWN: 2,
    Health.ONLINE: 1,
    Health.DISABLED: 0,
}


@dataclass(frozen=True, slots=True)
class DeviceHealth:
    status: Health
    detail: str = ""
    """Technical detail for the admin UI (may contain hosts or error text). Never sent to panel
    sockets: they get ``status`` only (``live.protocol.health_message(include_detail=False)``)."""
    last_seen: float | None = None
    """**Wall-clock** epoch seconds (``clock.time()``) of the last datagram/frame from the device, if
    known — for display. Drivers keep their own monotonic timestamps for timeouts."""


PointValue = float | bool | None


@dataclass(frozen=True, slots=True)
class PointEvent:
    """ "This address now has this value"."""

    device_id: str
    address: str
    value: PointValue
    """Level 0..1, mute bool, recall: True = active / False = inactive."""
    confirmed: bool
    """Reported by the device (push, reply, poll), not assumed."""


@dataclass(frozen=True, slots=True)
class HealthEvent:
    device_id: str
    health: DeviceHealth


@dataclass(frozen=True, slots=True)
class BindingErrorEvent:
    """A point the driver cannot serve at runtime (``error``), or can again (``error=None``).

    Example: QLC+ reports two functions named "Full", so ``function:Full`` is ambiguous. The text is
    shown in admin and on the broken control; keep it short and free of credentials.
    """

    device_id: str
    address: str
    error: str | None


DriverEvent = PointEvent | HealthEvent | BindingErrorEvent
Sink = Callable[[DriverEvent], None]
"""Event callback. MUST be O(1) and non-blocking (e.g. ``queue.put_nowait``)."""


@dataclass(frozen=True, slots=True)
class DiscoveredPoint:
    """A point a driver can offer the admin UI (e.g. "DCA 1 (MICS)" or a QLC+ function)."""

    address: str
    kind: AddressKind
    label: str
    group: str = ""
    detail: str = ""


class DeviceUnavailable(Exception):
    """The driver knows the command would be lost (e.g. its WebSocket is down)."""


class RecallIncomplete(Exception):
    """A recall that went out only in part: ``started`` says whether the target was started, and
    ``unstopped`` lists the ``group`` addresses that may still be running (they could not be resolved,
    or the link dropped before their stop was sent). Raised after everything that could be sent was
    sent; :class:`DeviceUnavailable` means nothing was sent at all."""

    def __init__(self, message: str, *, started: bool, unstopped: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.started = started
        self.unstopped: tuple[str, ...] = tuple(dict.fromkeys(unstopped))


class InvalidAddress(ValueError):
    """``check_address`` rejected an address (unknown, malformed or not allowlisted)."""


class NotSupported(Exception):
    """The driver does not support this operation."""


class DriverConfigError(ValueError):
    """A device row's config (or secret) is unusable for its driver."""


class EmptyConfig(BaseModel):
    """``config_model`` for drivers without settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def _no_health(_device_id: str) -> DeviceHealth | None:
    return None


@dataclass(frozen=True, slots=True)
class DriverContext:
    """Runtime services handed to every driver at construction."""

    clock: Clock = field(default_factory=SystemClock)
    secret: str | None = field(default=None, repr=False)
    """The resolved value of the device's ``secret`` reference, if it has one (never in ``repr``)."""
    health_of: Callable[[str], DeviceHealth | None] = _no_health
    """Look up a sibling device's current health (``qlcplus.osc`` ``health_from``)."""


@runtime_checkable
class Driver(Protocol):
    kind: ClassVar[str]  # e.g. "x32.osc"
    config_model: ClassVar[type[BaseModel]]  # validates the device row's config JSON
    device_id: str

    @property
    def capabilities(self) -> Capability: ...  # may depend on config (e.g. OSC feedback on/off)

    def check_address(self, address: str, kind: AddressKind) -> None: ...  # pure; raises InvalidAddress

    async def start(self, sink: Sink) -> None: ...  # spawn tasks; NEVER wait for the device to answer

    async def stop(self) -> None: ...

    def health(self) -> DeviceHealth: ...

    def watch(self, points: Mapping[str, AddressKind]) -> None: ...  # what to resync / poll / report

    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None: ...  # group = siblings

    async def set_level(self, address: str, value: float) -> None: ...

    async def set_mute(self, address: str, muted: bool) -> None: ...

    async def read(self, address: str) -> PointEvent | None:
        """Ask the device now and **return** the event (None when it did not answer). It is not also
        emitted to the sink; the caller applies the returned event itself."""
        ...

    async def discover(self) -> list[DiscoveredPoint]: ...

    def sibling_health_changed(self, device_id: str, health: DeviceHealth) -> None:
        """Called by the ``DeviceManager`` whenever another device's health changes (``health_from``).
        Must be O(1) and non-blocking; most drivers ignore it."""
        ...


class SimulatedCommand(Protocol):
    """One command a simulated device received (newest last in :attr:`Simulation.history`)."""

    @property
    def op(self) -> str: ...  # "recall", "level" or "mute"

    @property
    def address(self) -> str: ...

    @property
    def value(self) -> PointValue: ...


@runtime_checkable
class Simulation(Protocol):
    """The runtime knobs of a simulated device: what the admin *Simulate* card shows and changes.

    Runtime only: nothing here is saved, and it resets when the driver restarts."""

    @property
    def online(self) -> bool: ...

    @property
    def latency_ms(self) -> int: ...

    @property
    def drop_rate(self) -> float: ...  # share of commands silently lost, 0..1

    @property
    def watched(self) -> Mapping[str, AddressKind]: ...

    @property
    def history(self) -> Sequence[SimulatedCommand]: ...  # recent commands, oldest first

    def value(self, address: str) -> PointValue: ...  # the simulated device's current value

    def inject_external(self, address: str, value: PointValue) -> None: ...  # "someone at the desk"

    def set_online(self, online: bool) -> None: ...

    def set_latency(self, latency_ms: int) -> None: ...

    def set_drop_rate(self, drop_rate: float) -> None: ...


def simulation_of(driver: object) -> Simulation | None:
    """The driver's :class:`Simulation`, or None when it is not a simulated device (or is None)."""
    simulation = getattr(driver, "simulation", None)
    return simulation if isinstance(simulation, Simulation) else None


class BaseDriver:
    """Defaults for drivers: unsupported operations raise :class:`NotSupported`, plus event emission,
    change-only health reporting and background-task bookkeeping.

    Subclasses set ``kind``, ``config_model`` and ``base_capabilities`` and override what they support.
    """

    kind: ClassVar[str] = ""
    config_model: ClassVar[type[BaseModel]] = EmptyConfig
    base_capabilities: ClassVar[Capability] = Capability.NONE
    icon: ClassVar[str] = ""
    """Icon (web sprite name) for this kind of device in the admin UI; "" lets the UI guess."""
    address_hints: ClassVar[Mapping[AddressKind, str]] = {}
    """The helper line under an address field, per address kind (the admin control form)."""
    idempotent_recall: bool = False
    """Recalling the active point again is harmless and re-stops the group (module docstring)."""
    recall_group_note: ClassVar[str] = ""
    """Non-empty when ``recall`` ignores ``group``: how exclusivity must be set up on the device."""

    @classmethod
    def address_hint(cls, kind: AddressKind, address: str) -> str:
        """The helper line under an address field of this driver (may depend on what was typed). The
        admin UI asks the driver instead of keeping per-driver tables, so plug-in drivers get hints."""
        return cls.address_hints.get(kind, "")

    def describe_endpoint(self) -> str:
        """Where the device lives, for the admin UI (``192.0.2.10:10023``, a URL); "" when unknown."""
        return ""

    def __init__(self, device_id: str, config: BaseModel, context: DriverContext | None = None) -> None:
        self.device_id = device_id
        self.config = config
        self.context = context or DriverContext()
        self.clock: Clock = self.context.clock
        self._sink: Sink | None = None
        self._health = DeviceHealth(Health.UNKNOWN)
        self._watched: dict[str, AddressKind] = {}
        self._commanded: dict[str, AddressKind] | None = None
        self._binding_errors: dict[str, str] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.kind} {self.device_id!r} {self._health.status}>"

    # ------------------------------------------------------------------ protocol defaults
    @property
    def capabilities(self) -> Capability:
        return self.base_capabilities

    def check_address(self, address: str, kind: AddressKind) -> None:
        raise InvalidAddress(f"{self.kind or type(self).__name__} accepts no {kind} addresses: {address!r}")

    async def start(self, sink: Sink) -> None:
        self._sink = sink

    async def stop(self) -> None:
        await self._cancel_tasks()
        self._sink = None

    def health(self) -> DeviceHealth:
        return self._health

    def watch(self, points: Mapping[str, AddressKind]) -> None:
        self._watched = dict(points)

    @property
    def watched(self) -> Mapping[str, AddressKind]:
        return self._watched

    def command_points(self, points: Mapping[str, AddressKind]) -> None:
        """Every address commands are sent to (optional hook, see the module docstring)."""
        self._commanded = dict(points)

    @property
    def commanded(self) -> Mapping[str, AddressKind] | None:
        """The last :meth:`command_points` set (None until the service sent one)."""
        return self._commanded

    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None:
        raise NotSupported(f"{self.kind}: recall")

    async def set_level(self, address: str, value: float) -> None:
        raise NotSupported(f"{self.kind}: set_level")

    async def set_mute(self, address: str, muted: bool) -> None:
        raise NotSupported(f"{self.kind}: set_mute")

    async def read(self, address: str) -> PointEvent | None:
        raise NotSupported(f"{self.kind}: read")

    async def discover(self) -> list[DiscoveredPoint]:
        raise NotSupported(f"{self.kind}: discover")

    # ------------------------------------------------------------------ hooks
    @property
    def simulation(self) -> Simulation | None:
        """The admin *Simulate* knobs of a simulated device (:class:`Simulation`); None for real ones."""
        return None

    def sibling_health_changed(self, device_id: str, health: DeviceHealth) -> None:
        """Called by the DeviceManager whenever another device's health changes (default: ignore)."""

    # ------------------------------------------------------------------ helpers for subclasses
    def _emit(self, event: DriverEvent) -> None:
        if self._sink is None:
            return
        try:
            self._sink(event)
        except Exception:  # a broken sink must never kill a driver task
            log.exception("%s: event sink raised", self.device_id)

    def _emit_point(self, address: str, value: PointValue, *, confirmed: bool = True) -> None:
        self._emit(PointEvent(self.device_id, address, value, confirmed))

    def _emit_binding_error(self, address: str, error: str | None) -> None:
        """Report that ``address`` is unusable (``error``) or usable again (``None``); see
        :class:`BindingErrorEvent`. Emitted only when the error for that address changes."""
        if self._binding_errors.get(address) == error:
            return
        if error is None:
            self._binding_errors.pop(address, None)
        else:
            self._binding_errors[address] = error
        self._emit(BindingErrorEvent(self.device_id, address, error))

    @property
    def binding_errors(self) -> Mapping[str, str]:
        """Addresses currently reported unusable → reason."""
        return dict(self._binding_errors)

    def _set_health(self, status: Health, detail: str = "", *, last_seen: float | None = None) -> bool:
        """Update health; emit a :class:`HealthEvent` only when status or detail changed.

        ``last_seen`` is wall-clock epoch seconds (``self.clock.time()``)."""
        changed = status != self._health.status or detail != self._health.detail
        seen = last_seen if last_seen is not None else self._health.last_seen
        self._health = DeviceHealth(status, detail, seen)
        if changed:
            self._emit(HealthEvent(self.device_id, self._health))
        return changed

    def _spawn(self, coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task[Any]:
        """Start a background task that is cancelled by :meth:`stop` and logged if it crashes."""
        task = asyncio.create_task(coro, name=name or f"{self.kind}:{self.device_id}")
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("%s: task %s crashed", self.device_id, task.get_name(), exc_info=exc)

    async def _cancel_tasks(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
