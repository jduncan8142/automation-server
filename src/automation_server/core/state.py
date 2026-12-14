"""Live control state (architecture §7.1).

Live device state is never persisted; it is rebuilt from devices on startup. ``StateStore`` is
mutated only by the ``ControlService`` consumer task, so it needs no locking. Readers get copies.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from typing import Any, Final

from automation_server.clock import Clock

__all__ = [
    "LIVE_STATUSES",
    "MAX_ERROR_LEN",
    "UNSET",
    "ControlState",
    "LookIssue",
    "LookNote",
    "StateStore",
    "StateValue",
    "Status",
]

StateValue = float | bool | str | None


class Status(enum.StrEnum):
    UNKNOWN = "unknown"  # no information yet (startup, device never answered)
    PENDING = "pending"  # we sent a command; waiting for device confirmation
    CONFIRMED = "confirmed"  # value reported by a device (push, reply, poll, feedback binding)
    ASSUMED = "assumed"  # one-way path: we sent it; nothing can confirm it
    ERROR = "error"  # command failed or was not confirmed in time


LIVE_STATUSES: Final = frozenset({Status.PENDING, Status.CONFIRMED, Status.ASSUMED})
"""Statuses whose value is live: sent, reported or assumed in effect (mirrors ``LIVE_STATUSES`` in
tiles.js)."""
MAX_ERROR_LEN: Final = 200
"""The longest ``ControlState.error`` (and driver-reported problem text) the service keeps."""


class LookIssue(enum.StrEnum):
    """What a scene group's look note is about (``core.looks`` words it per viewer)."""

    PREVIOUS_RUNNING = "previous_running"
    """The shown look is the one the server last commanded, and others still report active."""
    SEVERAL_RUNNING = "several_running"
    """Several looks report active and the shown (newest) one was started elsewhere."""
    UNSTOPPED = "unstopped"
    """A recall could not stop these looks and nothing has reported them inactive since."""


@dataclass(frozen=True, slots=True)
class LookNote:
    """The structured form of a scene group's mixed-look message: ``error`` keeps the full text (admin,
    dashboard, API, audit), and panels word it again from this for what *they* may see
    (:func:`automation_server.core.looks.note_text`), so a hidden look's label never reaches them."""

    issue: LookIssue
    keys: tuple[str, ...]
    """Option keys the message names, in the order it names them (an unknown key — e.g. a device
    address a driver reported — is named as itself on admin surfaces and never on a filtered panel)."""
    extra: str | None = None
    """Text that follows the look part and names no look (e.g. "Not sent to Audio console")."""


@dataclass(slots=True)
class ControlState:
    """State of one control as shown to every client."""

    value: StateValue = None
    status: Status = Status.UNKNOWN
    available: bool = True
    """False when every command device is OFFLINE/ERROR/DISABLED (UNKNOWN does not disable)."""
    origin: str | None = None
    """Connection id / ``"api"`` / ``"device"`` / ``"system"``."""
    error: str | None = None
    """Human-readable problem or warning (full text: admin surfaces; panels see a per-viewer form)."""
    note: LookNote | None = None
    """Scene groups: the structured form of a mixed-look ``error`` (set together with it; cleared by
    any other ``error``). Never serialized: panel views turn it into their own text."""
    other: bool = False
    """Panel views only (:func:`automation_server.core.looks.panel_view`): the live look is one this
    viewer's placement does not show; ``value`` is then None. Never set on the stored state."""
    ts: float = 0.0
    """Wall clock of the last change, for display."""
    seq: int = 0
    """Increasing per control; clients drop ``state`` messages with a lower seq than the last one
    they applied. A ``snapshot`` **replaces every baseline** (the client adopts the snapshot's seqs
    as-is), and seqs start from the process start time in milliseconds, so they also keep increasing
    across server restarts (see ``live.protocol``)."""

    @property
    def mixed(self) -> bool:
        """A scene group in ERROR because other looks run next to the shown one (or may: a recall could
        not stop them): the shown look itself is reported running."""
        return self.status is Status.ERROR and self.note is not None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        data.pop("note", None)  # structured, admin-side detail; ``error`` carries the text
        return data


