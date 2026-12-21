"""Non-blocking audit writer (architecture §9.8).

``AuditLog.record()`` appends to an in-memory buffer; :meth:`AuditLog.run` batch-inserts every second
through a worker thread. Fader drags are coalesced into one ``control_command`` row per control after
2 s without change ("main.volume 0.62 → 0.40 by panel main").

**Coalescing.** :meth:`AuditLog.record_command` with a *level* value (a float) opens or extends an open
"drag" row for that control: ``detail = {"op", "from", "value", "count"}`` (plus ``conn`` and ``holder``
when known), where ``from`` is the control's value before the first command of the drag and ``value``
the last commanded one. The row is queued once the control has been quiet for ``coalesce_s`` (checked on
every :meth:`flush`), once the drag is ``max_drag_s`` old even if it never went quiet (so rows reach the
DB promptly and an unclean power-off loses little), as soon as a *different source* writes the same
control, or on :meth:`drain`. The source is the actor plus its IP, connection and panel holder: several
kiosks share one panel slug, so each browser keeps its own rows and its own IP. Selects and mutes
(strings/bools) are recorded at once: each is a deliberate action worth its own row. Open drags are
bounded by the number of controls.

**Thread-safe.** ``record()`` may be called from any thread: sync FastHTML/FastAPI handlers run in the
threadpool (login, PIN, pairing, setup) while WebSocket commands and the sweeper call it on the loop.
The buffer is a lock-protected deque, never an ``asyncio.Queue`` (not thread-safe).

**Bounded.** At most ``max_queue`` rows wait; beyond that rows are counted, not stored, and one
``audit_dropped`` row with the count is written once there is room again, so an unauthenticated flood
(``/pair``, ``/login``) cannot exhaust memory. Rows are bounded in size too: ``actor_id``, ``target`` and
``ip`` are cut to :data:`MAX_FIELD` characters, and every string in ``detail`` to :data:`MAX_STRING`
(containers to :data:`MAX_ITEMS` entries).

**One bad row never costs a batch.** ``detail`` is made JSON-safe in ``record()`` (NaN/±inf become
``null``, unknown objects their ``str()``), and if a batch insert still fails the rows are retried one
by one so only the offending row is lost. :meth:`drain` (used on shutdown) closes every open drag and
loops until the buffer is empty.

**One registry of action codes.** :data:`ACTIONS` maps every code that is recorded to its filter group,
tone and words (:class:`ActionInfo`). Admin → Audit builds its chips, suggestions and tones from it and
the dashboard's activity card its labels; a guardrail test fails when a new ``record(...)`` call uses a
code that is not registered. Targets have one spelling per kind: :func:`target_panel`
(``panel:<slug>``), :func:`target_device` (``device:<id>``); a user is named by username and a command
by its control id.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import logging
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal

import anyio

from automation_server.clock import Clock
from automation_server.core.model import ActorType
from automation_server.db.repo import AuditRecord, Repo

__all__ = [
    "ACTIONS",
    "ACTION_GROUP_ORDER",
    "MAX_FIELD",
    "MAX_ITEMS",
    "MAX_STRING",
    "ActionInfo",
    "AuditLog",
    "json_safe",
    "panel_of_target",
    "target_device",
    "target_panel",
]

log = logging.getLogger(__name__)

AuditListener = Callable[[list[AuditRecord]], None]

MAX_FIELD: Final = 256
"""Longest ``actor_id`` / ``target`` / ``ip`` kept (longer values are cut)."""
MAX_STRING: Final = 1024
"""Longest string kept inside ``detail`` (keys included)."""
MAX_ITEMS: Final = 100
"""Most entries kept per list/mapping inside ``detail``."""
_MAX_DEPTH: Final = 8
_CUT: Final = "…"


# --------------------------------------------------------------------------- action registry
Tone = Literal["bad", "good", "warn", "neutral"]


@dataclass(frozen=True, slots=True)
class ActionInfo:
    """What Admin → Audit and the dashboard know about one action code."""

    group: str
    """The filter chip it belongs to (:data:`ACTION_GROUP_ORDER`)."""
    label: str
    """Plain words for the dashboard's activity card ("Kiosk paired")."""
    tone: Tone = "neutral"


ACTION_GROUP_ORDER: Final = (
    "Sign-ins",
    "Sessions",
    "Users",
    "PIN",
    "Elevation",
    "Panels",
    "Commands",
    "Schedules",
    "Configuration",
    "Device health",
    "Downloads",
    "System",
)

