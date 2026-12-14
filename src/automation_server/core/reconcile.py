"""Driver events → control state: reverse index, confirm timers, scene-group resolution
(architecture §7.2-7.3). Pure logic; :class:`~automation_server.core.controls.ControlService` drives it.

- **Reverse index.** Built from ``both``/``feedback`` bindings: ``(device_id, address)`` →
  ``[BindingRef]``. The first ``both``/``feedback`` binding of a control (or option) is the *primary*
  feedback and is authoritative; others are command fan-out (indexed with ``primary=False`` and never
  applied). Only primary points are watched. The index also maps every bound point and device (command
  bindings included) to its controls, for availability and runtime binding errors. Rebuilt on every
  config change, and each driver's ``watch()`` set is re-sent.
- **Scene groups.** An option is active while its primary feedback reports ``True``; a newly
  started option (a ``False`` → ``True`` change) becomes the shown value, and re-reports of an option
  that is already active (a ``read()`` answer, a resync) never reorder them. A group is CONFIRMED only
  when the shown option reports active **and no other option does** (:func:`scene_status`):
  otherwise it is ERROR with the shown option as its value, a structured
  :class:`~automation_server.core.state.LookNote` and its plain message (``core.looks``) —
  "Previous look still running: <labels>" when the shown look is the one the server last commanded,
  "Several looks running: <labels>" when it was started elsewhere (desk presses), or "Look applied,
  but these could not be stopped: <labels>" for looks a recall could not stop
  (:meth:`SceneTracker.command` ``suspects``; cleared when they report inactive or by the next
  command). It heals by itself: when the other looks report inactive, the group becomes CONFIRMED.
  **Crossfades settle first:** a mixed state that feedback alone produced (looks running side by
  side while one fades out) is shown as the newest look, ASSUMED and without an error, while the
  service's ``hold`` says the group's settle window (``params.settle_s``) is still open; only a mix
  that outlives it becomes the ERROR. A doubt from an incomplete recall is never held.
  While a select is PENDING, nothing but "the target is active and alone" settles it (a ``True`` of
  another option, the target's own ``False`` or a target that is active next to others all leave it
  PENDING); the service decides at the end of the confirm window and of the settle window
  (``ControlService._expire``: "Not confirmed" when the target never reported active; the mixed ERROR
  once ``settle_s`` has passed, CONFIRMED when the tracker already knows the target runs alone).
  When the shown option reports ``False``, the most recent other active option (or ``None``) is shown.
  A ``False`` from an option that is not shown only re-checks the shown option's mixed state; the
  exception is an ASSUMED "nothing active", which the service shows while the read-back device is
  down, and which any report settles again. The tracker only keeps options that still exist
  (:meth:`SceneTracker.keep_options` after every config change).
- **Levels.** Feedback is mapped back through the binding's ``min``/``max`` (``core.mapping.from_device``).
- **Confirmed vs assumed reports.** A ``PointEvent(confirmed=True)`` sets the value with status
  CONFIRMED and clears ``error``. An unconfirmed report only fills in a control that has no better
  information (UNKNOWN, ASSUMED or ERROR) and is shown ASSUMED; it never overrides PENDING or CONFIRMED.
- **Confirm timers.** 2.0 s after a command (re-armed on each level set); expiry → status ERROR
  "Not confirmed by <device>" and a ``read()`` of the feedback points (done by the service).
- **Settle windows.** :class:`SettleWindows` keeps each scene group's settle window (``settle_s``):
  when it ends (a timer polled by the service, like the confirm timers) and, after it passed, that it
  was open until the group settles; its :meth:`SettleWindows.hold` is the ``hold`` above.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Container, Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from automation_server.clock import Clock
from automation_server.core.looks import note_text
from automation_server.core.mapping import from_device
from automation_server.core.model import Binding, Control, ControlKind, SiteConfig
from automation_server.core.state import ControlState, LookIssue, LookNote, StateStore, StateValue, Status
from automation_server.core.validate import ADDRESS_KIND
from automation_server.drivers.base import AddressKind, PointEvent

__all__ = [
    "DEVICE_ORIGIN",
    "DUE_TOLERANCE_S",
    "BindingRef",
    "ConfirmTimers",
    "ReverseIndex",
    "SceneTracker",
    "SettleWindows",
    "apply_point_event",
    "finite_float",
    "point_value",
    "scene_status",
    "side_by_side",
]

DEVICE_ORIGIN: Final = "device"
"""``ControlState.origin`` for values reported by a device."""
DUE_TOLERANCE_S: Final = 1e-6
"""Clock work due within this much of "now" counts as due (float rounding of ``now + delay``)."""

_NO_OVERRIDE_UNCONFIRMED = frozenset({Status.PENDING, Status.CONFIRMED})
_RUNNING_SIDE_BY_SIDE: Final = frozenset({LookIssue.PREVIOUS_RUNNING, LookIssue.SEVERAL_RUNNING})

Hold = Callable[[Control], bool]
"""The settle window (:meth:`SettleWindows.hold`): True while a mixed scene group must not be shown as
an error yet (called when feedback alone makes it mixed; the first call opens the window)."""


@dataclass(frozen=True, slots=True)
class BindingRef:
    control_id: str
    option_key: str | None
    binding: Binding
    primary: bool
    """True for the authoritative feedback binding of its control/option."""


class ReverseIndex:
    """``(device_id, address)`` → bindings that read from it (plus forward lookups for the service)."""

    def __init__(self) -> None:
        self._refs: dict[tuple[str, str], list[BindingRef]] = {}
        self._watch: dict[str, dict[str, AddressKind]] = {}
        self._commands: dict[str, dict[str, AddressKind]] = {}
        self._primary: dict[tuple[str, str | None], Binding] = {}
        self._bound: dict[tuple[str, str], set[str]] = {}
        self._device_controls: dict[str, set[str]] = {}

    @classmethod
    def build(cls, site: SiteConfig, *, broken: frozenset[str] = frozenset()) -> ReverseIndex:
        """Index every readable binding of the non-broken controls in ``site``.

        Every control (broken ones included) appears in the forward lookups (:meth:`bound`,
        :meth:`device_controls`), so runtime binding errors and health still reach it.
        """
        index = cls()
        for control in site.controls:
            for _, binding in control.iter_bindings():
                index._bound.setdefault((binding.device, binding.address), set()).add(control.id)
                index._device_controls.setdefault(binding.device, set()).add(control.id)
                if binding.sends:
                    index._commands.setdefault(binding.device, {})[binding.address] = ADDRESS_KIND[
                        control.kind
                    ]
            if control.id in broken:
                continue
            kind = ADDRESS_KIND[control.kind]
            seen_primary: set[str | None] = set()
            for option_key, binding in control.iter_bindings():
                if not binding.reads:
                    continue
                primary = option_key not in seen_primary
                seen_primary.add(option_key)
                ref = BindingRef(control.id, option_key, binding, primary)
                index._refs.setdefault((binding.device, binding.address), []).append(ref)
                if primary:
                    index._primary[(control.id, option_key)] = binding
                    index._watch.setdefault(binding.device, {})[binding.address] = kind
        return index

    def lookup(self, device_id: str, address: str) -> Sequence[BindingRef]:
        return self._refs.get((device_id, address), ())

    def watch_sets(self) -> dict[str, dict[str, AddressKind]]:
        """Device id → ``{address: kind}`` to pass to each driver's ``watch()``."""
        return {device: dict(points) for device, points in self._watch.items()}

    def command_sets(self) -> dict[str, dict[str, AddressKind]]:
        """Device id → ``{address: kind}`` of every command binding (broken controls included, so a
        driver can report a problem clearing)."""
        return {device: dict(points) for device, points in self._commands.items()}

    def primary(self, control_id: str, option_key: str | None = None) -> Binding | None:
        """The authoritative feedback binding of a control (``option_key=None``) or of one option."""
        return self._primary.get((control_id, option_key))

    def feedback_points(self, control: Control) -> list[tuple[str, str]]:
        """``(device_id, address)`` of every primary feedback point of ``control`` (all options)."""
        keys: Iterable[str | None] = (
            [o.key for o in control.options] if control.kind is ControlKind.SCENE_GROUP else [None]
        )
        points: list[tuple[str, str]] = []
        for key in keys:
            binding = self._primary.get((control.id, key))
            if binding is not None:
                points.append((binding.device, binding.address))
        return points

    def bound(self, device_id: str, address: str) -> frozenset[str]:
        """Controls with *any* binding (command included) at this point."""
        return frozenset(self._bound.get((device_id, address), ()))

    def device_controls(self, device_id: str) -> frozenset[str]:
        """Controls with any binding on this device."""
        return frozenset(self._device_controls.get(device_id, ()))


