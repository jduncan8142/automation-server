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

__all__ = ["UNSET", "ControlState", "StateStore", "StateValue", "Status"]

StateValue = float | bool | str | None


class Status(enum.StrEnum):
    UNKNOWN = "unknown"  # no information yet (startup, device never answered)
    PENDING = "pending"  # we sent a command; waiting for device confirmation
    CONFIRMED = "confirmed"  # value reported by a device (push, reply, poll, feedback binding)
    ASSUMED = "assumed"  # one-way path: we sent it; nothing can confirm it
    ERROR = "error"  # command failed or was not confirmed in time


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
    ts: float = 0.0
    """Wall clock of the last change, for display."""
    seq: int = 0
    """Increasing per control; clients drop ``state`` messages with a lower seq than the last one
    they applied. A ``snapshot`` **replaces every baseline** (the client adopts the snapshot's seqs
    as-is), and seqs start from the process start time in milliseconds, so they also keep increasing
    across server restarts (see ``live.protocol``)."""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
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
        force: bool = False,
    ) -> ControlState | None:
        """Merge the given fields into the control's state.

        Returns a copy of the new state when anything changed (``seq`` bumped, ``ts`` updated), or
        None when the update was a no-op. ``force=True`` bumps ``seq`` even without a change (used
        to re-broadcast). Unknown controls are created on first apply.
        """
        current = self._states.get(control_id)
        if current is None:
            current = ControlState(ts=self._clock.time(), seq=self._seq.get(control_id, self.seq_base))
            self._states[control_id] = current
            force = True
        updates: dict[str, Any] = {}
        for name, new in (
            ("value", value),
            ("status", status),
            ("available", available),
            ("origin", origin),
            ("error", error),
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
