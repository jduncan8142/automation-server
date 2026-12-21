"""``ControlService``: authorize → cap → route to drivers → optimistic state → reconcile
(architecture §6.5, §7.2-7.3).

Command path (§7.3)::

    command(actor, control, op, value):
      1. authorize + cap (§6.5)              -> CommandResult(ok=False, code="forbidden") / clamp
      2. broken or not available             -> ok=False, error="Lights offline"   (never queue)
      3. scene_group select of the option that is already PENDING/CONFIRMED/ASSUMED (or ERROR while
         its feedback reports it running) -> ok, noop (protects QLC+ Toggle buttons; force_select
         skips this) — unless every command driver of that option has ``idempotent_recall``: then
         it is sent again (re-apply: start the look, stop every other one)
      4. send to every command/both binding (gather); DeviceUnavailable -> ok=False, state unchanged;
         a recall that started the look but could not stop every other one (``RecallIncomplete``)
         counts as sent, with a warning
      5. state <- value, PENDING if a bound device can confirm (READ|SUBSCRIBE, not OFFLINE, and the
         driver's optional ``can_confirm(address)`` hint does not say no) else ASSUMED
      6. arm the 2 s confirm timer (scene groups: also the ``settle_s`` settle window)
      7. ok, applied=value; audit (coalesced). A warning (a look that could not be stopped, a
         binding that failed while others were delivered) is ``error`` on an ``ok`` result and on the
         state, and is written to the audit row.

Caps: a panel actor (not elevated) may operate its ``main`` placements, capped at
``min(placement.max_level, hard_max)``; elevated, also ``advanced`` placements (the advanced placement
wins); a user with ``controls.operate`` may operate any control, capped at ``hard_max``. Capped actors
use "never raise above the cap": ``applied = min(value, max(cap, current))``
(:func:`automation_server.core.mapping.apply_cap`), where ``current`` is the control's current *known*
value (status CONFIRMED/PENDING/ASSUMED; an unconfirmed ERROR value does not count). Over-cap values are
clamped, not rejected. ``force_select`` and :meth:`ControlService.resend` need the advanced section (an
elevated panel) or a user with ``controls.operate``; ``toggle`` is refused from panels (they always send
absolute values). A placement reaches a control through its ``mute`` pairing only when that control
really is a mute (a mis-typed pairing, reported as ``mute_pairing_kind``, grants nothing and routes
nothing).

**Toggle hazard.** On a path that cannot re-apply (no ``idempotent_recall``), a ``select`` or
``force_select`` of a look the feedback reports running while another one is shown (a mixed stage) is
not sent: a pulse would turn it off. The result is ``ok``, ``noop`` with error "That look is already on".
(Not while a select is PENDING: the server just switched away from that look, which only fades out.)

**Recall timeouts.** A scene recall that outlasts ``send_timeout_s`` (and was the only send) fails the
command ("sent, not acknowledged"), but the state is never left silently unchanged: its error says "Sent,
not acknowledged" (kept while the recall may still land) and the feedback points are read back. When the
recall finishes, :meth:`ControlService._late_recall` applies its outcome under the control's lock like a
deferred event — delivered or started-but-incomplete records the look as if the command had just
succeeded, and writes the audit row the command did not get (same actor and op, warning "Applied after a
timeout"); a failure clears the note — unless another command for the control ran since.

**Look filter.** A scene group placement's ``options`` (its look filter, a
:class:`~automation_server.core.model.LookFilter` built by
:meth:`~automation_server.core.model.Placement.option_filter`) limits which looks a panel actor may
``select``/``force_select`` through it, and which shown look it may re-send; anything else is refused
(``forbidden``, "Not available here"). The placement it applies is the
one the cap comes from (advanced when elevated). The system and users/API callers with
``controls.operate`` reach every look. The control's own ``options`` are never filtered: the exclusivity
group (``_plan``) is still built from every look, so a look selected on the main page stops a hidden one.
A filter none of whose looks exists fails closed: it grants no look (``LookFilter.fails_closed``). **Per
viewer:** a placement's viewer never learns a hidden look's label or key — ack warnings and result
states are worded for the actor's placement (:meth:`ControlService._for_access`), and the hub and the
panel snapshot send each socket :meth:`ControlService.panel_state` (``core.looks``); the audit row and
admin surfaces keep the full text.

**hard_max is absolute.** Every level that reaches a driver is clamped to the control's current
``hard_max`` — commands, re-sends, ``reassert_on`` and remembered ``control_memory`` values (also when
they are shown ASSUMED after a restart), even when ``hard_max`` was lowered after the value was set.

**Serialization.** Commands for one control are serialized by a per-control lock, so a second ``select``
of the same option waits for the first and then sees it PENDING (one pulse, never two). A command waits
at most ``lock_wait_s`` (clock time) for that lock and is then refused (``unavailable``, "busy") instead
of running late. Authorization, cap and target are checked again *after* the lock is taken, so a command
that waited behind another one never runs with a grant a reload removed meanwhile (the actor's
``elevated`` flag is the caller's, checked when the command arrived). Each command runs in a
service-owned task: a caller that goes away (a closed socket) never cuts a send half-way, and state and
audit are always finished. While a control's command is being sent, device reports for it are held back
and applied right after the optimistic state, so a fast device's confirmation can never be overwritten
by the PENDING state it confirms.

**Sending.** Each driver call runs in its own task and is bounded by ``send_timeout_s`` of clock time;
a call that times out is reported as failed but left to finish on its own (never cancelled half-way, so a
QLC+ OSC pulse is never cut between press and release). With several command bindings (fan-out) the
command succeeds when **at least one** binding was delivered: the state then reflects what was delivered
(PENDING/ASSUMED as usual) and each failed binding is logged; a command fails (``unavailable`` when every
failure was ``DeviceUnavailable``, else ``device_error``) with the state unchanged only when no binding
was delivered. This reads §7.3 step 4 per binding: leaving the state unchanged after a partial delivery
would misreport the devices that did change. A partial delivery is not silent: the result is ``ok`` with
``error`` "Not sent to <devices>" (for a binding whose send timed out, "Not acknowledged by <devices>":
it may still have landed), the state carries the same text and the audit row a ``warning``. A
recall that raises :class:`~automation_server.drivers.base.RecallIncomplete` with ``started`` counts as
delivered ("sent but incomplete"): the state moves to the new look and the warning reads "Look applied,
but these could not be stopped: <labels>"; those looks stay *suspects* of the scene group
(``core.reconcile``), so it is not shown CONFIRMED until they report inactive or a later recall stops
them.

**Scene-group state.** Confirmation follows ``core.reconcile``: a select is CONFIRMED only when its look
reports active and no other look does. While other looks still report running the select stays PENDING;
at the end of the confirm window (:meth:`ControlService._expire`) it becomes CONFIRMED when the tracker
already knows the look runs alone (a re-apply that changed nothing pushes nothing), ERROR "Not confirmed
by <device>" when the look never reported active, and — once the group's **settle window**
(``settle_s``, about the longest fade-out; opened by the select) has passed too — ERROR "Previous look
still running: <labels>" (healing to CONFIRMED when they stop). Before that it stays PENDING and the
end of the settle window (:meth:`ControlService._settle_window_ended`) decides. A mix that feedback alone
produces (a desk crossfade, a restart that finds two looks running) opens the same window
(:meth:`~automation_server.core.reconcile.SettleWindows.hold`): the newest look is shown ASSUMED without
an error until it passes. Both are service timers, never a wait in a driver call.
**Re-apply.** When every command driver of the selected option sets ``idempotent_recall`` (``qlcplus.ws``,
``sim``), a ``select`` of the look already shown is sent again instead of being a no-op, and
``force_select``/Re-send are not refused while it is confirmed: starting a running look is harmless and
the stops clear a drifted or mixed stage. :meth:`ControlService.reapply_controls` lists the scene groups
where that holds for every option (panels let a repeat tap send then). Other drivers keep every guard.

**Configuration changes** (:meth:`ControlService.apply_site`, :meth:`~ControlService.reload`,
:meth:`~ControlService.restart_device`, :meth:`~ControlService.set_panel_theme`) are serialized by one
lock. Both apply and restart re-validate against the drivers that are actually built (so a device
switched to another driver kind or re-enabled through "Apply" never receives an address its driver did
not accept) and rebuild the reverse index. A control whose kind, bindings or options changed loses its
runtime state (UNKNOWN, timer, scene activity, a last commanded value that no longer fits) and its new
feedback points are read at once. A PENDING control that becomes broken is settled to ERROR right away
(no confirmation can arrive); when the problem clears, its feedback points are read again.

**Event pump.** Driver events arrive through :meth:`ControlService.on_driver_event` (the sink: O(1),
non-blocking, ``put_nowait`` on an unbounded queue) and are consumed by the single :meth:`run` task, which
also expires confirm timers, sends throttled state publishes (≤ ``publish_hz`` per control, always
including the final state) and writes ``control_memory``. Everything runs on the event loop, so state
changes made by commands and by the pump never interleave mid-update.

- ``PointEvent``: reconcile through the reverse index (``core.reconcile``); a confirmed report sets
  CONFIRMED and cancels the control's timer (last writer wins). Answers to the service's own
  ``read()`` calls (after ONLINE, after a timeout, on a manual :meth:`ControlService.resync_devices`)
  go through the same queue but never override a PENDING control: they may describe the device from
  before that command was sent.
- ``HealthEvent``: recompute ``available`` for every control bound to the device, publish ``health``,
  show a CONFIRMED value ASSUMED while the feedback device that confirmed it is down, and on a
  transition to ONLINE re-send the last commanded value of its ``reassert_on`` controls (levels and
  mutes; scene groups are never re-pulsed) and ``read()`` its other watched feedback points.
- Events are tagged with the driver instance that was current when they arrived; events from an
  instance that has since been replaced (a reload or "Apply" restarted the driver) are ignored, so a
  late ONLINE from the old driver can never stand in for the new driver's own came-online re-assert.
- ``BindingErrorEvent``: runtime binding errors mark every control bound to that point broken with the
  driver's reason: :meth:`ControlService.broken` and :attr:`ControlService.report` include them
  (``Issue`` code ``"binding_error"``) and the control's state is published with ``available=False``
  and that error until the driver clears it (``error=None``).

**Control memory.** The last commanded value of a ``reassert_on`` level or mute is written to
``control_memory`` at most every ``memory_interval_s`` per control (and on shutdown). After a restart it
is shown with status ASSUMED until a device confirms it, and the first ONLINE of a ``reassert_on``
device re-sends it (clamped to the current ``hard_max``).

**Threading.** Everything here runs on the event loop. The only blocking work — the DB — goes through
``anyio.to_thread`` *inside* the async methods (:meth:`load` reads the site in a worker thread, then
applies it on the loop), so callers never run ``ControlService`` methods in a thread themselves.
Configuration changes (admin save, Apply, theme) always go through this service, never straight to the
``DeviceManager`` or ``Repo``, so watches, availability, ``reassert_on`` and the in-memory site stay in
step with the DB.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Callable, Collection, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Protocol

import anyio

from automation_server.auth.permissions import Permission
from automation_server.clock import Clock
from automation_server.core.issues import Issue, Severity
from automation_server.core.looks import note_text, panel_view
from automation_server.core.mapping import apply_cap, clamp01, to_device
from automation_server.core.model import (
    EVERY_LOOK,
    NO_LOOK,
    ActorType,
    CommandCode,
    CommandOp,
    Control,
    ControlKind,
    LookFilter,
    Panel,
    Placement,
    Section,
    SiteConfig,
    Theme,
)
from automation_server.core.reconcile import (
    DUE_TOLERANCE_S,
    ConfirmTimers,
    ReverseIndex,
    SceneTracker,
    SettleWindows,
    apply_point_event,
    finite_float,
    scene_status,
    side_by_side,
)
from automation_server.core.state import (
    MAX_ERROR_LEN,
    ControlState,
    LookIssue,
    LookNote,
    StateStore,
    StateValue,
    Status,
)
from automation_server.core.validate import ValidationReport, validate_site
from automation_server.drivers.base import (
    BindingErrorEvent,
    Capability,
    DeviceHealth,
    DeviceUnavailable,
    Driver,
    DriverEvent,
    Health,
    HealthEvent,
    PointEvent,
    RecallIncomplete,
)

if TYPE_CHECKING:
    from automation_server.audit import AuditLog
    from automation_server.core.simulate import SimulateResult
    from automation_server.db.repo import Repo
    from automation_server.drivers.manager import DeviceManager

__all__ = [
    "ALREADY_CONFIRMED",
    "ALREADY_ON",
    "APPLIED_LATE",
    "HIDDEN_OPTION",
    "NOT_ACKNOWLEDGED",
    "RESYNC_COOLDOWN_S",
    "Actor",
    "ActorKind",
    "CommandResult",
    "ControlService",
    "Publisher",
    "ResyncResult",
]

log = logging.getLogger(__name__)

SYSTEM_ORIGIN: Final = "system"
DOWN: Final = frozenset({Health.OFFLINE, Health.ERROR, Health.DISABLED})
_BAD_HEALTH: Final = frozenset({Health.OFFLINE, Health.ERROR, Health.DEGRADED})
"""Statuses whose arrival is logged as a WARNING (recovery and the rest at INFO)."""
"""Device health that disables a control (when every command device is down) and prevents confirmation."""
NOOP_SELECT: Final = frozenset({Status.PENDING, Status.CONFIRMED, Status.ASSUMED})
KNOWN: Final = frozenset({Status.PENDING, Status.CONFIRMED, Status.ASSUMED})
"""Statuses whose value counts as the control's current known value for "never raise above the cap"."""
_CAN_CONFIRM: Final = Capability.READ | Capability.SUBSCRIBE
RESYNC_COOLDOWN_S: Final = 10.0
"""A device is re-read on request (:meth:`ControlService.resync_devices`) at most this often."""