class ConfirmTimers:
    """Per-control confirmation deadlines on monotonic time (no tasks; polled by the service loop)."""

    def __init__(self, clock: Clock, *, timeout_s: float = 2.0) -> None:
        self.clock = clock
        self.timeout_s = timeout_s
        self._deadlines: dict[str, float] = {}

    def __contains__(self, control_id: object) -> bool:
        return control_id in self._deadlines

    def arm(self, control_id: str, timeout_s: float | None = None) -> None:
        """Start (or restart) the control's deadline ``timeout_s`` (default: the timers' own) from now."""
        delay = self.timeout_s if timeout_s is None else timeout_s
        self._deadlines[control_id] = self.clock.monotonic() + delay

    def cancel(self, control_id: str) -> None:
        self._deadlines.pop(control_id, None)

    def retain(self, control_ids: Iterable[str]) -> None:
        keep = set(control_ids)
        for control_id in [c for c in self._deadlines if c not in keep]:
            del self._deadlines[control_id]

    def expired(self) -> list[str]:
        """Pop and return the controls whose deadline passed."""
        limit = self.clock.monotonic() + DUE_TOLERANCE_S
        due = sorted((c for c, t in self._deadlines.items() if t <= limit), key=self._deadlines.__getitem__)
        for control_id in due:
            del self._deadlines[control_id]
        return due

    def next_deadline(self) -> float | None:
        return min(self._deadlines.values(), default=None)