class _Unset(enum.Enum):
    UNSET = enum.auto()


UNSET: Final = _Unset.UNSET
"""Sentinel for :meth:`StateStore.apply` meaning "leave this field as it is"."""


class StateStore:
    """In-memory map of control id → :class:`ControlState` with a per-control sequence number.

    ``seq`` survives :meth:`remove`/:meth:`retain`, so a control that disappears and comes back on a
    config reload never reuses a sequence number a client has already seen. Every control's sequence
    starts at :attr:`seq_base` (wall-clock milliseconds when the store was created), so a restarted
    server's seqs are higher than the previous process's unless it changed one control more than
    once per millisecond of uptime. Clients still reset their baselines on every snapshot, which
    covers a wall clock that stepped backwards.
    """

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._states: dict[str, ControlState] = {}
        self._seq: dict[str, int] = {}
        self.seq_base: int = int(clock.time() * 1000)

    def __contains__(self, control_id: object) -> bool:
        return control_id in self._states

    def __len__(self) -> int:
        return len(self._states)

    def ids(self) -> list[str]:
        return list(self._states)

    def ensure(self, control_id: str, *, available: bool = True) -> ControlState:
        """Create an UNKNOWN state for ``control_id`` if missing; return a copy of the current state."""
        state = self._states.get(control_id)
        if state is None:
            seq = self._next_seq(control_id)
            state = ControlState(available=available, ts=self._clock.time(), seq=seq)
            self._states[control_id] = state
        return replace(state)

    def get(self, control_id: str) -> ControlState | None:
        """A copy of the state, or None when the control is unknown."""
        state = self._states.get(control_id)
        return None if state is None else replace(state)

    def apply(
        self,
        control_id: str,
        *,
        value: StateValue | _Unset = UNSET,
        status: Status | _Unset = UNSET,
        available: bool | _Unset = UNSET,
        origin: str | _Unset | None = UNSET,
        error: str | _Unset | None = UNSET,
        note: LookNote | _Unset | None = UNSET,
        force: bool = False,
    ) -> ControlState | None:
        """Merge the given fields into the control's state.

        ``note`` belongs to ``error``: an ``error`` given without a ``note`` clears the note.

        Returns a copy of the new state when anything changed (``seq`` bumped, ``ts`` updated), or
        None when the update was a no-op. ``force=True`` bumps ``seq`` even without a change (used
        to re-broadcast). Unknown controls are created on first apply.
        """
        current = self._states.get(control_id)
        if current is None:
            current = ControlState(ts=self._clock.time(), seq=self._seq.get(control_id, self.seq_base))
            self._states[control_id] = current
            force = True
        if error is not UNSET and note is UNSET:
            note = None
        updates: dict[str, Any] = {}
        for name, new in (
            ("value", value),
            ("status", status),
            ("available", available),
            ("origin", origin),
            ("error", error),
            ("note", note),
        ):
            if new is UNSET:
                continue
            old = getattr(current, name)
            if old != new or type(old) is not type(new):
                updates[name] = new
        if not updates and not force:
            return None
        for name, new in updates.items():
            setattr(current, name, new)
        current.ts = self._clock.time()
        current.seq = self._next_seq(control_id)
        return replace(current)

    def snapshot(self, control_ids: Iterable[str] | None = None) -> dict[str, ControlState]:
        """Copies of all states, or of the given controls that exist."""
        if control_ids is None:
            return {cid: replace(s) for cid, s in self._states.items()}
        return {cid: replace(self._states[cid]) for cid in control_ids if cid in self._states}

    def remove(self, control_id: str) -> bool:
        return self._states.pop(control_id, None) is not None

    def retain(self, control_ids: Iterable[str]) -> list[str]:
        """Drop every control not in ``control_ids`` (after a config reload); return removed ids."""
        keep = set(control_ids)
        removed = [cid for cid in self._states if cid not in keep]
        for cid in removed:
            del self._states[cid]
        return removed

    def _next_seq(self, control_id: str) -> int:
        seq = self._seq.get(control_id, self.seq_base) + 1
        self._seq[control_id] = seq
        return seq
