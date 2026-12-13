"""AuditLog command coalescing and the 1 s batch writer (architecture §9.8)."""

from __future__ import annotations

import asyncio

from tests.core.support import wait_for

from automation_server.audit import MAX_FIELD, MAX_ITEMS, MAX_STRING, AuditLog, json_safe
from automation_server.clock import FakeClock
from automation_server.core.model import ActorType
from automation_server.db.repo import AuditRecord, Repo


def drag(
    audit: AuditLog,
    *values: float,
    actor: str = "main",
    previous: float = 0.62,
    ip: str = "10.0.0.9",
    conn: str | None = None,
    holder: str | None = None,
) -> None:
    for value in values:
        audit.record_command(
            actor_type=ActorType.PANEL,
            actor_id=actor,
            control_id="main.volume",
            value=value,
            previous=previous,
            op="set",
            ip=ip,
            conn=conn,
            holder=holder,
        )
        previous = value


async def test_a_fader_drag_becomes_one_row_after_two_quiet_seconds(
    repo: Repo, fake_clock: FakeClock
) -> None:
    audit = AuditLog(repo, fake_clock)
    drag(audit, 0.6, 0.55, 0.5)
    await fake_clock.advance(1.5)
    drag(audit, 0.45, 0.40, previous=0.5)
    assert await audit.flush() == 0 and audit.open_drags() == 1  # still moving
    await fake_clock.advance(1.9)
    assert await audit.flush() == 0
    await fake_clock.advance(0.1)
    assert await audit.flush() == 1
    [row] = repo.query_audit(limit=10)
    assert (row.action, row.actor_type, row.actor_id, row.target, row.ip) == (
        "control_command",
        "panel",
        "main",
        "main.volume",
        "10.0.0.9",
    )
    assert row.detail == {"op": "set", "from": 0.62, "value": 0.4, "count": 5}  # "0.62 → 0.40"
    assert audit.open_drags() == 0


async def test_another_actor_closes_the_open_drag(repo: Repo, fake_clock: FakeClock) -> None:
    audit = AuditLog(repo, fake_clock)
    drag(audit, 0.6, 0.5)
    drag(audit, 0.3, actor="lobby", previous=0.5)
    assert audit.pending() == 1 and audit.open_drags() == 1
    await audit.drain()  # shutdown closes every open drag
    rows = repo.query_audit(limit=10)
    assert sorted((r.actor_id, r.detail["value"], r.detail["count"]) for r in rows) == [
        ("lobby", 0.3, 1),
        ("main", 0.5, 2),
    ]


async def test_selects_and_mutes_are_recorded_at_once(repo: Repo, fake_clock: FakeClock) -> None:
    audit = AuditLog(repo, fake_clock)
    for value in ("full", "half", True, False):
        audit.record_command(
            actor_type=ActorType.USER, actor_id="ann", control_id="main.lights", value=value, op="select"
        )
    assert audit.pending() == 4 and audit.open_drags() == 0
    assert await audit.flush() == 4
    newest_first = [r.detail["value"] for r in repo.query_audit(limit=10)]
    assert newest_first == [False, True, "half", "full"]


async def test_the_writer_batches_every_second(repo: Repo, fake_clock: FakeClock) -> None:
    audit = AuditLog(repo, fake_clock)
    batches: list[list[AuditRecord]] = []
    audit.add_listener(batches.append)
    task = asyncio.create_task(audit.run())
    try:
        for i in range(3):
            audit.record("login_fail", actor_type=ActorType.USER, target=f"u{i}")
        drag(audit, 0.5)
        await fake_clock.advance(0.5)
        assert repo.query_audit(limit=10) == []
        await fake_clock.advance(0.5)  # one batch insert, off the loop
        await wait_for(lambda: len(batches) == 1)
        assert len(batches[0]) == 3 and len(repo.query_audit(limit=10)) == 3
        await fake_clock.advance(2.0)  # the drag has been quiet for 2 s by the next tick
        await wait_for(lambda: len(batches) == 2)
        assert [r.action for r in batches[1]] == ["control_command"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_closed_drags_count_against_the_bound(repo: Repo, fake_clock: FakeClock) -> None:
    audit = AuditLog(repo, fake_clock, max_queue=1)
    audit.record("login_fail", actor_type=ActorType.USER)
    drag(audit, 0.1)
    await audit.drain()
    actions = sorted(r.action for r in repo.query_audit(limit=10))
    assert actions == ["audit_dropped", "login_fail"]


async def test_each_kiosk_keeps_its_own_rows_and_ip(repo: Repo, fake_clock: FakeClock) -> None:
    """Several browsers share one panel slug: a different IP, connection or holder closes the drag, so
    an intruder's commands are never folded into (and attributed to) the legitimate kiosk's row."""
    audit = AuditLog(repo, fake_clock)
    for _ in range(4):  # the kiosk and an intruder alternate on the same panel
        drag(audit, 0.4, previous=0.4, ip="10.0.0.20", conn="c1", holder="h1")
        drag(audit, 0.75, previous=0.4, ip="10.0.9.99", conn="c7", holder="h9")
    await audit.drain()
    rows = repo.query_audit(limit=20)
    assert len(rows) == 8
    by_ip = {(r.ip, r.detail["value"], r.detail["conn"], r.detail["holder"]) for r in rows}
    assert by_ip == {("10.0.0.20", 0.4, "c1", "h1"), ("10.0.9.99", 0.75, "c7", "h9")}


async def test_a_drag_that_never_goes_quiet_is_written_after_max_drag_s(
    repo: Repo, fake_clock: FakeClock
) -> None:
    audit = AuditLog(repo, fake_clock, max_drag_s=10.0)
    for step in range(12):  # a nudge every second: never 2 s of quiet
        drag(audit, step / 20, previous=0.0)
        await fake_clock.advance(1.0)
        await audit.flush()
    rows = repo.query_audit(limit=10)
    assert [r.detail["count"] for r in rows] == [10]  # the first 10 s are on disk already
    assert audit.open_drags() == 1
    await audit.drain()
    assert [r.detail["count"] for r in repo.query_audit(limit=10)] == [2, 10]


def test_rows_are_bounded_in_size(repo: Repo, fake_clock: FakeClock) -> None:
    audit = AuditLog(repo, fake_clock)
    audit.record(
        "login_fail",
        actor_type=ActorType.USER,
        actor_id="u" * 100_000,
        target="t" * 5_000,
        ip="1" * 999,
        detail={"username": "x" * 1_000_000, "k" * 5000: list(range(10_000))},
    )
    rec = audit._buffer[0]  # the bound is what is under test
    assert rec.actor_id is not None and len(rec.actor_id) == MAX_FIELD and rec.actor_id.endswith("…")
    assert rec.target is not None and len(rec.target) == MAX_FIELD
    assert rec.ip is not None and len(rec.ip) == MAX_FIELD
    assert len(rec.detail["username"]) == MAX_STRING
    [(key, items)] = [(k, v) for k, v in rec.detail.items() if k != "username"]
    assert len(key) == MAX_STRING and len(items) == MAX_ITEMS
    assert json_safe({"n": float("nan"), "t": (1, 2)}) == {"n": None, "t": [1, 2]}