class SettleWindows:
    """Scene groups' settle windows (``params.settle_s``, about the longest fade-out between looks):
    looks still running side by side within one are a crossfade, not yet an error.

    A window is opened by a select (:meth:`open`) or by the first mix feedback alone produces
    (:meth:`hold`). Its end is a deadline polled by the service (:meth:`expired`,
    :meth:`next_deadline`); after it passed the window is still remembered until the group settles
    (:meth:`close_if_settled`, :meth:`close`), so a mix that outlived it is an error at once and is
    never held again. ``on_open`` is called whenever a deadline is set (the service wakes its pump)."""

    def __init__(self, clock: Clock, *, on_open: Callable[[], None] = lambda: None) -> None:
        self.clock = clock
        self._on_open = on_open
        self._timers = ConfirmTimers(clock)
        """Windows that are open now: their end."""
        self._until: dict[str, float] = {}
        """Scene group → end of its current window, kept after it passed until the group settles."""

    def open(self, control: Control) -> None:
        """A look was sent: looks still running next to it are a crossfade for ``settle_s`` (0: none)."""
        settle_s = control.params.settle_s
        if settle_s <= 0:
            self.close(control.id)
            return
        self._until[control.id] = self.clock.monotonic() + settle_s
        self._timers.arm(control.id, settle_s)
        self._on_open()

    def close(self, control_id: str) -> None:
        """Forget the group's window (it settled, or nothing will confirm it)."""
        self._until.pop(control_id, None)
        self._timers.cancel(control_id)

    def is_open(self, control_id: str) -> bool:
        """True while the group's window has not ended yet."""
        return control_id in self._timers

    def hold(self, control: Control) -> bool:
        """The :data:`Hold` of :func:`apply_point_event`: True while a mix that feedback alone produced
        (a desk crossfade, a restart that found two looks running) must not be an error yet. The first
        mix opens the group's window; once it passed, a mix is an error at once until the group
        settles."""
        if control.params.settle_s <= 0:
            return False
        until = self._until.get(control.id)
        if until is None:
            self.open(control)
            return True
        return self.clock.monotonic() < until - DUE_TOLERANCE_S

    def close_if_settled(self, control_id: str, state: ControlState) -> None:
        """Close the group's window once it settled: CONFIRMED, nothing active, or an error that is not
        about mixed looks ("Not confirmed")."""
        if control_id not in self._until:
            return
        if (
            state.status is Status.CONFIRMED
            or state.value is None
            or (state.status is Status.ERROR and state.note is None)
        ):
            self.close(control_id)

    def expired(self) -> list[str]:
        """Pop and return the groups whose window just ended (they stay remembered, see the class)."""
        return self._timers.expired()

    def next_deadline(self) -> float | None:
        return self._timers.next_deadline()

    def retain(self, control_ids: Iterable[str]) -> None:
        keep = set(control_ids)
        self._timers.retain(keep)
        for control_id in [c for c in self._until if c not in keep]:
            del self._until[control_id]