class ActorKind(enum.StrEnum):
    PANEL = "panel"
    USER = "user"
    API = "api"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class Actor:
    """Who is issuing a command. Built **per command** by the caller (elevation is never cached)."""

    kind: ActorKind
    conn_id: str | None = None
    """Live connection id; becomes ``ControlState.origin``."""
    panel_id: int | None = None
    panel_slug: str | None = None
    elevated: bool = False
    """Panel actors only: this browser holds a live elevation for this panel (checked just now)."""
    holder: str | None = None
    user_id: int | None = None
    username: str | None = None
    permissions: frozenset[str] = field(default_factory=frozenset)
    ip: str | None = None
    label: str | None = None
    """System actors only: what acted (``schedule:<id>``); the audit ``actor_id``."""

    @property
    def origin(self) -> str:
        return self.conn_id or self.kind.value

    @property
    def audit_type(self) -> ActorType:
        return {
            ActorKind.PANEL: ActorType.PANEL,
            ActorKind.USER: ActorType.USER,
            ActorKind.API: ActorType.API,
            ActorKind.SYSTEM: ActorType.SYSTEM,
        }[self.kind]

    @property
    def audit_id(self) -> str | None:
        if self.kind is ActorKind.PANEL:
            return self.panel_slug
        if self.kind in (ActorKind.USER, ActorKind.API):
            return self.username or (str(self.user_id) if self.user_id is not None else None)
        return self.label

    @classmethod
    def system(cls) -> Actor:
        return cls(ActorKind.SYSTEM)


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Outcome of :meth:`ControlService.command`; maps 1:1 onto the live ``ack`` message."""

    ok: bool
    applied: StateValue = None
    noop: bool = False
    error: str | None = None
    """Human-readable, safe to show on a panel (e.g. "Lights offline"). On an ``ok`` result that is
    not a ``noop`` it is a warning: the command was sent, but not completely (a look that could not
    be stopped, a binding that failed while another was delivered)."""
    code: CommandCode | None = None
    """Machine-readable failure (:data:`~automation_server.core.model.CommandCode`; ``rate`` is only
    produced by the socket layer)."""
    state: ControlState | None = None
    note: LookNote | None = None
    """The structured form of a look warning in ``error``: :meth:`ControlService.command` words
    ``error`` (and ``state``) for an actor whose placement hides looks (``core.looks``)."""


@dataclass(frozen=True, slots=True)
class ResyncResult:
    """What :meth:`ControlService.resync_devices` started."""

    devices: tuple[str, ...] = ()
    """Devices whose watched feedback points are being read now (in the order asked)."""
    points: int = 0
    retry_after: float = 0.0
    """> 0 when nothing was read because every readable device was re-read moments ago (seconds)."""


PanelView = Callable[[str, bool], ControlState]
"""``(panel slug, elevated advanced page) -> state`` of one control as that viewer may see it."""


class Publisher(Protocol):
    """Where state changes go (implemented by ``live.hub.Hub``; core never imports ``live``)."""

    def publish_state(
        self, control_id: str, state: ControlState, *, broken: bool = False, view: PanelView | None = None
    ) -> None:
        """``broken``: the control needs setup; its ``error`` is not for panels. ``view(slug, advanced)``
        is the state as one panel viewer may see it (:meth:`ControlService.panel_state`): panel sockets
        get that (an advanced-page socket that is elevated now passes ``advanced=True``)."""
        ...

    def publish_health(self, device_id: str, health: DeviceHealth) -> None: ...

    def publish_reload(self, panel_slug: str | None = None) -> None: ...

    def publish_theme(self, panel_slug: str, mode: Theme) -> None: ...

    def set_panel_controls(
        self,
        routes: Mapping[str, frozenset[str]],
        *,
        advanced_only: Mapping[str, frozenset[str]] | None = None,
        devices: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        """Panel slug → control ids whose state that panel's sockets receive; of those, the ones only
        an elevated advanced-page socket receives; and the device ids whose health they receive."""
        ...


@dataclass(frozen=True, slots=True)
class _Access:
    """What an actor may do with one control."""

    cap: float
    """Level ceiling (before "never raise above the cap")."""
    capped: bool
    """Panel actors: apply :func:`~automation_server.core.mapping.apply_cap`."""
    advanced: bool
    """May ``force_select`` / re-send (advanced section, or a user with ``controls.operate``)."""
    looks: LookFilter = EVERY_LOOK
    """Scene groups: the looks this actor may select (the look filter of the placement it operates,
    :meth:`~automation_server.core.model.Placement.option_filter`)."""

    def allows(self, value: object) -> bool:
        """False for a scene option key outside :attr:`looks` (anything else is for ``_parse``)."""
        return not isinstance(value, str) or self.looks.allows(value)


class _SendTimeout(TimeoutError):
    """A driver call that did not finish within ``send_timeout_s``; ``task`` still runs."""

    def __init__(self, message: str, task: asyncio.Task[BaseException | None]) -> None:
        super().__init__(message)
        self.task = task


class _Toggle(enum.Enum):
    TOGGLE = enum.auto()


@dataclass(frozen=True, slots=True)
class _ReadAnswer:
    """A ``read()`` answer queued for the pump (as opposed to a device push)."""

    event: PointEvent


@dataclass(frozen=True, slots=True)
class _Queued:
    """A driver event plus the driver instance that was the device's driver when it arrived."""

    event: DriverEvent
    driver: Driver | None


@dataclass(frozen=True, slots=True)
class _Checked:
    """A command that passed steps 1 (authorize + parse) for the current configuration."""

    control: Control
    access: _Access
    op: CommandOp
    target: StateValue | _Toggle


@dataclass(frozen=True, slots=True)
class _Sender:
    """Who sent a command, as its audit row names it (kept for an outcome that arrives late)."""

    actor: Actor
    op: str
    previous: StateValue
    """The control's value when the command was executed."""


_TOGGLE: Final = _Toggle.TOGGLE

SendPlan = list[tuple[str, Callable[[], Coroutine[Any, Any, None]]]]
"""``(device_id, start-the-send)`` for every command binding a command goes to."""


def _fail(code: CommandCode, error: str, state: ControlState | None = None) -> CommandResult:
    return CommandResult(ok=False, error=error, code=code, state=state)


HIDDEN_OPTION: Final = "Not available here"
"""The ``error`` of a refused select (or re-send) of a look the actor's placement does not show."""
_SELECTS: Final = frozenset({CommandOp.SELECT, CommandOp.FORCE_SELECT})

ALREADY_CONFIRMED: Final = "Already active (confirmed by the device)"
"""The ``error`` text of a refused scene re-send (``ok`` and ``noop`` are True; nothing was sent)."""
ALREADY_ON: Final = "That look is already on"
"""The ``error`` of a select of a look the device reports running although another one is shown (a
mixed stage) on a toggle path: a pulse would turn it off, so nothing is sent (``ok``, ``noop``)."""
NOT_ACKNOWLEDGED: Final = "Sent, not acknowledged"
"""The state's ``error`` while a recall that timed out may still finish (its feedback is read back)."""
APPLIED_LATE: Final = "Applied after a timeout"
"""The audit ``warning`` of a recall that timed out and landed later (:meth:`ControlService._late_recall`)."""


def _already_confirmed(value: StateValue, state: ControlState) -> CommandResult:
    return CommandResult(ok=True, applied=value, noop=True, error=ALREADY_CONFIRMED, state=state)


def _placement_for(panel: Panel, control: Control, section: Section) -> Placement | None:
    """The placement that puts ``control`` on ``section``: directly, or — for a mute control only — as
    the ``mute`` paired under a fader."""
    placements = panel.section(section)
    direct = next((p for p in placements if p.control == control.id), None)
    if direct is not None or control.kind is not ControlKind.MUTE:
        return direct
    return next((p for p in placements if p.mute == control.id), None)


def _placed_ids(panel: Panel, controls: Mapping[str, Control], section: Section | None = None) -> set[str]:
    """Controls a panel places (optionally on one section), counting a ``mute`` pairing only when the
    paired control is a mute (like :meth:`Panel.control_ids`, minus mis-typed pairings)."""
    ids: set[str] = set()
    for p in panel.placements:
        if section is not None and p.section != section:
            continue
        ids.add(p.control)
        paired = controls.get(p.mute) if p.mute is not None else None
        if paired is not None and paired.kind is ControlKind.MUTE:
            ids.add(paired.id)
    return ids