_A = ActionInfo
ACTIONS: Final[Mapping[str, ActionInfo]] = MappingProxyType(
    {
        "login_ok": _A("Sign-ins", "Signed in", "good"),
        "login_fail": _A("Sign-ins", "Sign-in failed", "bad"),
        "login_failures_alert": _A("Sign-ins", "Many failed sign-ins in a row", "bad"),
        "logout": _A("Sign-ins", "Signed out"),
        "setup_fail": _A("Sign-ins", "Setup token refused", "bad"),
        "session_revoked": _A("Sessions", "Session ended", "warn"),
        "user_created": _A("Users", "User created", "warn"),
        "user_updated": _A("Users", "User changed", "warn"),
        "user_password_reset": _A("Users", "Password reset", "warn"),
        "user_disabled": _A("Users", "User disabled", "warn"),
        "user_enabled": _A("Users", "User enabled"),
        "user_unlocked": _A("Users", "User unlocked"),
        "user_deleted": _A("Users", "User deleted", "warn"),
        "lockout_cleared": _A("Users", "Lockout cleared", "warn"),
        "pin_ok": _A("PIN", "Advanced unlocked", "good"),
        "pin_fail": _A("PIN", "Incorrect PIN", "bad"),
        "pin_lockout": _A("PIN", "PIN entry locked", "bad"),
        "pin_changed": _A("PIN", "PIN changed", "warn"),
        "elevation_start": _A("Elevation", "Advanced unlocked", "good"),
        "elevation_end": _A("Elevation", "Advanced locked"),
        "panel_paired": _A("Panels", "Kiosk paired", "good"),
        "panel_revoked": _A("Panels", "Kiosk access revoked", "warn"),
        "panel_resync": _A("Panels", "Devices re-read"),
        "pair_fail": _A("Panels", "Pairing code refused", "bad"),
        "pairing_code_issued": _A("Panels", "Pairing code issued"),
        "pairing_code_cancelled": _A("Panels", "Pairing code cancelled"),
        "pairing_codes_burned": _A("Panels", "Pairing codes burned (too many wrong codes)", "bad"),
        "control_command": _A("Commands", "Command"),
        "schedule_run": _A("Schedules", "Scheduled action ran"),
        "schedule_changed": _A("Schedules", "Schedule changed", "warn"),
        "config_changed": _A("Configuration", "Configuration changed", "warn"),
        "device_changed": _A("Configuration", "Device changed", "warn"),
        "device_simulated": _A("Configuration", "Simulated a change at the device", "warn"),
        "devices_restarted": _A("Configuration", "Devices restarted", "warn"),
        "seed_imported": _A("Configuration", "Seed imported", "warn"),
        "setup_completed": _A("Configuration", "First admin created", "good"),
        "validation_run": _A("Configuration", "Validation run"),
        "device_health": _A("Device health", "Device status changed", "warn"),
        "backup_downloaded": _A("Downloads", "Backup downloaded"),
        "seed_exported": _A("Downloads", "Seed exported"),
        "audit_exported": _A("Downloads", "Audit log exported"),
        "audit_dropped": _A("System", "Audit rows dropped", "bad"),
    }
)
"""Every audit action code that is recorded (a guardrail test keeps this complete)."""
del _A


def target_panel(slug: str) -> str:
    """The audit ``target`` of a panel: ``panel:<slug>``."""
    return f"panel:{slug}"


def target_device(device_id: str) -> str:
    """The audit ``target`` of a device: ``device:<id>``."""
    return f"device:{device_id}"


def panel_of_target(target: str | None) -> str | None:
    """The slug in a ``panel:<slug>`` target, else None."""
    if target and target.startswith("panel:") and len(target) > len("panel:"):
        return target[len("panel:") :]
    return None


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + _CUT


def _field(value: str | None) -> str | None:
    return None if value is None else _cut(value, MAX_FIELD)