class SceneTracker:
    """Per scene group: which options report active (in the order they became active), which option
    the server last commanded, and which options its recall could not stop (*suspects*)."""

    def __init__(self) -> None:
        self._active: dict[str, dict[str, int]] = {}
        self._order = itertools.count()
        self._commanded: dict[str, str] = {}
        self._suspects: dict[str, set[str]] = {}

    def report(self, control_id: str, option_key: str, active: bool) -> bool:
        """Record one report; True when the option was not active before (it just started). A
        re-report of an active option keeps its place (reads and resyncs never reorder looks)."""
        options = self._active.setdefault(control_id, {})
        if active:
            if option_key in options:
                return False
            options[option_key] = next(self._order)
            return True
        options.pop(option_key, None)
        suspects = self._suspects.get(control_id)
        if suspects is not None:
            suspects.discard(option_key)  # reported stopped: no longer in doubt
        return False

    def is_active(self, control_id: str, option_key: str) -> bool:
        return option_key in self._active.get(control_id, {})

    def latest(self, control_id: str) -> str | None:
        """The most recently activated option that still reports active, or None."""
        options = self._active.get(control_id)
        if not options:
            return None
        return max(options, key=options.__getitem__)

    def others(self, control_id: str, option_key: str) -> list[str]:
        """Options other than ``option_key`` that report active, newest first."""
        options = self._active.get(control_id, {})
        return sorted((k for k in options if k != option_key), key=options.__getitem__, reverse=True)

    def command(self, control_id: str, option_key: str, suspects: Iterable[str] = ()) -> None:
        """The server sent ``option_key``; ``suspects`` are options its recall could not stop (any
        earlier suspects are replaced: the new recall sent its own stops)."""
        self._commanded[control_id] = option_key
        doubt = {k for k in suspects if k != option_key}
        if doubt:
            self._suspects[control_id] = doubt
        else:
            self._suspects.pop(control_id, None)

    def commanded(self, control_id: str) -> str | None:
        return self._commanded.get(control_id)

    def suspects(self, control_id: str) -> list[str]:
        """Options a recall of the commanded option could not stop and that have not reported
        inactive since (sorted)."""
        return sorted(self._suspects.get(control_id, ()))

    def retain(self, control_ids: Iterable[str]) -> None:
        keep = set(control_ids)
        for table in (self._active, self._commanded, self._suspects):
            for control_id in [c for c in table if c not in keep]:
                del table[control_id]

    def keep_options(self, control_id: str, keys: Container[str]) -> None:
        """Forget activity of options of ``control_id`` that are not in ``keys`` (removed by a reload)."""
        options = self._active.get(control_id)
        if options is not None:
            for key in [k for k in options if k not in keys]:
                del options[key]
        if self._commanded.get(control_id) is not None and self._commanded[control_id] not in keys:
            del self._commanded[control_id]
        suspects = self._suspects.get(control_id)
        if suspects is not None:
            self._suspects[control_id] = {k for k in suspects if k in keys}

    def forget(self, control_id: str) -> None:
        """Drop everything known about one scene group (its bindings changed)."""
        self._active.pop(control_id, None)
        self._commanded.pop(control_id, None)
        self._suspects.pop(control_id, None)


def scene_status(
    tracker: SceneTracker, control: Control, value: str, *, confirmed: bool = True
) -> tuple[Status, LookNote | None]:
    """``(status, note)`` of a scene group showing ``value``, an option that reports active.

    CONFIRMED (ASSUMED for an unconfirmed report) when no other option reports active and no recall
    left one in doubt; otherwise ERROR with a :class:`LookNote` naming the other looks (module
    docstring; :func:`automation_server.core.looks.note_text` words it)."""
    others = tracker.others(control.id, value)
    commanded = tracker.commanded(control.id) == value
    doubt = [k for k in tracker.suspects(control.id) if k != value and k not in others] if commanded else []
    if not others and not doubt:
        return (Status.CONFIRMED if confirmed else Status.ASSUMED), None
    if not others:
        return Status.ERROR, LookNote(LookIssue.UNSTOPPED, tuple(doubt))
    if commanded:
        return Status.ERROR, LookNote(LookIssue.PREVIOUS_RUNNING, (*others, *doubt))
    return Status.ERROR, LookNote(LookIssue.SEVERAL_RUNNING, (value, *others))


def side_by_side(note: LookNote | None) -> bool:
    """True for a note about looks that *report* running next to the shown one (a crossfade can explain
    it for a while); False for a recall's doubt, which no feedback explains."""
    return note is not None and note.issue in _RUNNING_SIDE_BY_SIDE


