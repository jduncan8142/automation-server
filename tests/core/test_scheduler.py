"""``Scheduler``: runs due occurrences exactly once, persists ``handled_until``, skips past times on
create, records missed runs, retries an unavailable device within the grace period, and sends the
command through the real ``ControlService`` as ``schedule:<id>``."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from tests.core.support import HarnessFactory

from automation_server.audit import AuditLog
from automation_server.clock import FakeClock
from automation_server.core.controls import ActorKind, CommandResult
from automation_server.core.model import Control, ControlKind, Option, SiteConfig
from automation_server.core.schedules import GRACE_S, RETRY_S, Scheduler
from automation_server.db.repo import Repo, ScheduleFields

CHI = ZoneInfo("America/Chicago")


def wall(y: int, m: int, d: int, hh: int, mm: int = 0, ss: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=CHI).timestamp()


@dataclass
class FakeControls:
    results: list[CommandResult] = field(default_factory=list)
    calls: list[tuple[Any, str, str, Any]] = field(default_factory=list)
    site: SiteConfig = field(
        default_factory=lambda: SiteConfig(
            controls=(
                Control(
                    id="decor.tree",
                    kind=ControlKind.SCENE_GROUP,
                    label="Tree",
                    options=(Option(key="on", label="On"), Option(key="off", label="Off")),
                ),
                Control(id="room.mute", kind=ControlKind.MUTE, label="Speakers"),
            )
        )
    )

    async def command(self, actor: Any, control_id: str, op: Any, value: Any = None) -> CommandResult:
        self.calls.append((actor, control_id, str(op), value))
        return self.results.pop(0) if self.results else CommandResult(ok=True, applied=value)


def tree_weekly(**kw: Any) -> ScheduleFields:
    base: dict[str, Any] = {
        "name": "Tree on",
        "enabled": True,
        "control_id": "decor.tree",
        "value": "on",
        "repeat": "weekly",
        "at_time": time(17, 0),
        "days": frozenset(range(7)),
    }
    return ScheduleFields(**(base | kw))


async def make(repo: Repo, clock: FakeClock, controls: FakeControls) -> Scheduler:
    scheduler = Scheduler(repo, controls, AuditLog(repo, clock), clock, zone=CHI)  # type: ignore[arg-type]
    await scheduler.reload()
    return scheduler


async def test_runs_once_when_due_and_persists(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 16, 0))
    created = repo.create_schedule(tree_weekly())
    controls = FakeControls()
    scheduler = await make(repo, fake_clock, controls)
    assert await scheduler.tick() == []
    assert scheduler.next_run(scheduler.schedules[0]) == datetime(2026, 12, 21, 17, tzinfo=CHI)
    fake_clock.set_wall(wall(2026, 12, 21, 17, 0, 1))
    assert await scheduler.tick() == [(created.id, "ok")]
    assert await scheduler.tick() == []  # never twice
    (actor, control_id, op, value) = controls.calls[0]
    assert actor.kind is ActorKind.SYSTEM and actor.audit_id == f"schedule:{created.id}"
    assert (control_id, op, value) == ("decor.tree", "select", "on")
    stored = repo.get_schedule(created.id)
    assert stored is not None and stored.last_status == "ok"
    assert stored.handled_until == datetime(2026, 12, 21, 17, tzinfo=CHI)
    # a restart re-reads the row: still not run again
    again = await make(repo, fake_clock, controls)
    assert await again.tick() == [] and len(controls.calls) == 1


async def test_past_times_never_fire_on_create(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 17, 2))  # 2 min after today's time
    repo.create_schedule(tree_weekly())
    controls = FakeControls()
    scheduler = await make(repo, fake_clock, controls)
    assert await scheduler.tick() == [] and controls.calls == []


async def test_missed_after_downtime(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 16, 0))
    created = repo.create_schedule(tree_weekly())
    controls = FakeControls()
    fake_clock.set_wall(wall(2026, 12, 21, 17, 0) + GRACE_S + 60)  # "server was off"
    scheduler = await make(repo, fake_clock, controls)
    assert await scheduler.tick() == [(created.id, "missed")]
    assert controls.calls == []
    stored = repo.get_schedule(created.id)
    assert stored is not None and stored.last_status == "missed" and stored.last_run_at is None


async def test_unavailable_is_retried_within_grace(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 16, 0))
    created = repo.create_schedule(tree_weekly())
    offline = CommandResult(ok=False, error="Tree offline", code="unavailable")
    controls = FakeControls(results=[offline, offline])
    scheduler = await make(repo, fake_clock, controls)
    fake_clock.set_wall(wall(2026, 12, 21, 17, 0, 1))
    assert await scheduler.tick() == []  # refused: pending
    assert await scheduler.tick() == [] and len(controls.calls) == 1  # waits RETRY_S
    await fake_clock.advance(RETRY_S)
    assert await scheduler.tick() == [] and len(controls.calls) == 2
    await fake_clock.advance(RETRY_S)
    assert await scheduler.tick() == [(created.id, "ok")] and len(controls.calls) == 3


async def test_unavailable_past_grace_is_failed(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 16, 0))
    created = repo.create_schedule(tree_weekly())
    controls = FakeControls(results=[CommandResult(ok=False, error="Tree offline", code="unavailable")] * 99)
    scheduler = await make(repo, fake_clock, controls)
    fake_clock.set_wall(wall(2026, 12, 21, 17, 0, 1))
    await scheduler.tick()
    await fake_clock.advance(GRACE_S + 1)
    assert await scheduler.tick() == [(created.id, "failed")]
    stored = repo.get_schedule(created.id)
    assert stored is not None and stored.last_message == "Tree offline"


async def test_disabled_and_one_off(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 24, 12, 0))
    off = repo.create_schedule(tree_weekly(enabled=False))
    eve = repo.create_schedule(
        tree_weekly(name="Eve", repeat="once", days=frozenset(), on_date=date(2026, 12, 24), value="off")
    )
    controls = FakeControls()
    scheduler = await make(repo, fake_clock, controls)
    by_id = {s.id: s for s in scheduler.schedules}
    assert scheduler.next_run(by_id[off.id]) is None
    fake_clock.set_wall(wall(2026, 12, 24, 17, 0, 5))
    assert await scheduler.tick() == [(eve.id, "ok")]
    assert scheduler.next_run(next(s for s in scheduler.schedules if s.id == eve.id)) is None


async def test_mute_uses_set(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 16, 0))
    repo.create_schedule(tree_weekly(control_id="room.mute", value=True))
    controls = FakeControls()
    scheduler = await make(repo, fake_clock, controls)
    fake_clock.set_wall(wall(2026, 12, 21, 17, 0, 1))
    await scheduler.tick()
    assert controls.calls[0][2:] == ("set", True)


async def test_editing_rearms_from_now(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 16, 0))
    created = repo.create_schedule(tree_weekly())
    controls = FakeControls()
    scheduler = await make(repo, fake_clock, controls)
    fake_clock.set_wall(wall(2026, 12, 21, 17, 3))
    repo.update_schedule(created.id, tree_weekly(at_time=time(17, 1)))  # moved into the past
    await scheduler.reload()
    assert await scheduler.tick() == [] and controls.calls == []


async def test_run_loop_wakes_for_the_occurrence(repo: Repo, fake_clock: FakeClock) -> None:
    fake_clock.set_wall(wall(2026, 12, 21, 16, 59, 50))
    repo.create_schedule(tree_weekly())
    controls = FakeControls()
    scheduler = await make(repo, fake_clock, controls)
    task = asyncio.create_task(scheduler.run())
    try:
        await fake_clock.advance(5)
        assert controls.calls == []
        await fake_clock.advance(10)
        assert len(controls.calls) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_real_control_service(make_harness: HarnessFactory, repo: Repo, fake_clock: FakeClock) -> None:
    """Through the real command path: the look is selected and audited as ``schedule:<id>``."""
    h = await make_harness()
    control = next(c for c in h.svc.site.controls if c.kind is ControlKind.SCENE_GROUP)
    look = control.options[-1].key
    fake_clock.set_wall(wall(2026, 12, 21, 16, 0))
    created = repo.create_schedule(tree_weekly(control_id=control.id, value=look))
    scheduler = Scheduler(repo, h.svc, h.audit, fake_clock, zone=CHI)
    await scheduler.reload()
    await h.settle()
    fake_clock.set_wall(wall(2026, 12, 21, 17, 0, 1))
    assert await scheduler.tick() == [(created.id, "ok")]
    await h.audit.drain()
    rows = repo.query_audit(action="control_command")
    assert any(r.actor_id == f"schedule:{created.id}" and r.target == control.id for r in rows)
    assert any(r.action == "schedule_run" for r in repo.query_audit(action="schedule_run"))