def json_safe(value: Any, _depth: int = 0) -> Any:
    """A bounded copy of ``value`` that ``json.dumps(..., allow_nan=False)`` always accepts."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        return _cut(value, MAX_STRING)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if _depth >= _MAX_DEPTH:
        return _cut(str(value), MAX_STRING)
    if isinstance(value, Mapping):
        items = itertools.islice(value.items(), MAX_ITEMS)
        return {_cut(str(k), MAX_STRING): json_safe(v, _depth + 1) for k, v in items}
    if isinstance(value, list | tuple | set | frozenset):
        return [json_safe(v, _depth + 1) for v in itertools.islice(value, MAX_ITEMS)]
    return _cut(str(value), MAX_STRING)


@dataclass(slots=True)
class _Drag:
    """An open, coalesced ``control_command`` row for one control."""

    control_id: str
    source: _Source
    op: str | None
    first: Any
    """The control's value before the drag started."""
    last: Any
    count: int
    started: datetime
    started_at: float
    """Monotonic time of the first command in the drag."""
    last_at: float
    """Monotonic time of the latest command in the drag."""

    def to_record(self) -> AuditRecord:
        detail = {"op": self.op, "from": self.first, "value": self.last, "count": self.count}
        return AuditRecord(
            ts=self.started,
            actor_type=self.source.actor_type,
            action="control_command",
            actor_id=_field(self.source.actor_id),
            target=_field(self.control_id),
            detail=json_safe(detail | self.source.extra()),
            ip=_field(self.source.ip),
        )


@dataclass(frozen=True, slots=True)
class _Source:
    """Who sent a command, as precisely as known: a drag only coalesces commands of one source."""

    actor_type: ActorType
    actor_id: str | None
    ip: str | None
    conn: str | None
    holder: str | None
    panel: str | None = None

    def extra(self) -> dict[str, str]:
        """``conn`` / ``holder`` / ``panel`` for the row's detail, when known."""
        pairs = (("conn", self.conn), ("holder", self.holder), ("panel", self.panel))
        return {k: v for k, v in pairs if v is not None}