def finite_float(value: object) -> float | None:
    """``value`` as a finite float, or None (bools, non-numbers, NaN/±inf and ints too large for a
    float are all refused; never raises)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def point_value(control: Control, binding: Binding, raw: object) -> StateValue:
    """A device report as this control's value (None when it cannot be interpreted)."""
    match control.kind:
        case ControlKind.LEVEL:
            number = finite_float(raw)
            return None if number is None else from_device(number, binding.min, binding.max)
        case ControlKind.MUTE | ControlKind.SCENE_GROUP:
            if isinstance(raw, bool):
                return raw
            number = finite_float(raw)
            return None if number is None else number != 0
    return None


def apply_point_event(
    store: StateStore,
    index: ReverseIndex,
    event: PointEvent,
    *,
    site: SiteConfig,
    scenes: SceneTracker | None = None,
    skip: Container[str] = (),
    hold: Hold | None = None,
) -> list[tuple[str, ControlState]]:
    """Apply one device report; returns ``(control_id, new_state)`` for every control that changed.

    Only primary feedback refs are applied, and none of the controls in ``skip``. ``scenes`` keeps
    scene-group activity between calls (a throwaway tracker is used when omitted, which still gives
    "latest True wins"). ``hold`` is the service's settle window for looks running side by side
    (module docstring; None: never held).
    """
    tracker = scenes if scenes is not None else SceneTracker()
    changes: list[tuple[str, ControlState]] = []
    for ref in index.lookup(event.device_id, event.address):
        if not ref.primary or ref.control_id in skip:
            continue
        control = site.control(ref.control_id)
        if control is None:
            continue
        value = point_value(control, ref.binding, event.value)
        if value is None:
            continue
        current = store.get(control.id)
        if not event.confirmed and current is not None and current.status in _NO_OVERRIDE_UNCONFIRMED:
            continue
        if control.kind is ControlKind.SCENE_GROUP:
            if ref.option_key is None:
                continue
            outcome = _scene_report(
                tracker, control, ref.option_key, bool(value), current, event.confirmed, hold
            )
            if outcome is None:
                continue
            value, status, note = outcome
        else:
            status, note = (Status.CONFIRMED if event.confirmed else Status.ASSUMED), None
        error = note_text(control, note) if note is not None else None
        new = store.apply(
            control.id, value=value, status=status, origin=DEVICE_ORIGIN, error=error, note=note
        )
        if new is not None:
            changes.append((control.id, new))
    return changes


def _scene_report(
    tracker: SceneTracker,
    control: Control,
    option_key: str,
    active: bool,
    current: ControlState | None,
    confirmed: bool,
    hold: Hold | None = None,
) -> tuple[StateValue, Status, LookNote | None] | None:
    """``(value, status, note)`` of a scene group after one option's report, or None for "no
    change" (rules in the module docstring)."""
    started = tracker.report(control.id, option_key, active)
    shown = current.value if current is not None else None
    if current is not None and current.status is Status.PENDING:
        # A select in its confirm window: only "the target is active, and alone" settles it.
        if not isinstance(shown, str) or not tracker.is_active(control.id, shown):
            return None
        status, _note = scene_status(tracker, control, shown, confirmed=confirmed)
        return (shown, status, None) if status is not Status.ERROR else None
    value: StateValue
    if active and (started or not (isinstance(shown, str) and tracker.is_active(control.id, shown))):
        value = option_key  # a look that just started (or the shown one is not running): newest wins
    elif isinstance(shown, str) and tracker.is_active(control.id, shown):
        value = shown  # the shown look still runs: re-check whether it runs alone
    elif current is not None and shown is None and current.status is Status.ASSUMED:
        # "nothing active", shown ASSUMED while its read-back device was down: reports confirm it again
        value = tracker.latest(control.id)
    elif not active and shown == option_key:
        value = tracker.latest(control.id)  # the shown look stopped: the newest one still running
    else:
        return None  # an inactive report from an option that is not shown changes nothing
    if not isinstance(value, str):
        return value, (Status.CONFIRMED if confirmed else Status.ASSUMED), None
    status, note = scene_status(tracker, control, value, confirmed=confirmed)
    if status is Status.ERROR and side_by_side(note) and hold is not None and hold(control):
        return value, Status.ASSUMED, None  # a crossfade, maybe: the newest look, no error yet
    return value, status, note