def _memory_value(control: Control, value: Any) -> StateValue:
    """A remembered value if it fits the control's kind (levels clamped to ``hard_max``), else None."""
    match control.kind:
        case ControlKind.LEVEL:
            level = finite_float(value)
            if level is not None:
                return min(clamp01(level), control.params.hard_max)
        case ControlKind.MUTE:
            if isinstance(value, bool):
                return value
        case ControlKind.SCENE_GROUP:
            if isinstance(value, str) and control.option(value) is not None:
                return value
    return None


def _reasserts(control: Control) -> bool:
    """True for controls whose last commanded value is remembered and re-sent (levels and mutes with
    ``reassert_on``; a scene group is never re-pulsed, see ``core.validate``)."""
    return bool(control.params.reassert_on) and control.kind is not ControlKind.SCENE_GROUP


def _shape(control: Control) -> tuple[object, ...]:
    """What the runtime state of a control depends on (labels and params do not reset it)."""
    return control.kind, control.bindings, tuple((o.key, o.bindings) for o in control.options)


class ControlService:
    """The single owner of control state (see module docstring)."""

    def __init__(
        self,
        repo: Repo,
        devices: DeviceManager,
        store: StateStore,
        publisher: Publisher,
        audit: AuditLog,
        clock: Clock,
        *,
        confirm_timeout_s: float = 2.0,
        publish_hz: float = 20.0,
        memory_interval_s: float = 2.0,
        send_timeout_s: float = 5.0,
        lock_wait_s: float = 1.0,
    ) -> None:
        self.repo = repo
        self.devices = devices
        self.store = store
        self.publisher = publisher
        self.audit = audit
        self.clock = clock
        self.confirm_timeout_s = confirm_timeout_s
        self.publish_hz = publish_hz
        self.memory_interval_s = memory_interval_s
        self.send_timeout_s = send_timeout_s
        self.lock_wait_s = lock_wait_s
        self._site = SiteConfig()
        self._controls: dict[str, Control] = {}
        self._report = ValidationReport()
        self._extra_issues: list[Issue] = []
        self._loaded = False
        self._config_lock = asyncio.Lock()
        self._queue: asyncio.Queue[_Queued | _ReadAnswer] = asyncio.Queue()
        self._wake = asyncio.Event()
        self._index = ReverseIndex()
        self._timers = ConfirmTimers(clock, timeout_s=confirm_timeout_s)
        self._settling = SettleWindows(clock, on_open=self._wake.set)
        """Scene groups' settle windows (``params.settle_s``)."""
        self._unacked: set[str] = set()
        """Scene groups with a timed-out recall still running: their state says "Sent, not
        acknowledged" (feedback that leaves no other message keeps it) until its outcome arrives."""
        self._command_serial: dict[str, int] = {}
        """Control → serial number of the last command executed for it (a late recall outcome applies
        only if no command followed it)."""
        self._late_audited: dict[str, int] = {}
        """Control → command serial whose late recall outcome was already audited (a command fanned
        out to several devices gets one audit row, however many of its late sends land)."""
        self._scenes = SceneTracker()
        self._binding_errors: dict[tuple[str, str], str] = {}
        self._broken_shown: dict[str, str] = {}
        self._health_shown: dict[str, DeviceHealth] = {}
        self._online: dict[str, bool] = {}
        self._driver_seen: dict[str, Driver | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._inflight: set[str] = set()
        self._deferred: list[tuple[PointEvent, bool]] = []
        self._last_commanded: dict[str, StateValue] = {}
        self._memory: dict[str, Any] = {}
        self._memory_dirty: dict[str, StateValue] = {}
        self._memory_due: dict[str, float] = {}
        self._publish_next: dict[str, float] = {}
        self._publish_due: dict[str, float] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._writes: set[asyncio.Task[Any]] = set()
        self._resynced: dict[str, float] = {}

    # ------------------------------------------------------------------ configuration
    @property
    def site(self) -> SiteConfig:
        return self._site

    @property
    def report(self) -> ValidationReport:
        """The validation report of the live site plus current runtime binding errors."""
        if not self._binding_errors:
            return self._report
        report = ValidationReport(list(self._report.issues))
        report.extend(self._binding_issues())
        return report

    async def load(self) -> ValidationReport:
        """(Re)build everything from the DB: read the site in a worker thread, then
        :meth:`apply_site` on the loop. Never raises for bad data: a site that cannot be loaded at all
        (a hand-edited DB) degrades to an empty site plus a ``load_failed`` error in the report."""
        site, memory, problems = await anyio.to_thread.run_sync(self._read_site)
        self._memory = memory
        return await self.apply_site(site, extra_issues=problems)

    def _read_site(self) -> tuple[SiteConfig, dict[str, Any], list[Issue]]:
        """Worker thread: the DB reads (site and control memory). Never raises."""
        try:
            site, problems = self.repo.load_site(), []
        except Exception as exc:
            log.exception("the site configuration could not be loaded; starting with an empty site")
            message = f"the site configuration could not be loaded: {exc}"
            site, problems = SiteConfig(), [Issue(Severity.ERROR, "load_failed", message)]
        try:
            memory = self.repo.load_control_memory()
        except Exception:
            log.exception("control memory could not be loaded; nothing will be re-asserted")
            memory = {}
        return site, memory, problems

    async def apply_site(self, site: SiteConfig, *, extra_issues: Sequence[Issue] = ()) -> ValidationReport:
        """Make ``site`` live, on the event loop.

        Diffs devices through :meth:`DeviceManager.apply` (stops removed/changed drivers, builds and
        starts new ones), validates against the built drivers, rebuilds the reverse index, sends each
        driver its ``watch()`` set, creates/retains states and routes, resets the runtime state of
        controls whose bindings changed (and reads their new feedback points), recomputes availability
        and broken flags, restores remembered ``reassert_on`` values, swaps the in-memory site and
        publishes ``reload`` to panels whose layout (or placed controls) changed. Serialized with the
        other configuration changes.
        """
        async with self._config_lock:
            return await self._apply_site(site, extra_issues)

    async def _apply_site(self, site: SiteConfig, extra_issues: Sequence[Issue]) -> ValidationReport:
        old_site, old_controls = self._site, self._controls
        old_broken, was_loaded = self.broken(), self._loaded
        await self.devices.apply(site.devices)
        self._site = site
        self._controls = site.controls_by_id()
        self._extra_issues = list(extra_issues)
        self._loaded = True
        self._revalidate()
        self._send_watch_sets()

        ids = list(self._controls)
        for control_id in ids:
            self.store.ensure(control_id)
        self._forget(self.store.retain(ids))
        rebound = [
            control
            for control in site.controls
            if (old := old_controls.get(control.id)) is not None and _shape(old) != _shape(control)
        ]
        for control in rebound:
            self._reset_runtime(control)
        self._retain_runtime()
        main = {p.slug: _placed_ids(p, self._controls, Section.MAIN) for p in site.panels}
        everything = {p.slug: _placed_ids(p, self._controls) for p in site.panels}
        self.publisher.set_panel_controls(
            {slug: frozenset(ids) for slug, ids in everything.items()},
            advanced_only={slug: frozenset(ids - main[slug]) for slug, ids in everything.items()},
            devices={
                slug: frozenset(
                    d for cid in ids if (c := self._controls.get(cid)) is not None for d in c.device_ids()
                )
                for slug, ids in everything.items()
            },
        )
        self._restore_memory()
        for device in site.devices:
            self._refresh_health(device.id)
        for device_id in [d for d in self._health_shown if site.device(d) is None]:
            del self._health_shown[device_id]
        self._refresh_controls(ids)
        points = sorted({point for control in rebound for point in self._index.feedback_points(control)})
        if points:
            self._spawn(self._read_points(points), name="read:rebound")
        if was_loaded:
            self._publish_layout_changes(old_site, old_broken, site, self.broken())
        return self._report

    def _revalidate(self) -> dict[str, dict[str, Any]]:
        """Validate the live site against the drivers that are built now, rebuild the reverse index and
        drop runtime binding errors for points nothing binds any more. Returns the old watch sets."""
        report = validate_site(self._site, built=self.devices.drivers())
        report.extend(self._extra_issues)
        report.extend(
            Issue(Severity.ERROR, "device_error", f"device {device_id!r}: {message}", device_id=device_id)
            for device_id, message in self.devices.errors().items()
        )
        old_watch: dict[str, dict[str, Any]] = dict(self._index.watch_sets())
        self._report = report
        self._index = ReverseIndex.build(self._site, broken=frozenset(report.broken_controls()))
        self._binding_errors = {k: v for k, v in self._binding_errors.items() if self._index.bound(*k)}
        return old_watch

    def _reset_runtime(self, control: Control) -> None:
        """A control's kind, bindings or options changed: what we knew about it no longer holds."""
        self._timers.cancel(control.id)
        self._settling.close(control.id)
        self._unacked.discard(control.id)
        self._scenes.forget(control.id)
        self._broken_shown.pop(control.id, None)
        last = self._last_commanded.pop(control.id, None)
        if last is not None and (value := _memory_value(control, last)) is not None:
            self._last_commanded[control.id] = value
        if self.store.apply(control.id, value=None, status=Status.UNKNOWN, origin=None, error=None):
            self._publish(control.id)

    def _retain_runtime(self) -> None:
        """After a config change: re-fit remembered values (``hard_max`` may have been lowered, an option
        removed) and forget scene activity of options that no longer exist."""
        for control_id, value in list(self._last_commanded.items()):
            control = self._controls.get(control_id)
            fitted = _memory_value(control, value) if control is not None else None
            if fitted is None:
                del self._last_commanded[control_id]
            else:
                self._last_commanded[control_id] = fitted
        self._scenes.retain(self._controls)
        for control in self._controls.values():
            if control.kind is ControlKind.SCENE_GROUP:
                self._scenes.keep_options(control.id, {o.key for o in control.options})

    async def reload(self) -> ValidationReport:
        """After an admin edit: :meth:`load` again; ``reload`` goes to the panels whose layout or placed
        controls changed (theme-only changes are pushed as ``theme``)."""
        return await self.load()

    async def restart_device(self, device_id: str) -> DeviceHealth:
        """Admin/API "Apply" after a device edit: re-read the device, restart its driver through the
        manager, re-validate every binding against the new driver (capabilities, ``check_address``,
        enabled), rebuild the reverse index, re-send the watch sets that changed, recompute availability
        and broken flags (panels that place a control whose broken state changed reload) and run
        ``reassert_on``. Returns the device's health right after the restart. Raises ``KeyError`` for an
        unknown device."""
        async with self._config_lock:
            device = await anyio.to_thread.run_sync(self.repo.get_device, device_id)
            if device is None:
                raise KeyError(device_id)
            old_broken = self.broken()
            devices = [device if d.id == device_id else d for d in self._site.devices]
            if self._site.device(device_id) is None:
                devices.append(device)
            self._site = self._site.model_copy(update={"devices": tuple(devices)})
            await self.devices.restart(device)
            self._binding_errors = {k: v for k, v in self._binding_errors.items() if k[0] != device_id}
            old_watch = self._revalidate()
            new_watch = self._index.watch_sets()
            changed = {d for d in old_watch.keys() | new_watch.keys() if old_watch.get(d) != new_watch.get(d)}
            self._send_watch_sets(only={device_id} | changed)
            self._refresh_health(device_id)
            new_broken = self.broken()
            flipped = {
                c for c in old_broken.keys() | new_broken.keys() if old_broken.get(c) != new_broken.get(c)
            }
            self._refresh_controls(self._index.device_controls(device_id) | flipped)
            self._publish_layout_changes(self._site, old_broken, self._site, new_broken)
            return self.devices.health(device_id)

    async def set_panel_theme(self, slug: str, mode: Theme) -> bool:
        """The one way to change a panel's stored theme (advanced page and Admin → Panels).

        Writes ``panels.theme`` (worker thread), swaps the in-memory site so new page loads render it
        (``web.beforeware`` reads ``controls.site``), and pushes ``theme`` to the panel's sockets.
        Returns False for an unknown panel. The caller audits.
        """
        mode = Theme(mode)
        async with self._config_lock:
            if not await anyio.to_thread.run_sync(self.repo.set_panel_theme, slug, mode):
                return False
            panels = tuple(
                p.model_copy(update={"theme": mode}) if p.slug == slug else p for p in self._site.panels
            )
            self._site = self._site.model_copy(update={"panels": panels})
        self.publisher.publish_theme(slug, mode)
        return True

    def broken(self) -> dict[str, str]:
        """Control id → reason, for controls rendered disabled ("Needs setup"): validation errors plus
        runtime binding errors reported by drivers."""
        broken = self._report.broken_controls()
        for issue in self._binding_issues():
            if issue.control_id is not None:
                broken.setdefault(issue.control_id, issue.message)
        return broken

    def _binding_issues(self) -> list[Issue]:
        issues: list[Issue] = []
        for (device_id, address), error in self._binding_errors.items():
            for control_id in sorted(self._index.bound(device_id, address)):
                issues.append(
                    Issue(
                        Severity.ERROR,
                        "binding_error",
                        f"{control_id}: {error}",
                        control_id=control_id,
                        device_id=device_id,
                        address=address,
                    )
                )
        return issues

    # ------------------------------------------------------------------ runtime
    async def run(self) -> None:
        """Event pump + confirm timers + throttled publishes + control-memory writes. Runs until
        cancelled; on the way out it cancels its helper tasks and writes pending control memory."""
        getter: asyncio.Task[_Queued | _ReadAnswer] | None = None
        try:
            while True:
                try:
                    self._service_due()
                except Exception:  # the pump must survive its own clock work too
                    log.exception("timer/publish/memory work failed")
                if getter is None:
                    getter = asyncio.ensure_future(self._queue.get())
                waker = asyncio.ensure_future(self._wake.wait())
                waiters: list[asyncio.Future[Any]] = [getter, waker]
                deadline = self._next_deadline()
                sleeper = asyncio.ensure_future(self._sleep_until(deadline)) if deadline is not None else None
                if sleeper is not None:
                    waiters.append(sleeper)
                try:
                    await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for helper in (waker, sleeper):
                        if helper is not None and not helper.done():
                            helper.cancel()
                self._wake.clear()
                if getter.done():
                    event = getter.result()
                    getter = None
                    self._dispatch(event)
                    while not self._queue.empty():
                        self._dispatch(self._queue.get_nowait())
        finally:
            if getter is not None:
                getter.cancel()
            await self._cancel_tasks()
            self._write_memory_now()

    def on_driver_event(self, event: DriverEvent) -> None:
        """Driver sink: O(1), non-blocking. The event is tagged with the device's current driver (the
        manager only forwards events of current instances, so this is the instance that sent it)."""
        self._queue.put_nowait(_Queued(event, self.devices.get(event.device_id)))

    async def command(self, actor: Actor, control_id: str, op: CommandOp, value: Any = None) -> CommandResult:
        """Execute one command (see module docstring). Never raises for device problems."""
        checked = self._check(actor, control_id, op, value)
        if isinstance(checked, CommandResult):
            return checked
        return await self._run_shielded(self._locked_command(actor, control_id, op, value), control_id)

    async def resend(self, actor: Actor, control_id: str) -> CommandResult:
        """Re-send through the command bindings (admin "Re-send"): a scene group's shown option, a
        level's or mute's last commanded value (see :meth:`_resend_value`).

        Needs the same access as ``force_select``; a level is re-capped for the actor."""
        checked = self._check_resend(actor, control_id)
        if isinstance(checked, CommandResult):
            return checked
        return await self._run_shielded(self._locked_resend(actor, control_id), control_id)

    async def _run_shielded(self, coro: Coroutine[Any, Any, CommandResult], control_id: str) -> CommandResult:
        """Run a command in a service-owned task: a cancelled caller never cuts it half-way."""
        return await asyncio.shield(self._spawn(coro, name=f"command:{control_id}"))

    def _check(
        self, actor: Actor, control_id: str, op: CommandOp | str, value: Any
    ) -> _Checked | CommandResult:
        """Step 1 against the current configuration: op, control, access, target."""
        try:
            op = CommandOp(op)
        except ValueError:
            return _fail("invalid", "Unknown operation")
        control = self._controls.get(control_id)
        if control is None:
            return _fail("unknown_control", "Unknown control")
        access = self._access(actor, control)
        if access is None:
            return _fail("forbidden", "Not allowed here")
        if op is CommandOp.FORCE_SELECT and not access.advanced:
            return _fail("forbidden", "Re-send needs the advanced page")
        if op is CommandOp.TOGGLE and actor.kind is ActorKind.PANEL:
            return _fail("invalid", "Panels send absolute values")
        if op in _SELECTS and not access.allows(value):  # a look hidden from this placement
            return _fail("forbidden", HIDDEN_OPTION)
        target = self._parse(control, op, value)
        if target is None:
            return _fail("invalid", f"Invalid {op.value} for {control.label}")
        return _Checked(control, access, op, target)

    def _check_resend(self, actor: Actor, control_id: str) -> tuple[Control, _Access] | CommandResult:
        control = self._controls.get(control_id)
        if control is None:
            return _fail("unknown_control", "Unknown control")
        access = self._access(actor, control)
        if access is None or not access.advanced:
            return _fail("forbidden", "Re-send needs the advanced page")
        shown = self.store.get(control_id)
        if control.kind is ControlKind.SCENE_GROUP and (
            access.looks.fails_closed  # a fail-closed placement grants nothing at all
            or (shown is not None and not access.allows(shown.value))
        ):
            return _fail("forbidden", HIDDEN_OPTION, shown)
        return control, access

    async def _locked_command(
        self, actor: Actor, control_id: str, op: CommandOp, value: Any
    ) -> CommandResult:
        lock = self._lock(control_id)
        if not await self._acquire(lock):
            return _fail("unavailable", "Busy, try again", self.store.get(control_id))
        try:
            checked = self._check(actor, control_id, op, value)  # again: a reload may have run meanwhile
            if isinstance(checked, CommandResult):
                return checked
            control, access, target = checked.control, checked.access, checked.target
            state = self.store.ensure(control.id)
            refused = self._refusal(control, state)
            if refused is not None:
                return refused
            applied: StateValue
            if target is _TOGGLE:
                applied = state.value is not True
            elif isinstance(target, float):  # levels (mute values are bools, scene values strings)
                applied = self._cap_level(access, control, target, state)
            else:
                applied = target
            if checked.op is CommandOp.SELECT and self._repeat_select(control, state, applied):
                return self._for_access(
                    CommandResult(ok=True, applied=applied, noop=True, state=state), control, access
                )
            if checked.op is CommandOp.FORCE_SELECT and self._refuse_resend(control, state, applied):
                return self._for_access(_already_confirmed(applied, state), control, access)
            if checked.op in _SELECTS and self._running_unshown(control, state, applied):
                # a mixed stage on a toggle path: this look runs, another is shown; a pulse turns it off
                result = CommandResult(ok=True, applied=applied, noop=True, error=ALREADY_ON, state=state)
                return self._for_access(result, control, access)
            sender = _Sender(actor, checked.op.value, state.value)
            result = await self._execute(control, applied, origin=actor.origin, sender=sender)
            if result.ok:
                self._audit(sender, control, result.applied, warning=result.error)  # the full text
            return self._for_access(result, control, access)
        finally:
            self._release(control_id, lock)

    async def _locked_resend(self, actor: Actor, control_id: str) -> CommandResult:
        lock = self._lock(control_id)
        if not await self._acquire(lock):
            return _fail("unavailable", "Busy, try again", self.store.get(control_id))
        try:
            checked = self._check_resend(actor, control_id)
            if isinstance(checked, CommandResult):
                return checked
            control, access = checked
            state = self.store.ensure(control.id)
            refused = self._refusal(control, state)
            if refused is not None:
                return refused
            value = self._resend_value(control, state)
            if value is None:
                return _fail("invalid", "Nothing to re-send", state)
            if self._refuse_resend(control, state, value):
                return _already_confirmed(value, state)
            if isinstance(value, float):
                value = self._cap_level(access, control, value, state)
            sender = _Sender(actor, "resend", state.value)
            result = await self._execute(control, value, origin=actor.origin, sender=sender)
            if result.ok:
                self._audit(sender, control, result.applied, warning=result.error)
            return self._for_access(result, control, access)
        finally:
            self._release(control_id, lock)

    @staticmethod
    def _for_access(result: CommandResult, control: Control, access: _Access) -> CommandResult:
        """``result`` as the actor may see it: for a placement that hides looks, the warning is worded
        for the looks it shows and the state is that viewer's view (``core.looks``). The audit row and
        every other surface keep the full text."""
        if access.looks.shows_all or control.kind is not ControlKind.SCENE_GROUP:
            return result
        error = note_text(control, result.note, access.looks) if result.note is not None else result.error
        state = panel_view(control, result.state, access.looks) if result.state is not None else None
        return replace(result, error=error, state=state)

    def _confirmed_scene(self, control: Control, state: ControlState, value: StateValue) -> bool:
        """True when ``value`` is the shown option of a scene group and its feedback (which can still
        report) says it runs: CONFIRMED, or reported active by its feedback while shown otherwise (ERROR
        because another look runs next to it, ASSUMED while a crossfade settles). Scene options are
        often pulses to toggle buttons (QLC+ Solo Frames), so a second pulse turns the look **off**;
        Re-send exists to recover a wrong *assumed* state (architecture §7.3), never one the device
        reports."""
        if control.scene_key(value) is None or state.value != value:
            return False
        running = state.status is Status.CONFIRMED or (
            state.status is not Status.PENDING and self._scenes.is_active(control.id, value)
        )
        return running and self._feedback_up(control, value)

    def _running_unshown(self, control: Control, state: ControlState, value: StateValue) -> bool:
        """A select (or ``force_select``) of a look the feedback reports running that is not the shown
        one (several looks run: "Several looks running: B, A", then A is tapped), on a path that cannot
        re-apply it: a second pulse to its toggle button would turn it **off**, so it is not sent. Not
        while a select is PENDING: the server just switched away from that look (its button is off; it
        only fades out), so selecting it again is a real change."""
        key = control.scene_key(value)
        if key is None or state.value == key:
            return False
        if state.status is Status.PENDING:
            return False
        if not self._scenes.is_active(control.id, key) or not self._feedback_up(control, key):
            return False
        return not self.reapplies(control, key)

    def _repeat_select(self, control: Control, state: ControlState, value: StateValue) -> bool:
        """A ``select`` that would only repeat the shown option (a no-op), unless it can re-apply."""
        if state.value != value:
            return False
        if state.status not in NOOP_SELECT and not self._confirmed_scene(control, state, value):
            return False
        return not self.reapplies(control, value)

    def _refuse_resend(self, control: Control, state: ControlState, value: StateValue) -> bool:
        """A ``force_select``/Re-send of a look the device reports running is refused, unless every
        command driver of that look can re-apply it harmlessly."""
        return self._confirmed_scene(control, state, value) and not self.reapplies(control, value)

    def reapplies(self, control: Control, value: StateValue) -> bool:
        """True when sending scene option ``value`` again is harmless: every command binding of it that
        has a driver uses one with ``idempotent_recall`` (and there is at least one)."""
        key = control.scene_key(value)
        option = control.option(key) if key is not None else None
        if option is None:
            return False
        drivers = [d for b in option.bindings if b.sends and (d := self.devices.get(b.device)) is not None]
        return bool(drivers) and all(getattr(d, "idempotent_recall", False) is True for d in drivers)

    def reapply_controls(self) -> frozenset[str]:
        """Scene groups whose every option :meth:`reapplies`: a panel may send a repeat tap on the
        active tile (it re-applies the look) instead of only nudging it."""
        return frozenset(
            control.id
            for control in self._site.controls
            if control.kind is ControlKind.SCENE_GROUP
            and control.options
            and all(self.reapplies(control, o.key) for o in control.options)
        )

    def _resend_value(self, control: Control, state: ControlState) -> StateValue:
        """What a re-send sends. A scene group re-sends the option it shows (``state.value``), never an
        older one the server commanded before a desk-side change (the dashboard says "Re-send the
        active scene"); nothing shown → nothing to re-send. Levels and mutes prefer the last commanded
        value: for a command-only binding it is the only value known."""
        if control.kind is ControlKind.SCENE_GROUP:
            return _memory_value(control, state.value)
        return _memory_value(control, self._last_commanded.get(control.id, state.value))

    def simulate(self, device_id: str, action: str, **params: Any) -> SimulateResult | None:
        """An admin *Simulate* action on a ``sim`` device (:mod:`automation_server.core.simulate`);
        None when ``device_id`` is not a running ``sim`` device. The caller audits ``device_simulated``
        with the result's ``detail``."""
        from automation_server.core.simulate import simulate

        return simulate(self, device_id, action, **params)

    async def flush_memory(self) -> None:
        """Write every pending ``control_memory`` value now (worker thread)."""
        pending, self._memory_dirty = self._memory_dirty, {}
        for control_id, value in pending.items():
            await self._write_memory(control_id, value)

    # ------------------------------------------------------------------ queries
    def snapshot(self, control_ids: Iterable[str] | None = None) -> dict[str, ControlState]:
        return self.store.snapshot(control_ids)

    def health(self) -> dict[str, DeviceHealth]:
        """Device id → current health (DISABLED for disabled devices)."""
        return {
            d.id: self.devices.health(d.id) if d.enabled else DeviceHealth(Health.DISABLED)
            for d in self._site.devices
        }

    def viewer_options(self, panel_slug: str, control_id: str, *, advanced: bool) -> LookFilter:
        """The looks a panel viewer's placement shows for a scene group: the look filter of the
        placement its commands go through (advanced when ``advanced`` — an advanced-page socket that is
        elevated now — and the control is placed there, else main). No look at all (``NO_LOOK``) for a
        fail-closed placement, or a control this panel does not place."""
        control = self._controls.get(control_id)
        if control is None:
            return NO_LOOK
        access = self._panel_access(panel_slug, control, elevated=advanced)
        return access.looks if access is not None else NO_LOOK

    def panel_state(
        self, panel_slug: str, control_id: str, state: ControlState, *, advanced: bool
    ) -> ControlState:
        """``state`` as that panel viewer may see it (``core.looks.panel_view``): a hidden live look
        becomes the "another look" sentinel and a look note names only the looks it shows."""
        control = self._controls.get(control_id)
        if control is None or control.kind is not ControlKind.SCENE_GROUP:
            return state
        return panel_view(control, state, self.viewer_options(panel_slug, control_id, advanced=advanced))

    def visible_controls(self, panel_slug: str, *, elevated: bool) -> set[str]:
        """Control ids a panel actor may see/operate: main placements, plus advanced when elevated."""
        panel = self._site.panel(panel_slug)
        if panel is None:
            return set()
        ids = _placed_ids(panel, self._controls, Section.MAIN)
        if elevated:
            ids |= _placed_ids(panel, self._controls, Section.ADVANCED)
        return ids

    def effective_cap(self, actor: Actor, control_id: str) -> float:
        """The level cap that applies to ``actor`` for ``control_id`` (1.0 when none).

        For a panel actor this is ``min(placement max_level, hard_max)`` of the placement the actor
        operates (advanced wins when elevated); "never raise above the cap" may still let the actor
        keep a higher level someone else set (:func:`~automation_server.core.mapping.apply_cap`)."""
        control = self._site.control(control_id)
        if control is None:
            return 1.0
        access = self._access(actor, control)
        return access.cap if access is not None else control.params.hard_max

    # ------------------------------------------------------------------ authorization
    def _access(self, actor: Actor, control: Control) -> _Access | None:
        hard_max = control.params.hard_max
        if actor.kind is ActorKind.SYSTEM:
            return _Access(hard_max, capped=False, advanced=True)
        if actor.kind in (ActorKind.USER, ActorKind.API):
            if Permission.CONTROLS_OPERATE in actor.permissions:
                return _Access(hard_max, capped=False, advanced=True)
            if actor.panel_slug is not None and Permission.PANEL_USE in actor.permissions:
                elevated = Permission.PANEL_ADVANCED in actor.permissions
                return self._panel_access(actor.panel_slug, control, elevated=elevated)
            return None
        if actor.kind is ActorKind.PANEL and actor.panel_slug is not None:
            return self._panel_access(actor.panel_slug, control, elevated=actor.elevated)
        return None

    def _panel_access(self, slug: str, control: Control, *, elevated: bool) -> _Access | None:
        panel = self._site.panel(slug)
        if panel is None:
            return None
        placement = _placement_for(panel, control, Section.ADVANCED) if elevated else None
        advanced = placement is not None
        if placement is None:
            placement = _placement_for(panel, control, Section.MAIN)
        if placement is None:
            return None
        cap = control.params.hard_max
        looks = EVERY_LOOK
        if placement.control == control.id:  # not through a mute pairing
            if placement.max_level is not None:
                cap = min(cap, placement.max_level)
            looks = placement.option_filter(control)
        return _Access(cap, capped=True, advanced=advanced, looks=looks)

    @staticmethod
    def _cap_level(access: _Access, control: Control, value: float, state: ControlState) -> float:
        level = clamp01(value)
        if access.capped:
            current = state.value if state.status in KNOWN else None
            known = current if isinstance(current, float) else None
            level = apply_cap(level, access.cap, known)
        return min(level, control.params.hard_max)

    @staticmethod
    def _parse(control: Control, op: CommandOp, value: Any) -> StateValue | _Toggle:
        """The command's target value, or None when op/value do not fit the control."""
        match control.kind:
            case ControlKind.SCENE_GROUP:
                if op in (CommandOp.SELECT, CommandOp.FORCE_SELECT) and isinstance(value, str):
                    return value if control.option(value) is not None else None
            case ControlKind.LEVEL:
                if op is CommandOp.SET:
                    return finite_float(value)
            case ControlKind.MUTE:
                if op is CommandOp.SET and isinstance(value, bool):
                    return value
                if op is CommandOp.TOGGLE and value is None:
                    return _TOGGLE
        return None

    def _refusal(self, control: Control, state: ControlState) -> CommandResult | None:
        """Step 2 of the command path: broken or unavailable controls never queue a command."""
        if control.id in self.broken():
            return _fail("broken", "Needs setup", state)
        if not state.available:
            return _fail("unavailable", f"{control.label} offline", state)
        return None

    def _lock(self, control_id: str) -> asyncio.Lock:
        lock = self._locks.get(control_id)
        if lock is None:
            lock = self._locks[control_id] = asyncio.Lock()
        return lock

    def _release(self, control_id: str, lock: asyncio.Lock) -> None:
        lock.release()
        if control_id not in self._controls and not lock.locked() and self._locks.get(control_id) is lock:
            del self._locks[control_id]  # the control went away while we held its lock

    async def _acquire(self, lock: asyncio.Lock) -> bool:
        """Take a control's lock, waiting at most ``lock_wait_s`` of clock time; False when it stayed
        busy (a hung device holds it for up to ``send_timeout_s``: refuse rather than run late)."""
        if not lock.locked():
            await lock.acquire()
            return True
        acquire = asyncio.ensure_future(lock.acquire())
        timer = asyncio.ensure_future(self.clock.sleep(self.lock_wait_s))
        try:
            await asyncio.wait({acquire, timer}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:  # cancelled while waiting: never leave the lock held
            timer.cancel()
            if acquire.done() and not acquire.cancelled():
                lock.release()
            else:
                acquire.cancel()
            raise
        timer.cancel()
        if acquire.done():
            return True
        acquire.cancel()
        return False

    def _audit(self, sender: _Sender, control: Control, value: StateValue, *, warning: str | None) -> None:
        """The ``control_command`` audit row of a command that was sent (``warning``: not completely)."""
        actor = sender.actor
        try:
            self.audit.record_command(
                actor_type=actor.audit_type,
                actor_id=actor.audit_id,
                control_id=control.id,
                value=value,
                ip=actor.ip,
                previous=sender.previous,
                op=sender.op,
                conn=actor.conn_id,
                holder=actor.holder,
                panel=actor.panel_slug if actor.kind is ActorKind.USER else None,  # a user at a panel
                warning=warning,
            )
        except Exception:  # auditing must never fail a command
            log.exception("audit of %s failed", control.id)

    # ------------------------------------------------------------------ sending
    async def _execute(
        self, control: Control, value: StateValue, *, origin: str, sender: _Sender | None = None
    ) -> CommandResult:
        """Steps 4-6: send, then optimistic state and the confirm timer. Caller holds the lock and
        audits the result; ``sender`` is kept to audit a recall outcome that arrives late."""
        if isinstance(value, float):  # hard_max is an absolute cap, whoever (or whatever) sends
            value = min(clamp01(value), control.params.hard_max)
        plan = self._plan(control, value)
        if not plan:
            return _fail("unavailable", f"{control.label} offline", self.store.get(control.id))
        self._inflight.add(control.id)
        try:
            self._command_serial[control.id] = self._command_serial.get(control.id, 0) + 1
            outcomes = await self._send(plan)
            delivered: list[str] = []
            unstopped: list[tuple[str, str]] = []
            failures: list[tuple[str, BaseException]] = []
            for (device_id, _), exc in zip(plan, outcomes, strict=True):
                if exc is None:
                    delivered.append(device_id)
                elif isinstance(exc, RecallIncomplete) and exc.started:  # sent, but not every stop
                    delivered.append(device_id)
                    unstopped.extend((device_id, address) for address in exc.unstopped)
                    log.warning("%s: recall on %s incomplete: %s", control.id, device_id, exc)
                else:
                    failures.append((device_id, exc))
            if not delivered:
                for device_id, exc in failures:
                    log.warning("%s: send to %s failed: %s", control.id, device_id, exc)
                late = [(d, exc.task) for d, exc in failures if isinstance(exc, _SendTimeout)]
                if late and control.kind is ControlKind.SCENE_GROUP:
                    return self._not_acknowledged(control, value, late, origin=origin, sender=sender)
                if all(isinstance(exc, DeviceUnavailable) for _, exc in failures):
                    return _fail("unavailable", f"{control.label} offline", self.store.get(control.id))
                return _fail("device_error", f"{control.label}: device error", self.store.get(control.id))
            for device_id, exc in failures:
                log.warning("%s: send to %s failed (others succeeded): %s", control.id, device_id, exc)
            failed = [d for d, exc in failures if not isinstance(exc, _SendTimeout)]
            unacked = [d for d, exc in failures if isinstance(exc, _SendTimeout)]  # may still land
            return self._record_sent(control, value, origin, unstopped, failed, unacked)
        finally:
            self._inflight.discard(control.id)
            self._flush_deferred()

    def _record_sent(
        self,
        control: Control,
        value: StateValue,
        origin: str,
        unstopped: Sequence[tuple[str, str]],
        failed: Sequence[str],
        unacked: Sequence[str] = (),
    ) -> CommandResult:
        """Steps 5-6 for a command that was delivered (maybe not completely): optimistic state with the
        warning, scene activity, the confirm timer (and a scene group's settle window). ``failed``:
        devices the send failed on; ``unacked``: devices whose send timed out (it may still land)."""
        warning, note = self._send_warning(control, unstopped, failed, unacked)
        self._unacked.discard(control.id)
        current = self._controls.get(control.id)
        if current is None or _shape(current) != _shape(control):
            # a reload removed or redefined the control while it was being sent: its state now
            # belongs to the new definition (reset and re-read by apply_site)
            return CommandResult(
                ok=True, applied=value, error=warning, state=self.store.get(control.id), note=note
            )
        if (key := control.scene_key(value)) is not None:
            suspects = self._suspects(control, key, unstopped, [*failed, *unacked])
            self._scenes.command(control.id, key, suspects)
            self._settling.open(control)
        status = Status.PENDING if self._can_confirm(control, value) else Status.ASSUMED
        new = self.store.apply(
            control.id, value=value, status=status, origin=origin, error=warning, note=note, force=True
        )
        self._publish(control.id)
        if status is Status.PENDING:
            self._timers.arm(control.id)
            self._wake.set()
        else:
            self._timers.cancel(control.id)
            if control.kind is ControlKind.SCENE_GROUP:
                self._settling.close(control.id)  # nothing will confirm it: no window to wait for
        self._last_commanded[control.id] = value
        self._remember(control, value)
        return CommandResult(ok=True, applied=value, error=warning, state=new, note=note)

    def _not_acknowledged(
        self,
        control: Control,
        value: StateValue,
        late: Sequence[tuple[str, asyncio.Task[BaseException | None]]],
        *,
        origin: str,
        sender: _Sender | None,
    ) -> CommandResult:
        """A scene recall that timed out may still finish (it is never cancelled half-way): the state
        says "Sent, not acknowledged" (its value unchanged), the feedback points are read back, and
        each late outcome is applied when it arrives (:meth:`_late_recall`)."""
        self._unacked.add(control.id)
        if self.store.apply(control.id, error=NOT_ACKNOWLEDGED) is not None:
            self._publish(control.id)
        points = self._index.feedback_points(control)
        if points:
            self._spawn(self._read_points(points), name=f"read:{control.id}")
        serial = self._command_serial.get(control.id, 0)
        for device_id, task in late:
            self._spawn(
                self._late_recall(control, value, device_id, task, serial, origin, sender),
                name=f"late:{control.id}",
            )
        return _fail(
            "device_error", f"{control.label}: {NOT_ACKNOWLEDGED.lower()}", self.store.get(control.id)
        )

    async def _late_recall(
        self,
        control: Control,
        value: StateValue,
        device_id: str,
        task: asyncio.Task[BaseException | None],
        serial: int,
        origin: str,
        sender: _Sender | None,
    ) -> None:
        """The outcome of a recall that timed out, once it finished, applied under the control's lock
        like a deferred event: delivered (or started but incomplete) moves the state to the look as if
        the command had just succeeded and writes the audit row the command did not get (``sender``,
        warning :data:`APPLIED_LATE`); anything else clears "Sent, not acknowledged". Skipped when
        another command for the control ran since (``serial`` is no longer its last), or the control
        changed."""
        outcome = await asyncio.shield(task)
        async with self._lock(control.id):
            current = self._controls.get(control.id)
            latest = self._command_serial.get(control.id, 0) == serial
            if current is None or _shape(current) != _shape(control) or not latest:
                if latest:  # the control changed: nothing is owed to it
                    self._unacked.discard(control.id)
                log.info(
                    "%s: late recall outcome on %s ignored (superseded): %s", control.id, device_id, outcome
                )
                return
            if outcome is None or (isinstance(outcome, RecallIncomplete) and outcome.started):
                log.warning("%s: the recall on %s finished after its timeout", control.id, device_id)
                unstopped = outcome.unstopped if isinstance(outcome, RecallIncomplete) else ()
                result = self._record_sent(control, value, origin, [(device_id, a) for a in unstopped], [])
                if sender is not None and self._late_audited.get(control.id) != serial:
                    self._late_audited[control.id] = serial
                    warning = f"{APPLIED_LATE}. {result.error}" if result.error else APPLIED_LATE
                    self._audit(sender, control, value, warning=warning)
                self._flush_deferred()
                return
            log.warning("%s: the recall on %s failed after its timeout: %s", control.id, device_id, outcome)
            self._unacked.discard(control.id)
            state = self.store.get(control.id)
            cleared = state is not None and state.error == NOT_ACKNOWLEDGED
            if cleared and self.store.apply(control.id, error=None) is not None:
                self._publish(control.id)

    def _send_warning(
        self,
        control: Control,
        unstopped: Sequence[tuple[str, str]],
        failed: Sequence[str],
        unacked: Sequence[str] = (),
    ) -> tuple[str | None, LookNote | None]:
        """The warning of a command that was delivered, but not completely (None when it was), and its
        structured form when it names looks (``core.looks`` words it per viewer). A device whose send
        timed out is "not acknowledged", never "not sent": the send may have landed."""
        parts = [f"Not sent to {self._device_names(failed)}"] if failed else []
        if unacked:
            parts.append(f"Not acknowledged by {self._device_names(unacked)}")
        extra = ". ".join(parts) or None
        if not unstopped:
            return (extra[:MAX_ERROR_LEN] if extra else None), None
        keys: list[str] = []
        for device_id, address in unstopped:
            option = next(
                (
                    o
                    for o in control.options
                    if any(b.device == device_id and b.address == address for b in o.bindings)
                ),
                None,
            )
            keys.append(option.key if option is not None else address)  # never named on a filtered panel
        note = LookNote(LookIssue.UNSTOPPED, tuple(dict.fromkeys(keys)), extra)
        return note_text(control, note), note

    def _device_names(self, device_ids: Sequence[str]) -> str:
        """``"Audio console, Lighting"``: the devices' names (their ids when unknown), without repeats."""
        names = (
            d.name if (d := self._site.device(device_id)) is not None else device_id
            for device_id in device_ids
        )
        return ", ".join(dict.fromkeys(names))

    @staticmethod
    def _suspects(
        control: Control, value: str, unstopped: Sequence[tuple[str, str]], failed: Sequence[str]
    ) -> set[str]:
        """Options of a scene group a recall of ``value`` may have left running: the ones a driver
        could not stop, and every other one commanded through a device the recall never reached."""
        doubt = set(unstopped)
        keys: set[str] = set()
        for option in control.options:
            if option.key == value:
                continue
            for binding in option.bindings:
                if binding.sends and ((binding.device, binding.address) in doubt or binding.device in failed):
                    keys.add(option.key)
        return keys

    def _plan(self, control: Control, value: StateValue) -> SendPlan:
        """One send per command binding whose device has a driver (disabled/misconfigured: none)."""
        plan: SendPlan = []
        if control.kind is ControlKind.SCENE_GROUP:
            option = control.option(value) if isinstance(value, str) else None
            if option is None:
                return plan
            for binding in option.bindings:
                driver = self.devices.get(binding.device) if binding.sends else None
                if driver is None:
                    continue
                group = tuple(
                    other.address
                    for o in control.options
                    if o.key != option.key
                    for other in o.bindings
                    if other.sends and other.device == binding.device
                )
                plan.append((binding.device, _recall(driver, binding.address, group)))
            return plan
        for binding in control.bindings:
            driver = self.devices.get(binding.device) if binding.sends else None
            if driver is None:
                continue
            if control.kind is ControlKind.LEVEL and isinstance(value, float):
                level = to_device(value, binding.min, binding.max)
                plan.append((binding.device, _set_level(driver, binding.address, level)))
            elif control.kind is ControlKind.MUTE and isinstance(value, bool):
                plan.append((binding.device, _set_mute(driver, binding.address, value)))
        return plan

    async def _send(self, plan: SendPlan) -> list[BaseException | None]:
        """Every binding's send at once; each outcome is None (delivered) or the exception."""
        return list(await asyncio.gather(*(self._send_one(start) for _, start in plan)))

    async def _send_one(self, start: Callable[[], Coroutine[Any, Any, None]]) -> BaseException | None:
        """One driver call in its own task, bounded by ``send_timeout_s`` of clock time. A call that
        times out is reported as failed (:class:`_SendTimeout`, carrying the task) and left to finish (it
        is never cancelled half-way); a scene recall's late outcome is applied (``_late_recall``)."""

        async def call() -> BaseException | None:
            try:
                await start()
            except Exception as exc:
                return exc
            return None

        task = self._spawn(call(), name="send")
        timer = asyncio.ensure_future(self.clock.sleep(self.send_timeout_s))
        try:
            await asyncio.wait({task, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
        if not task.done():
            return _SendTimeout(f"no answer within {self.send_timeout_s:g} s", task)
        if task.cancelled():
            return asyncio.CancelledError("send cancelled")
        return task.result()

    def _can_confirm(self, control: Control, value: StateValue) -> bool:
        """True when the primary feedback point of what was commanded can report back."""
        binding = self._index.primary(control.id, control.scene_key(value))
        if binding is None:
            return False
        driver = self.devices.get(binding.device)
        if driver is None or not driver.capabilities & _CAN_CONFIRM:
            return False
        # Optional per-address hint (qlcplus.ws ``gm`` is write-only; qlcplus.osc without a feedback
        # listener never confirms): such a command is ASSUMED instead of a PENDING that times out.
        hint = getattr(driver, "can_confirm", None)
        if callable(hint) and not hint(binding.address):
            return False
        if self.devices.health(binding.device).status in DOWN:
            return False
        return (binding.device, binding.address) not in self._binding_errors

    def _confirm_device(self, control: Control, value: StateValue) -> str:
        binding = self._index.primary(control.id, control.scene_key(value))
        if binding is None:
            return "the device"
        device = self._site.device(binding.device)
        return device.name if device is not None else binding.device

    # ------------------------------------------------------------------ event pump
    def _dispatch(self, item: _Queued | _ReadAnswer) -> None:
        try:
            if isinstance(item, _ReadAnswer):
                self._on_point(item.event, from_read=True)
                return
            event = item.event
            if item.driver is not self.devices.get(event.device_id):
                return  # sent by a driver instance that has been replaced since
            if isinstance(event, PointEvent):
                self._on_point(event, from_read=False)
            elif isinstance(event, HealthEvent):
                self._on_health(event)
            elif isinstance(event, BindingErrorEvent):
                self._on_binding_error(event)
        except Exception:  # the pump must survive anything one event does
            log.exception("handling %r failed", item)

    def _on_point(self, event: PointEvent, *, from_read: bool) -> None:
        refs = self._index.lookup(event.device_id, event.address)
        if not refs:
            return
        if self._inflight and any(ref.control_id in self._inflight for ref in refs):
            self._deferred.append((event, from_read))  # applied right after that command's state
            return
        self._apply_point(event, from_read=from_read)

    def _apply_point(self, event: PointEvent, *, from_read: bool) -> None:
        """Reconcile one report. A ``read()`` answer may predate a command sent while it was in
        flight, so it never overrides a PENDING control (that command's confirmation or timeout
        settles it); pushes always apply (last writer wins)."""
        skip: frozenset[str] = frozenset()
        if from_read:
            skip = frozenset(
                ref.control_id
                for ref in self._index.lookup(event.device_id, event.address)
                if (state := self.store.get(ref.control_id)) is not None and state.status is Status.PENDING
            )
        for control_id, state in apply_point_event(
            self.store,
            self._index,
            event,
            site=self._site,
            scenes=self._scenes,
            skip=skip,
            hold=self._settling.hold,
        ):
            if state.status is Status.CONFIRMED:
                self._timers.cancel(control_id)
            self._settling.close_if_settled(control_id, state)
            if control_id in self._unacked and state.error is None:
                self.store.apply(control_id, error=NOT_ACKNOWLEDGED)  # the late recall may still land
            self._publish(control_id)

    def _flush_deferred(self) -> None:
        if not self._deferred:
            return
        pending, self._deferred = self._deferred, []
        for event, from_read in pending:
            refs = self._index.lookup(event.device_id, event.address)
            if any(ref.control_id in self._inflight for ref in refs):
                self._deferred.append((event, from_read))
            else:
                self._apply_point(event, from_read=from_read)

    def _on_health(self, event: HealthEvent) -> None:
        device_id = event.device_id
        if self._site.device(device_id) is None:
            return
        driver = self.devices.get(device_id)
        if self._driver_seen.get(device_id) is not driver:  # a new driver instance: a fresh start
            self._driver_seen[device_id] = driver
            self._online[device_id] = False
        online = event.health.status is Health.ONLINE
        came_online = online and not self._online.get(device_id, False)
        self._online[device_id] = online
        self._refresh_health(device_id)
        self._refresh_controls(self._index.device_controls(device_id))
        if came_online:
            self._device_online(device_id)

    def _on_binding_error(self, event: BindingErrorEvent) -> None:
        key = (event.device_id, event.address)
        affected = self._index.bound(*key)
        if event.error:
            if not affected:
                return
            self._binding_errors[key] = event.error[:MAX_ERROR_LEN]
        elif self._binding_errors.pop(key, None) is None:
            return
        self._refresh_controls(affected)

    def _device_online(self, device_id: str) -> None:
        """A device came (back) ONLINE: re-assert, then read its other watched feedback points."""
        broken = self.broken()
        reassert = [
            c.id
            for c in self._site.controls
            if device_id in c.params.reassert_on
            and _reasserts(c)
            and c.id not in broken
            and self._last_commanded.get(c.id) is not None
        ]
        skip = set(reassert)
        points = [
            (d, address)
            for control_id in sorted(self._index.device_controls(device_id))
            if control_id not in skip and (control := self._controls.get(control_id)) is not None
            for d, address in self._index.feedback_points(control)
            if d == device_id
        ]
        if points:
            self._spawn(self._read_points(sorted(set(points))), name=f"read:{device_id}")
        for control_id in reassert:
            self._spawn(self._reassert(control_id), name=f"reassert:{control_id}")

    async def _reassert(self, control_id: str) -> None:
        async with self._lock(control_id):
            control = self._controls.get(control_id)
            state = self.store.get(control_id)
            remembered = self._last_commanded.get(control_id)
            value = _memory_value(control, remembered) if control is not None else None
            if control is None or state is None or value is None:
                return
            if self._refusal(control, state) is not None:
                return
            result = await self._execute(control, value, origin=SYSTEM_ORIGIN)
            if result.ok:
                log.info("re-asserted %s = %r", control_id, value)
            else:
                log.warning("re-assert of %s failed: %s", control_id, result.error)

    def resync_devices(self, device_ids: Iterable[str]) -> ResyncResult:
        """Manual heal (the advanced page's "Re-sync devices"): ``read()`` every watched feedback point
        of these devices in the background. The answers go through the pump like any other read (they
        never override a PENDING control) and panels see them as ``state`` pushes.

        Skipped: unknown devices, devices that are down (offline, error, disabled; their own recovery
        resyncs them), devices that cannot read (one-way paths stay ASSUMED: a read could not correct
        them) and devices nothing watches. Each device is re-read at most every
        :data:`RESYNC_COOLDOWN_S` (clock time), so panels cannot hammer a console. Call on the loop."""
        now = self.clock.monotonic()
        asked: list[str] = []
        points: list[tuple[str, str]] = []
        wait = 0.0
        for device_id in dict.fromkeys(device_ids):
            driver = self.devices.get(device_id)
            if driver is None or Capability.READ not in driver.capabilities:
                continue
            if self.devices.health(device_id).status in DOWN:
                continue
            mine = sorted(
                {
                    point
                    for control_id in self._index.device_controls(device_id)
                    if (control := self._controls.get(control_id)) is not None
                    for point in self._index.feedback_points(control)
                    if point[0] == device_id
                }
            )
            if not mine:
                continue
            since = now - self._resynced.get(device_id, now - RESYNC_COOLDOWN_S)
            if since < RESYNC_COOLDOWN_S:
                wait = max(wait, RESYNC_COOLDOWN_S - since)
                continue
            self._resynced[device_id] = now
            asked.append(device_id)
            points.extend(mine)
        if points:
            self._spawn(self._read_points(points), name="read:resync")
        return ResyncResult(tuple(asked), len(points), 0.0 if asked else wait)

    async def _read_points(self, points: Sequence[tuple[str, str]]) -> None:
        """``read()`` each point and feed the answers through the pump (never applied directly)."""

        async def one(device_id: str, address: str) -> None:
            driver = self.devices.get(device_id)
            if driver is None or Capability.READ not in driver.capabilities:
                return
            try:
                event = await driver.read(address)
            except Exception as exc:
                log.warning("read of %s %s failed: %s", device_id, address, exc)
                return
            if event is not None:
                self._queue.put_nowait(_ReadAnswer(event))

        await asyncio.gather(*(one(device_id, address) for device_id, address in points))

    def _expire(self, control_id: str) -> None:
        """Confirm timer expiry. A scene group whose look reports active settles from what is known:
        CONFIRMED when it runs alone, else the mixed ERROR ("Previous look still running: …"; it heals
        when they stop) — but while its settle window is open the select stays PENDING (the others may
        still be fading out; :meth:`_settle_window_ended` decides). Anything else is ERROR "Not confirmed
        by <device>". Unless confirmed (or still settling), the feedback points are read back."""
        control = self._controls.get(control_id)
        state = self.store.get(control_id)
        if control is None or state is None or state.status is not Status.PENDING:
            return
        value = state.value
        key = control.scene_key(value)
        note: LookNote | None = None
        if key is not None and self._scenes.is_active(control_id, key):
            status, note = scene_status(self._scenes, control, key)
            if status is Status.ERROR and side_by_side(note) and self._settling.is_open(control_id):
                return  # the target runs; the previous look may still be fading out
            error = note_text(control, note) if note is not None else None
        else:
            status, error = Status.ERROR, f"Not confirmed by {self._confirm_device(control, value)}"
        self._apply_window_outcome(control, status, error, note)

    def _apply_window_outcome(
        self, control: Control, status: Status, error: str | None, note: LookNote | None
    ) -> None:
        """Apply what a confirm (or settle) window ended with; read the feedback back unless confirmed."""
        new = self.store.apply(control.id, status=status, error=error, note=note)
        if new is not None:
            self._settling.close_if_settled(control.id, new)
            self._publish(control.id)
        if status is Status.CONFIRMED:
            self._settling.close(control.id)
            return
        points = self._index.feedback_points(control)
        if points:
            self._spawn(self._read_points(points), name=f"read:{control.id}")

    # ------------------------------------------------------------------ settle windows (scene groups)
    def _settle_window_ended(self, control_id: str) -> None:
        """A settle window (:class:`~automation_server.core.reconcile.SettleWindows`) ended: a select
        still PENDING whose confirm window already ended, or a look held ASSUMED during a crossfade, is
        settled from what is known now (the mixed ERROR, or CONFIRMED when the look runs alone)."""
        control = self._controls.get(control_id)
        state = self.store.get(control_id)
        if control is None or state is None or control.kind is not ControlKind.SCENE_GROUP:
            return
        value = control.scene_key(state.value)
        if value is None or not self._scenes.is_active(control_id, value):
            if state.status is not Status.PENDING:
                self._settling.close(control_id)
            return  # a PENDING one is settled by its confirm window ("Not confirmed")
        if state.status is Status.PENDING:
            if control_id in self._timers:
                return  # the confirm window decides (the settle window has passed by then)
        elif state.status is not Status.ASSUMED:
            if not state.mixed:
                self._settling.close(control_id)  # settled otherwise (e.g. broken): keep no stale window
            return
        status, note = scene_status(self._scenes, control, value)
        if state.status is Status.ASSUMED and status is not Status.ERROR:
            return  # held, and alone now: its own report already settles it
        error = note_text(control, note) if note is not None else None
        self._apply_window_outcome(control, status, error, note)

    # ------------------------------------------------------------------ derived state
    def _refresh_health(self, device_id: str) -> None:
        health = self.devices.health(device_id)
        previous = self._health_shown.get(device_id)
        if previous == health:
            return
        self._health_shown[device_id] = health
        if previous is None or previous.status is not health.status:
            self._record_health_change(device_id, previous, health)
        try:
            self.publisher.publish_health(device_id, health)
        except Exception:
            log.exception("publishing health of %s failed", device_id)

    def _record_health_change(
        self, device_id: str, previous: DeviceHealth | None, health: DeviceHealth
    ) -> None:
        """Log (and audit) a device's status change, so an outage leaves a record: "the sound chip was
        offline during the service" can be checked in the journal or Admin → Audit afterwards, and a
        48-hour soak (hardware acceptance Q7) can be evaluated. Detail-only changes are not recorded."""
        old = previous.status.value if previous is not None else "unknown"
        new = health.status.value
        if previous is None and health.status in (Health.UNKNOWN, Health.DISABLED):
            return  # start-up: nothing happened yet
        text = f"device {device_id}: {old} -> {new}"
        if health.detail:
            text += f" ({health.detail[:MAX_ERROR_LEN]})"
        level = logging.WARNING if health.status in _BAD_HEALTH else logging.INFO
        log.log(level, "%s", text)
        first_contact = (
            previous is None or previous.status is Health.UNKNOWN
        ) and health.status is Health.ONLINE
        if first_contact:
            return  # every start-up connects every device: logged, not worth an audit row each time
        try:
            self.audit.record(
                "device_health",
                actor_type=ActorType.DEVICE,
                actor_id=device_id,
                target=f"device:{device_id}",
                detail={"from": old, "to": new, "detail": health.detail or None},
            )
        except Exception:
            log.exception("auditing the health of %s failed", device_id)

    def _refresh_controls(self, control_ids: Iterable[str]) -> None:
        """Recompute ``available`` and the broken error of each control; publish what changed.

        A control that becomes broken while PENDING is settled to ERROR at once (no confirmation can
        arrive and its timer is dropped); one whose problem cleared gets its feedback points read, so a
        state that went stale meanwhile recovers. A PENDING control never stays without a timer. A
        CONFIRMED value whose feedback point can no longer report (:meth:`_feedback_up`) is shown
        ASSUMED: e.g. a look stays commandable over OSC while the QLC+ web API is down, but nothing can
        confirm it. When the device is ONLINE again its points are read and settle the state."""
        broken = self.broken()
        recovered: list[tuple[str, str]] = []
        for control_id in control_ids:
            control = self._controls.get(control_id)
            state = self.store.get(control_id)
            if control is None or state is None:
                continue
            reason = broken.get(control_id)
            fields: dict[str, Any] = {"available": reason is None and self._commandable(control)}
            if reason is not None:
                if self._broken_shown.get(control_id) != reason:
                    fields["error"] = reason
                self._broken_shown[control_id] = reason
                self._timers.cancel(control_id)
                if state.status is Status.PENDING:
                    fields.update(status=Status.ERROR, error=reason)
            elif self._broken_shown.pop(control_id, None) is not None:
                fields["error"] = None
                recovered.extend(self._index.feedback_points(control))
            elif state.status is Status.PENDING and control_id not in self._timers:
                self._timers.arm(control_id)  # safety net: its timeout settles it (ERROR + read)
                self._wake.set()
            if state.status is Status.CONFIRMED and not self._feedback_up(control, state.value):
                fields["status"] = Status.ASSUMED  # nothing can confirm the shown value any more
            if self.store.apply(control_id, **fields) is not None:
                self._publish(control_id)
        if recovered:
            self._spawn(self._read_points(sorted(set(recovered))), name="read:recovered")

    def _feedback_up(self, control: Control, value: StateValue) -> bool:
        """False when a primary feedback point that confirms ``value`` cannot report any more: its
        device is OFFLINE/ERROR/DISABLED or the point has a runtime binding error. For a scene group
        that shows an option this is that option's point; one that shows "nothing active" needs every
        option's point."""
        if control.kind is ControlKind.SCENE_GROUP:
            keys: list[str | None] = [value] if isinstance(value, str) else [o.key for o in control.options]
        else:
            keys = [None]
        for key in keys:
            binding = self._index.primary(control.id, key)
            if binding is None:
                continue
            if self.devices.health(binding.device).status in DOWN:
                return False
            if (binding.device, binding.address) in self._binding_errors:
                return False
        return True

    def _commandable(self, control: Control) -> bool:
        """False when every command device is OFFLINE/ERROR/DISABLED (UNKNOWN does not disable)."""
        devices = {b.device for _, b in control.iter_bindings() if b.sends}
        return any(self.devices.health(d).status not in DOWN for d in devices)

    def _send_watch_sets(self, *, only: Collection[str] | None = None) -> None:
        """Each driver's ``watch()`` set, and — to drivers with the optional ``command_points`` hook
        (``drivers.base``) — every address it is sent commands at, so it can check them before a show
        (``qlcplus.ws`` resolves its looks' functions at connect, not mid-recall)."""
        watch = self._index.watch_sets()
        commands = self._index.command_sets()
        for device_id, driver in self.devices.drivers().items():
            if only is not None and device_id not in only:
                continue
            try:
                driver.watch(watch.get(device_id, {}))
            except Exception:
                log.exception("device %s: watch() failed", device_id)
            hook = getattr(driver, "command_points", None)
            if callable(hook):
                try:
                    hook(commands.get(device_id, {}))
                except Exception:
                    log.exception("device %s: command_points() failed", device_id)

    def _restore_memory(self) -> None:
        """Show remembered ``reassert_on`` values (ASSUMED) for controls nobody has reported yet."""
        for control in self._site.controls:
            if not _reasserts(control) or control.id not in self._memory:
                continue
            value = _memory_value(control, self._memory[control.id])
            if value is None:
                continue
            self._last_commanded.setdefault(control.id, value)
            state = self.store.get(control.id)
            if state is None or state.status is not Status.UNKNOWN or state.value is not None:
                continue
            if self.store.apply(control.id, value=value, status=Status.ASSUMED, origin=SYSTEM_ORIGIN):
                self._publish(control.id)

    def _forget(self, control_ids: Iterable[str]) -> None:
        removed = list(control_ids)
        if not removed:
            return
        keep = list(self._controls)
        self._timers.retain(keep)
        self._settling.retain(keep)
        self._scenes.retain(keep)
        for control_id in removed:
            self._unacked.discard(control_id)
            for table in (
                self._broken_shown,
                self._command_serial,
                self._late_audited,
                self._last_commanded,
                self._memory_dirty,
                self._memory_due,
                self._publish_next,
                self._publish_due,
            ):
                table.pop(control_id, None)
            lock = self._locks.get(control_id)
            if lock is not None and not lock.locked():
                del self._locks[control_id]

    def _publish_layout_changes(
        self, old: SiteConfig, old_broken: Mapping[str, str], new: SiteConfig, new_broken: Mapping[str, str]
    ) -> None:
        old_controls, new_controls = old.controls_by_id(), new.controls_by_id()
        for before in old.panels:
            after = new.panel(before.slug)
            if after is None:
                self._safe(self.publisher.publish_reload, before.slug)
                continue
            if before.model_copy(update={"theme": after.theme}) != after or any(
                old_controls.get(c) != new_controls.get(c) or old_broken.get(c) != new_broken.get(c)
                for c in before.control_ids() | after.control_ids()
            ):
                self._safe(self.publisher.publish_reload, before.slug)
            elif before.theme != after.theme:
                self._safe(self.publisher.publish_theme, before.slug, after.theme)

    # ------------------------------------------------------------------ throttled publishing
    @property
    def _publish_interval(self) -> float:
        return 1.0 / self.publish_hz if self.publish_hz > 0 else 0.0

    def _publish(self, control_id: str) -> None:
        """Publish the control's current state now, or once its ≤ ``publish_hz`` slot comes."""
        now = self.clock.monotonic()
        next_at = self._publish_next.get(control_id)
        if next_at is not None and now < next_at:
            self._publish_due[control_id] = next_at
            self._wake.set()
            return
        self._emit_state(control_id, now)

    def _emit_state(self, control_id: str, now: float) -> None:
        self._publish_due.pop(control_id, None)
        state = self.store.get(control_id)
        if state is None:
            return
        self._publish_next[control_id] = now + self._publish_interval
        control = self._controls.get(control_id)
        view: PanelView | None = None
        if control is not None and control.kind is ControlKind.SCENE_GROUP:

            def view(slug: str, advanced: bool) -> ControlState:
                return self.panel_state(slug, control_id, state, advanced=advanced)

        try:
            self.publisher.publish_state(
                control_id, state, broken=control_id in self._broken_shown, view=view
            )
        except Exception:
            log.exception("publishing %s failed", control_id)

    # ------------------------------------------------------------------ control memory
    def _remember(self, control: Control, value: StateValue) -> None:
        if not _reasserts(control):
            return
        self._memory[control.id] = value
        self._memory_dirty[control.id] = value
        self._wake.set()

    async def _write_memory(self, control_id: str, value: StateValue) -> None:
        try:
            await anyio.to_thread.run_sync(self.repo.set_control_memory, control_id, value)
        except Exception:
            log.exception("writing control memory for %s failed", control_id)

    def _write_memory_now(self) -> None:
        """Shutdown: write pending values synchronously (the loop is stopping anyway)."""
        pending, self._memory_dirty = self._memory_dirty, {}
        for control_id, value in pending.items():
            try:
                self.repo.set_control_memory(control_id, value)
            except Exception:
                log.exception("writing control memory for %s failed", control_id)

    # ------------------------------------------------------------------ the pump's clock work
    def _service_due(self) -> None:
        for control_id in self._timers.expired():
            self._expire(control_id)
        for control_id in self._settling.expired():
            self._settle_window_ended(control_id)
        now = self.clock.monotonic()
        for control_id, due in list(self._publish_due.items()):
            if due <= now + DUE_TOLERANCE_S:
                self._emit_state(control_id, now)
        for control_id, value in list(self._memory_dirty.items()):
            due = self._memory_due.get(control_id)
            if due is None or due <= now + DUE_TOLERANCE_S:
                del self._memory_dirty[control_id]
                self._memory_due[control_id] = now + self.memory_interval_s
                write = self._write_memory(control_id, value)
                self._spawn(write, name=f"memory:{control_id}", cancellable=False)

    def _next_deadline(self) -> float | None:
        """The earliest monotonic time the pump has clock work to do (None: nothing scheduled)."""
        deadlines = list(self._publish_due.values())
        if (timer := self._timers.next_deadline()) is not None:
            deadlines.append(timer)
        if (settle := self._settling.next_deadline()) is not None:
            deadlines.append(settle)
        deadlines.extend(self._memory_due[c] for c in self._memory_dirty if c in self._memory_due)
        return min(deadlines, default=None)

    async def _sleep_until(self, deadline: float) -> None:
        """Sleep until ``deadline``, measured when this task actually starts (so a clock that moved
        while it was being scheduled never makes the pump oversleep)."""
        remaining = deadline - self.clock.monotonic()
        if remaining > DUE_TOLERANCE_S:
            await self.clock.sleep(remaining)

    # ------------------------------------------------------------------ helper tasks
    def _spawn(
        self, coro: Coroutine[Any, Any, Any], *, name: str, cancellable: bool = True
    ) -> asyncio.Task[Any]:
        """Start a helper task. On shutdown cancellable ones (reads, re-asserts) are cancelled and
        the others (DB writes running in a worker thread) are awaited, so no write is left holding a
        connection when the database closes."""
        task = asyncio.create_task(coro, name=f"controls:{name}")
        self._tasks.add(task)
        if not cancellable:
            self._writes.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        self._writes.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("task %s crashed", task.get_name(), exc_info=exc)

    async def _cancel_tasks(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            if task not in self._writes:
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._writes.clear()

    @staticmethod
    def _safe(fn: Callable[..., None], *args: Any) -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("publisher call %s failed", getattr(fn, "__name__", fn))


def _recall(driver: Driver, address: str, group: Sequence[str]) -> Callable[[], Coroutine[Any, Any, None]]:
    return lambda: driver.recall(address, group=group)


def _set_level(driver: Driver, address: str, value: float) -> Callable[[], Coroutine[Any, Any, None]]:
    return lambda: driver.set_level(address, value)


def _set_mute(driver: Driver, address: str, muted: bool) -> Callable[[], Coroutine[Any, Any, None]]:
    return lambda: driver.set_mute(address, muted)
