"""AuditLog: thread-safe buffering, bounded memory, JSON-safe details, drain, per-row retry."""

from __future__ import annotations

import json
import threading

from automation_server.audit import AuditLog, json_safe
from automation_server.clock import FakeClock
from automation_server.core.model import ActorType
from automation_server.db.repo import Repo


def test_json_safe() -> None:
    value = json_safe({"a": float("nan"), "b": [float("inf"), 1.5, {2}], "c": object(), 1: None})
    json.dumps(value, allow_nan=False)  # never raises
    assert value["a"] is None and value["b"][0] is None and value["b"][1] == 1.5 and value["b"][2] == [2]
    assert isinstance(value["c"], str) and value["1"] is None


async def test_record_from_many_threads_and_drain(repo: Repo, fake_clock: FakeClock) -> None:
    audit = AuditLog(repo, fake_clock, max_batch=50)

    def burst() -> None:
        for i in range(100):
            audit.record("login_fail", actor_type=ActorType.USER, target=f"u{i}", detail={"n": i})

    threads = [threading.Thread(target=burst) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert audit.pending() == 600
    assert await audit.drain() == 600  # loops past max_batch until empty
    assert len(repo.query_audit(limit=1000)) == 600


async def test_buffer_is_bounded_and_drops_are_reported(repo: Repo, fake_clock: FakeClock) -> None:
    audit = AuditLog(repo, fake_clock, max_queue=10)
    for i in range(25):
        audit.record("pair_fail", actor_type=ActorType.PANEL, detail={"i": i})
    assert audit.pending() == 10 and audit.dropped == 15
    await audit.drain()
    rows = repo.query_audit(limit=100)
    assert len(rows) == 11
    summary = [r for r in rows if r.action == "audit_dropped"]
    assert len(summary) == 1 and summary[0].detail == {"count": 15}
    assert audit.dropped == 0


async def test_one_bad_row_does_not_cost_the_batch(repo: Repo, fake_clock: FakeClock) -> None:
    written: list[int] = []
    audit = AuditLog(repo, fake_clock)
    audit.add_listener(lambda batch: written.append(len(batch)))
    audit.record("config_changed", actor_type=ActorType.USER, detail={"level": float("nan")})
    audit.record("config_changed", actor_type=ActorType.SYSTEM)
    audit.record("bogus", actor_type="nobody")  # type: ignore[arg-type]  # fails at insert time
    assert await audit.flush() == 2
    assert written == [2]
    rows = repo.query_audit(limit=10)
    assert len(rows) == 2 and rows[-1].detail == {"level": None}
