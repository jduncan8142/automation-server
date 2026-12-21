"""Schedules: run a command at a date and time, once or on chosen weekdays (v1.1, OD 13).

A **schedule** selects a look (any ``scene_group`` option: a lighting look, a Shelly plug's On/Off) or
sets a ``mute`` control at a wall-clock time in the **site time zone** (:func:`site_zone`: the
server's own zone, the same one every admin page shows times in). It is either

- ``once``: on one date (``on_date``), or
- ``weekly``: on chosen weekdays (``days``, 0 = Monday), optionally only between ``start_date`` and
  ``end_date`` (inclusive; e.g. Christmas-tree lights from Dec 1 to Jan 6).

**Exactly once, restart-safe.** Each schedule stores ``handled_until`` (UTC): every occurrence at or
before it is done. Creating or editing a schedule sets it to "now", so past times never fire. The
:class:`Scheduler` wakes for the next occurrence (and at least every :data:`MAX_SLEEP_S`, so wall
clock steps are noticed), runs every occurrence that is due and not handled, then moves
``handled_until`` to it and stores the outcome (``ok``, ``warning``, ``failed`` or ``missed``).

**Late and missed runs.** An occurrence runs if it is noticed within :data:`GRACE_S` of its time (a
restart at 8:59 for a 9:00 look still runs). One noticed later (the server was off) is recorded as
``missed`` and not run: a look hours late is worse than none. A command refused because a device is
offline or the control is busy is retried every :data:`RETRY_S` until the grace period ends.

**DST.** Times are wall-clock times: 09:00 stays 09:00 across a change. A time that does not exist on
the spring-forward day (02:30) runs at the equivalent instant (03:30); one that happens twice on the
fall-back day runs once, at the first.

Commands run as a system actor labelled ``schedule:<id>`` (the audit ``actor_id``), with full access,
through :meth:`ControlService.command` like every other command (clean look transitions, audit row,
live state). Each run also records a ``schedule_run`` audit row.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio

from automation_server.core.controls import Actor, ActorKind, CommandOp
from automation_server.core.model import ActorType, ControlKind

if TYPE_CHECKING:
    from automation_server.audit import AuditLog
    from automation_server.clock import Clock
    from automation_server.core.controls import CommandResult, ControlService
    from automation_server.core.model import Control
    from automation_server.db.repo import Repo

__all__ = [
    "DAY_NAMES",
    "GRACE_S",
    "MAX_SLEEP_S",
    "RETRY_S",
    "Repeat",
    "RunStatus",
    "Schedule",
    "ScheduleAction",
    "Scheduler",
    "action_label",
    "actions_for",
    "describe_when",
    "latest_occurrence",
    "next_occurrence",
    "site_zone",
    "zone_name",
]

log = logging.getLogger(__name__)

Repeat = Literal["once", "weekly"]
RunStatus = Literal["ok", "warning", "failed", "missed"]

GRACE_S: Final = 300.0
"""An occurrence noticed later than this after its time is ``missed`` (not run)."""
RETRY_S: Final = 20.0
"""Retry interval for a command refused as ``unavailable`` (device offline, control busy)."""
MAX_SLEEP_S: Final = 30.0
"""The scheduler re-checks at least this often (wall clock steps, NTP corrections)."""
_RETRY_CODES: Final = frozenset({"unavailable"})
DAY_NAMES: Final = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_SCHEDULABLE: Final = frozenset({ControlKind.SCENE_GROUP, ControlKind.MUTE})
_MAX_SEARCH_DAYS: Final = 8


# --------------------------------------------------------------------------- time zone
def site_zone() -> tzinfo:
    """The server's IANA time zone (``TZ``, else ``/etc/localtime``), so DST is handled; UTC if it
    cannot be determined."""
    name = os.environ.get("TZ", "").lstrip(":")
    if name:
        with contextlib.suppress(ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(name)
    localtime = Path("/etc/localtime")
    with contextlib.suppress(OSError):
        target = str(localtime.resolve())
        if "zoneinfo/" in target:
            with contextlib.suppress(ZoneInfoNotFoundError, ValueError):
                return ZoneInfo(target.split("zoneinfo/", 1)[1])
    with contextlib.suppress(OSError):
        timezone_file = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if timezone_file:
            with contextlib.suppress(ZoneInfoNotFoundError, ValueError):
                return ZoneInfo(timezone_file)
    return UTC


def zone_name(zone: tzinfo) -> str:
    """``America/Chicago`` (or ``UTC``)."""
    return getattr(zone, "key", None) or str(zone)


# --------------------------------------------------------------------------- model
@dataclass(frozen=True, slots=True)
class Schedule:
    """One schedule row (``db.repo`` builds these; see the module docstring)."""

    id: int
    name: str
    enabled: bool
    control_id: str
    value: str | bool
    repeat: Repeat
    at_time: time
    on_date: date | None = None
    days: frozenset[int] = frozenset()
    start_date: date | None = None
    end_date: date | None = None
    handled_until: datetime = datetime(1970, 1, 1, tzinfo=UTC)
    last_run_at: datetime | None = None
    last_status: RunStatus | None = None
    last_message: str | None = None
    created_by: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def runs_on(self, day: date) -> bool:
        if self.repeat == "once":
            return day == self.on_date
        if self.start_date is not None and day < self.start_date:
            return False
        if self.end_date is not None and day > self.end_date:
            return False
        return day.weekday() in self.days


def _at(day: date, at: time, zone: tzinfo) -> datetime:
    """``day`` at wall time ``at`` in ``zone`` as aware UTC (a nonexistent time moves forward)."""
    local = datetime.combine(day, at, tzinfo=zone)
    return local.astimezone(UTC).astimezone(zone).astimezone(UTC)


def next_occurrence(schedule: Schedule, after: datetime, zone: tzinfo) -> datetime | None:
    """The first occurrence strictly after ``after`` (aware), or None (a past one-off, an ended
    range). Ignores ``enabled``."""
    if schedule.repeat == "once":
        if schedule.on_date is None:
            return None
        at = _at(schedule.on_date, schedule.at_time, zone)
        return at if at > after else None
    if not schedule.days:
        return None
    day = after.astimezone(zone).date()
    if schedule.start_date is not None and day < schedule.start_date:
        day = schedule.start_date
    for _ in range(_MAX_SEARCH_DAYS):
        if schedule.end_date is not None and day > schedule.end_date:
            return None
        if schedule.runs_on(day):
            at = _at(day, schedule.at_time, zone)
            if at > after:
                return at
        day += timedelta(days=1)
    return None


def latest_occurrence(schedule: Schedule, now: datetime, zone: tzinfo) -> datetime | None:
    """The last occurrence at or before ``now`` (aware), looking back at most a week."""
    if schedule.repeat == "once":
        if schedule.on_date is None:
            return None
        at = _at(schedule.on_date, schedule.at_time, zone)
        return at if at <= now else None
    day = now.astimezone(zone).date()
    for _ in range(_MAX_SEARCH_DAYS):
        if schedule.runs_on(day):
            at = _at(day, schedule.at_time, zone)
            if at <= now:
                return at
        day -= timedelta(days=1)
    return None


def describe_when(schedule: Schedule) -> str:
    """``Sun 08:30`` / ``Mon, Wed 18:00 · Dec 01 2026 – Jan 06 2027`` / ``Every day 17:00 · until Jan 06
    2027`` / ``Thu 24 Dec 2026 17:00``."""
    at = schedule.at_time.strftime("%H:%M")
    if schedule.repeat == "once":
        return f"{schedule.on_date:%a %d %b %Y} {at}" if schedule.on_date else f"(no date) {at}"
    days = sorted(schedule.days)
    if days == list(range(7)):
        which = "Every day"
    elif days == list(range(5)):
        which = "Weekdays"
    elif days == [5, 6]:
        which = "Weekends"
    else:
        which = ", ".join(DAY_NAMES[d] for d in days) or "No days"
    text = f"{which} {at}"
    start, end = schedule.start_date, schedule.end_date
    if start and end:
        text += f" · {start:%b %d %Y} – {end:%b %d %Y}"
    elif start:
        text += f" · from {start:%b %d %Y}"
    elif end:
        text += f" · until {end:%b %d %Y}"
    return text


# --------------------------------------------------------------------------- actions
@dataclass(frozen=True, slots=True)
class ScheduleAction:
    """One thing a schedule can do: a control and a value (a look key, or a mute state)."""

    control_id: str
    value: str | bool
    label: str

    @property
    def key(self) -> str:
        """The form value: ``<control id>=<option key>`` or ``<control id>=mute:on|off``."""
        if isinstance(self.value, bool):
            return f"{self.control_id}=mute:{'on' if self.value else 'off'}"
        return f"{self.control_id}={self.value}"


def actions_for(controls: Iterable[Control]) -> list[ScheduleAction]:
    """Every schedulable action of the site, in control order: each scene group option, mute on/off."""
    actions: list[ScheduleAction] = []
    for control in controls:
        if control.kind is ControlKind.SCENE_GROUP:
            actions.extend(
                ScheduleAction(control.id, o.key, f"{control.label}: {o.label}") for o in control.options
            )
        elif control.kind is ControlKind.MUTE:
            actions.append(ScheduleAction(control.id, True, f"{control.label}: Mute"))
            actions.append(ScheduleAction(control.id, False, f"{control.label}: Unmute"))
    return actions


def parse_action_key(key: str) -> tuple[str, str | bool] | None:
    """The inverse of :attr:`ScheduleAction.key` (None for a malformed key)."""
    control_id, sep, raw = key.partition("=")
    if not sep or not control_id or not raw:
        return None
    if raw in ("mute:on", "mute:off"):
        return control_id, raw == "mute:on"
    return control_id, raw


def action_label(controls: Mapping[str, Control], control_id: str, value: str | bool) -> str | None:
    """``Lights: Worship``, or None when the control or look no longer exists (needs setup)."""
    control = controls.get(control_id)
    if control is None or control.kind not in _SCHEDULABLE:
        return None
    if control.kind is ControlKind.MUTE:
        return f"{control.label}: {'Mute' if value else 'Unmute'}" if isinstance(value, bool) else None
    option = control.option(value) if isinstance(value, str) else None
    return None if option is None else f"{control.label}: {option.label}"


# --------------------------------------------------------------------------- scheduler
@dataclass(slots=True)
class _Pending:
    """An occurrence whose command was refused as unavailable: retried until its grace ends."""

    occurrence: datetime
    retry_at: float
    message: str


class Scheduler:
    """Runs due schedules (module docstring). One per app; started by the lifespan."""

    def __init__(
        self,
        repo: Repo,
        controls: ControlService,
        audit: AuditLog,
        clock: Clock,
        *,
        zone: tzinfo | None = None,
        zone_fn: Callable[[], tzinfo] = site_zone,
    ) -> None:
        self.repo = repo
        self.controls = controls
        self.audit = audit
        self.clock = clock
        self._zone = zone
        self._zone_fn = zone_fn
        self._schedules: list[Schedule] = []
        self._pending: dict[int, _Pending] = {}
        self._changed = asyncio.Event()
        self._loaded = False

    @property
    def zone(self) -> tzinfo:
        return self._zone if self._zone is not None else self._zone_fn()

    @property
    def schedules(self) -> Sequence[Schedule]:
        return tuple(self._schedules)

    def next_run(self, schedule: Schedule) -> datetime | None:
        """When ``schedule`` runs next (None when disabled or finished)."""
        if not schedule.enabled:
            return None
        return next_occurrence(schedule, max(schedule.handled_until, self.clock.now()), self.zone)

    async def reload(self) -> None:
        """Re-read the schedules (after an admin edit) and wake the loop."""
        rows = await anyio.to_thread.run_sync(self.repo.list_schedules)
        known = {s.id for s in rows}
        self._pending = {k: v for k, v in self._pending.items() if k in known}
        self._schedules = rows
        self._loaded = True
        self._changed.set()

    async def run(self) -> None:
        """The background loop (``Background.spawn``)."""
        if not self._loaded:
            await self.reload()
        while True:
            self._changed.clear()
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler pass failed")
            await self._wait(self._delay())

    def _delay(self) -> float:
        now = self.clock.now()
        delay = MAX_SLEEP_S
        for schedule in self._schedules:
            upcoming = self.next_run(schedule)
            if upcoming is not None:
                delay = min(delay, (upcoming - now).total_seconds())
        mono = self.clock.monotonic()
        for pending in self._pending.values():
            delay = min(delay, pending.retry_at - mono)
        return max(0.05, delay)

    async def _wait(self, seconds: float) -> None:
        sleeper = asyncio.ensure_future(self.clock.sleep(seconds))
        changed = asyncio.ensure_future(self._changed.wait())
        try:
            await asyncio.wait({sleeper, changed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeper, changed):
                task.cancel()
            await asyncio.gather(sleeper, changed, return_exceptions=True)

    async def tick(self) -> list[tuple[int, RunStatus]]:
        """Run everything that is due now; returns ``(schedule id, outcome)`` of each handled
        occurrence (tests call this directly)."""
        now = self.clock.now()
        zone = self.zone
        due: list[tuple[datetime, Schedule]] = []
        for schedule in self._schedules:
            if not schedule.enabled:
                continue
            occurrence = latest_occurrence(schedule, now, zone)
            if occurrence is not None and occurrence > schedule.handled_until:
                due.append((occurrence, schedule))
        outcomes: list[tuple[int, RunStatus]] = []
        for occurrence, schedule in sorted(due, key=lambda item: (item[0], item[1].id)):
            outcome = await self._handle(schedule, occurrence, now)
            if outcome is not None:
                outcomes.append((schedule.id, outcome))
        return outcomes

    async def run_now(self, schedule_id: int, *, actor: Any) -> CommandResult | None:
        """Admin "Run now": send the schedule's command as ``actor`` (does not move ``handled_until``)."""
        schedule = next((s for s in self._schedules if s.id == schedule_id), None)
        if schedule is None:
            return None
        return await self._command(schedule, actor)

    async def _command(self, schedule: Schedule, actor: Any) -> CommandResult:
        control = self.controls.site.control(schedule.control_id)
        op = CommandOp.SET if control is not None and control.kind is ControlKind.MUTE else CommandOp.SELECT
        return await self.controls.command(actor, schedule.control_id, op, schedule.value)

    async def _handle(self, schedule: Schedule, occurrence: datetime, now: datetime) -> RunStatus | None:
        late = (now - occurrence).total_seconds()
        pending = self._pending.get(schedule.id)
        if pending is not None and pending.occurrence != occurrence:
            pending = None
            self._pending.pop(schedule.id, None)
        if late > GRACE_S:
            self._pending.pop(schedule.id, None)
            if pending is not None:
                return await self._finish(schedule, occurrence, "failed", pending.message, ran=True)
            message = f"Missed: noticed {round(late / 60)} min late (was the server off?)"
            return await self._finish(schedule, occurrence, "missed", message, ran=False)
        if pending is not None and self.clock.monotonic() < pending.retry_at:
            return None
        actor = Actor(ActorKind.SYSTEM, label=f"schedule:{schedule.id}")
        result = await self._command(schedule, actor)
        if result.ok:
            self._pending.pop(schedule.id, None)
            status: RunStatus = "warning" if result.error and not result.noop else "ok"
            message = result.error if status == "warning" else ("Already on" if result.noop else None)
            return await self._finish(schedule, occurrence, status, message, ran=True)
        if result.code in _RETRY_CODES:
            message = result.error or "Unavailable"
            self._pending[schedule.id] = _Pending(occurrence, self.clock.monotonic() + RETRY_S, message)
            log.info("schedule %s: %s; retrying in %.0f s", schedule.id, message, RETRY_S)
            return None
        self._pending.pop(schedule.id, None)
        return await self._finish(schedule, occurrence, "failed", result.error or "Failed", ran=True)

    async def _finish(
        self, schedule: Schedule, occurrence: datetime, status: RunStatus, message: str | None, *, ran: bool
    ) -> RunStatus:
        now = self.clock.now()
        record = partial(
            self.repo.record_schedule_run,
            schedule.id,
            handled_until=occurrence,
            status=status,
            message=message,
            ran_at=now if ran else None,
        )
        write = asyncio.ensure_future(anyio.to_thread.run_sync(record))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:  # shutdown: finish the write before the database closes
            await asyncio.gather(write, return_exceptions=True)
            raise
        updated = replace(
            schedule,
            handled_until=occurrence,
            last_status=status,
            last_message=message,
            last_run_at=now if ran else schedule.last_run_at,
        )
        self._schedules = [updated if s.id == schedule.id else s for s in self._schedules]
        self.audit.record(
            "schedule_run",
            actor_type=ActorType.SYSTEM,
            actor_id=f"schedule:{schedule.id}",
            target=schedule.control_id,
            detail={
                "schedule": schedule.name,
                "status": status,
                "value": schedule.value,
                "due": occurrence.isoformat(),
                "message": message,
            },
        )
        level = logging.WARNING if status in ("failed", "missed") else logging.INFO
        log.log(
            level,
            "schedule %s (%s): %s%s",
            schedule.id,
            schedule.name,
            status,
            f": {message}" if message else "",
        )
        return status