class AuditLog:
    """Buffer audit events (from any thread) and write them in batches off the event loop."""

    def __init__(
        self,
        repo: Repo,
        clock: Clock,
        *,
        flush_interval_s: float = 1.0,
        coalesce_s: float = 2.0,
        max_drag_s: float = 15.0,
        max_batch: int = 500,
        max_queue: int = 10_000,
    ) -> None:
        self.repo = repo
        self.clock = clock
        self.flush_interval_s = flush_interval_s
        self.coalesce_s = coalesce_s
        self.max_drag_s = max_drag_s
        self.max_batch = max_batch
        self.max_queue = max_queue
        self._buffer: collections.deque[AuditRecord] = collections.deque()
        self._lock = threading.Lock()
        self._dropped = 0
        self._listeners: list[AuditListener] = []
        self._drags: dict[str, _Drag] = {}

    def add_listener(self, listener: AuditListener) -> None:
        """Called (on the event loop) with each written batch — feeds the admin live audit tail."""
        self._listeners.append(listener)

    @property
    def dropped(self) -> int:
        """Rows dropped because the buffer was full and not yet reported by an ``audit_dropped`` row."""
        return self._dropped

    def pending(self) -> int:
        """Rows waiting to be written (open drags are not counted until they close)."""
        return len(self._buffer)

    def open_drags(self) -> int:
        """Coalesced ``control_command`` rows still waiting for ``coalesce_s`` of quiet."""
        return len(self._drags)

    def record(
        self,
        action: str,
        *,
        actor_type: ActorType,
        actor_id: str | None = None,
        target: str | None = None,
        detail: Mapping[str, Any] | None = None,
        ip: str | None = None,
    ) -> None:
        """Queue one audit row. O(1), thread-safe, never blocks, never raises for a full buffer."""
        rec = AuditRecord(
            ts=self.clock.now(),
            actor_type=actor_type,
            action=_cut(action, MAX_FIELD),
            actor_id=_field(actor_id),
            target=_field(target),
            detail=json_safe(dict(detail or {})),
            ip=_field(ip),
        )
        with self._lock:
            self._append(rec)

    def record_command(
        self,
        *,
        actor_type: ActorType,
        actor_id: str | None,
        control_id: str,
        value: Any,
        ip: str | None = None,
        previous: Any = None,
        op: str | None = None,
        conn: str | None = None,
        holder: str | None = None,
        panel: str | None = None,
        warning: str | None = None,
    ) -> None:
        """A ``control_command`` row; level values are coalesced per control and source (module
        docstring).

        ``previous`` is the control's value before this command, ``op`` the command op, ``conn`` the
        live connection id, ``holder`` the panel holder (browser) it came from and ``panel`` the panel
        page a signed-in user sent it from. ``warning``: the command was sent, but not completely (a
        look that could not be stopped, a binding that failed); such a row is never coalesced."""
        source = _Source(actor_type, actor_id, ip, conn, holder, panel)
        if not isinstance(value, float) or warning:
            detail: dict[str, Any] = {"op": op, "from": previous, "value": value} | source.extra()
            if warning:
                detail["warning"] = warning
                with self._lock:  # an open drag of this control is older: keep the rows in order
                    drag = self._drags.pop(control_id, None)
                    if drag is not None:
                        self._append(drag.to_record())
            self.record(
                "control_command",
                actor_type=actor_type,
                actor_id=actor_id,
                target=control_id,
                detail=detail,
                ip=ip,
            )
            return
        now = self.clock.monotonic()
        with self._lock:
            drag = self._drags.get(control_id)
            if drag is not None and (drag.source != source or now - drag.started_at >= self.max_drag_s):
                self._append(self._drags.pop(control_id).to_record())
                drag = None
            if drag is None:
                self._drags[control_id] = _Drag(
                    control_id=control_id,
                    source=source,
                    op=op,
                    first=previous,
                    last=value,
                    count=1,
                    started=self.clock.now(),
                    started_at=now,
                    last_at=now,
                )
                return
            drag.last = value
            drag.count += 1
            drag.last_at = now

    async def run(self) -> None:
        """Writer loop; runs until cancelled. A batch already being written when it is cancelled is
        finished first (one insert), so no worker thread outlives the loop holding a connection."""
        while True:
            await self.clock.sleep(self.flush_interval_s)
            flush = asyncio.ensure_future(self.flush())
            try:
                await asyncio.shield(flush)
            except asyncio.CancelledError:
                await asyncio.gather(flush, return_exceptions=True)
                raise

    def _append(self, rec: AuditRecord) -> None:
        """Buffer one row (the caller holds the lock); count it as dropped when the buffer is full."""
        if len(self._buffer) >= self.max_queue:
            self._dropped += 1
            return
        self._buffer.append(rec)

    def _close_drags(self, *, everything: bool = False) -> None:
        """Queue the drags whose control has been quiet for ``coalesce_s`` or that are ``max_drag_s``
        old (or every open drag)."""
        now = self.clock.monotonic()
        with self._lock:
            done = [
                control_id
                for control_id, drag in self._drags.items()
                if everything
                or now - drag.last_at >= self.coalesce_s
                or now - drag.started_at >= self.max_drag_s
            ]
            for control_id in done:
                self._append(self._drags.pop(control_id).to_record())

    def _take_batch(self) -> list[AuditRecord]:
        with self._lock:
            batch = [self._buffer.popleft() for _ in range(min(self.max_batch, len(self._buffer)))]
            if self._dropped and len(self._buffer) < self.max_queue:
                batch.append(
                    AuditRecord(
                        ts=self.clock.now(),
                        actor_type=ActorType.SYSTEM,
                        action="audit_dropped",
                        detail={"count": self._dropped},
                    )
                )
                self._dropped = 0
        return batch

    async def flush(self) -> int:
        """Close the drags that went quiet, then write up to ``max_batch`` queued rows now; returns the
        number of rows written."""
        self._close_drags()
        batch = self._take_batch()
        if not batch:
            return 0
        written = await anyio.to_thread.run_sync(self._write, batch)
        if written:
            for listener in self._listeners:
                try:
                    listener(written)
                except Exception:
                    log.exception("audit listener failed")
        return len(written)

    async def drain(self, *, max_rounds: int = 1000) -> int:
        """Close every open drag and flush until the buffer is empty (shutdown); returns the number of
        rows written."""
        self._close_drags(everything=True)
        total = 0
        for _ in range(max_rounds):
            if not self._buffer and not self._dropped:
                break
            total += await self.flush()
        return total

    def _write(self, batch: list[AuditRecord]) -> list[AuditRecord]:
        """Worker thread: insert the batch; on failure retry row by row so one bad row is all we lose."""
        try:
            self.repo.insert_audit(batch)
            return batch
        except Exception:
            log.warning("audit batch of %d rows failed; retrying row by row", len(batch), exc_info=True)
        written: list[AuditRecord] = []
        for rec in batch:
            try:
                self.repo.insert_audit([rec])
                written.append(rec)
            except Exception:
                log.exception("audit row dropped: %s %s", rec.action, rec.target or "")
        return written
