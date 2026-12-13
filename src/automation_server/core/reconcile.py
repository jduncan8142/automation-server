"""Driver events → control state: reverse index, confirm timers, scene-group resolution
(architecture §7.2-7.3). Pure logic; :class:`~automation_server.core.controls.ControlService` drives it.

- **Reverse index.** Built from ``both``/``feedback`` bindings: ``(device_id, address)`` →
  ``[BindingRef]``. The first ``both``/``feedback`` binding of a control (or option) is the *primary*
  feedback and is authoritative; others are command fan-out (indexed with ``primary=False`` and never
  applied). Only primary points are watched. The index also maps every bound point and device (command
  bindings included) to its controls, for availability and runtime binding errors. Rebuilt on every
  config change, and each driver's ``watch()`` set is re-sent.
- **Scene groups.** An option is active when its primary feedback reports ``True`` (latest True wins).
  When the active option reports ``False`` and nothing else is active, the value becomes ``None``; if
  another option still reports active, the most recent of those wins. A ``False`` from an option that
  is not the current value changes nothing (so it never "confirms" a pending select of another option;
  the exception is an ASSUMED "nothing active", which the service shows while the read-back device is
  down, and which any report settles again),
  and neither does a ``False`` for the option a select is still PENDING on: it may describe the device
  from before the pulse landed, and accepting it would re-enable a second pulse (which toggles a QLC+
  look off). The confirm timer settles that case (ERROR, then a ``read()``). The tracker only keeps
  options that still exist (:meth:`SceneTracker.keep_options` after every config change).
- **Levels.** Feedback is mapped back through the binding's ``min``/``max`` (``core.mapping.from_device``).
- **Confirmed vs assumed reports.** A ``PointEvent(confirmed=True)`` sets the value with status
  CONFIRMED and clears ``error``. An unconfirmed report only fills in a control that has no better
  information (UNKNOWN, ASSUMED or ERROR) and is shown ASSUMED; it never overrides PENDING or CONFIRMED.
- **Confirm timers.** 2.0 s after a command (re-armed on each level set); expiry → status ERROR
  "Not confirmed by <device>" and a ``read()`` of the feedback points (done by the service).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Container, Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from automation_server.clock import Clock
from automation_server.core.mapping import from_device
from automation_server.core.model import Binding, Control, ControlKind, SiteConfig
from automation_server.core.state import ControlState, StateStore, StateValue, Status
from automation_server.core.validate import ADDRESS_KIND
from automation_server.drivers.base import AddressKind, PointEvent

__all__ = [
    "DEVICE_ORIGIN",
    "DUE_TOLERANCE_S",
    "BindingRef",
    "ConfirmTimers",
    "ReverseIndex",
    "SceneTracker",
    "apply_point_event",
    "finite_float",
    "point_value",
]

DEVICE_ORIGIN: Final = "device"
"""``ControlState.origin`` for values reported by a device."""
DUE_TOLERANCE_S: Final = 1e-6
"""Clock work due within this much of "now" counts as due (float rounding of ``now + delay``)."""

_NO_OVERRIDE_UNCONFIRMED = frozenset({Status.PENDING, Status.CONFIRMED})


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

    def arm(self, control_id: str) -> None:
        """Start (or restart) the control's deadline ``timeout_s`` from now."""
        self._deadlines[control_id] = self.clock.monotonic() + self.timeout_s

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


class SceneTracker:
    """Which options of each scene group currently report active, in report order."""

    def __init__(self) -> None:
        self._active: dict[str, dict[str, int]] = {}
        self._order = itertools.count()

    def report(self, control_id: str, option_key: str, active: bool) -> None:
        options = self._active.setdefault(control_id, {})
        if active:
            options[option_key] = next(self._order)
        else:
            options.pop(option_key, None)

    def latest(self, control_id: str) -> str | None:
        """The most recently activated option that still reports active, or None."""
        options = self._active.get(control_id)
        if not options:
            return None
        return max(options, key=options.__getitem__)

    def retain(self, control_ids: Iterable[str]) -> None:
        keep = set(control_ids)
        for control_id in [c for c in self._active if c not in keep]:
            del self._active[control_id]

    def keep_options(self, control_id: str, keys: Container[str]) -> None:
        """Forget activity of options of ``control_id`` that are not in ``keys`` (removed by a reload)."""
        options = self._active.get(control_id)
        if options is None:
            return
        for key in [k for k in options if k not in keys]:
            del options[key]

    def forget(self, control_id: str) -> None:
        """Drop everything known about one scene group (its bindings changed)."""
        self._active.pop(control_id, None)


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
) -> list[tuple[str, ControlState]]:
    """Apply one device report; returns ``(control_id, new_state)`` for every control that changed.

    Only primary feedback refs are applied, and none of the controls in ``skip``. ``scenes`` keeps
    scene-group activity between calls (a throwaway tracker is used when omitted, which still gives
    "latest True wins").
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
            changed, value = _scene_value(tracker, control.id, ref.option_key, bool(value), current)
            if not changed:
                continue
        status = Status.CONFIRMED if event.confirmed else Status.ASSUMED
        new = store.apply(control.id, value=value, status=status, origin=DEVICE_ORIGIN, error=None)
        if new is not None:
            changes.append((control.id, new))
    return changes


def _scene_value(
    tracker: SceneTracker, control_id: str, option_key: str, active: bool, current: ControlState | None
) -> tuple[bool, StateValue]:
    """``(changed, value)``: the scene group's value after one option's report."""
    tracker.report(control_id, option_key, active)
    if active:
        return True, option_key
    if current is not None and current.value is None and current.status is Status.ASSUMED:
        # "nothing active", shown ASSUMED while its read-back device was down: reports confirm it again
        return True, tracker.latest(control_id)
    if current is None or current.value != option_key:
        return False, None  # an inactive report from an option that is not shown changes nothing
    if current.status is Status.PENDING:
        return False, None  # "not yet": the select's own confirmation or its timeout settles it
    return True, tracker.latest(control_id)
