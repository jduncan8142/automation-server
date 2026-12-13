"""FakeClock and the ISO helpers."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta, timezone

import anyio.to_thread
import pytest

from automation_server import clock as clock_module
from automation_server.clock import Clock, FakeClock, SystemClock, parse_iso, utc_iso


def test_both_clocks_satisfy_the_protocol() -> None:
    assert isinstance(SystemClock(), Clock)
    assert isinstance(FakeClock(), Clock)


async def test_fake_clock_wakes_sleepers_in_order() -> None:
    clock = FakeClock()
    woke: list[str] = []

    async def sleeper(name: str, delay: float) -> None:
        await clock.sleep(delay)
        woke.append(f"{name}@{clock.monotonic() - 1000:.1f}")

    tasks = [asyncio.create_task(sleeper("b", 2)), asyncio.create_task(sleeper("a", 1))]
    await asyncio.sleep(0)
    assert clock.sleepers == 2
    await clock.advance(1.5)
    assert woke == ["a@1.0"]
    await clock.advance(1.0)
    assert woke == ["a@1.0", "b@2.0"]
    await asyncio.gather(*tasks)
    assert clock.monotonic() == 1002.5


async def test_fake_clock_chained_sleeps_within_one_advance() -> None:
    clock = FakeClock()
    ticks: list[float] = []

    async def ticker() -> None:
        for _ in range(3):
            await clock.sleep(1)
            ticks.append(clock.monotonic())

    task = asyncio.create_task(ticker())
    await clock.advance(5)
    await task
    assert ticks == [1001.0, 1002.0, 1003.0]


async def test_wall_clock_moves_with_monotonic() -> None:
    clock = FakeClock(wall=1_000_000.0)
    await clock.advance(60)
    assert clock.time() == 1_000_060.0
    assert clock.now() == datetime.fromtimestamp(1_000_060, UTC)
    clock.set_wall(5.0)
    assert clock.time() == 5.0
    with pytest.raises(ValueError):
        await clock.advance(-1)


async def test_advance_can_wait_for_thread_hops() -> None:
    """A sleeper that reads the clock in a worker thread (like the session watchdog) sees each
    deadline it woke at and re-arms within the advance, however slow the thread is."""
    clock = FakeClock()
    seen: list[float] = []

    def read() -> float:
        now = clock.monotonic()
        time.sleep(0.02)  # a slow DB read: the result comes back after several loop rounds
        return now

    async def watchdog() -> None:
        while True:
            await clock.sleep(60)
            seen.append(await anyio.to_thread.run_sync(read) - 1000)

    task = asyncio.create_task(watchdog())
    await asyncio.sleep(0)
    await clock.advance(5 * 60, wait_threads=True)
    assert seen == [60, 120, 180, 240, 300]
    assert clock.sleepers == 1  # re-armed for minute 6, before the advance returned
    await clock.advance(60, wait_threads=True)
    assert seen[-1] == 360
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_advance_gives_up_on_a_stuck_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock_module, "THREAD_WAIT_S", 0.05)
    clock = FakeClock()
    hop = asyncio.create_task(anyio.to_thread.run_sync(time.sleep, 0.5))
    await asyncio.sleep(0.01)
    with pytest.raises(TimeoutError, match="worker thread"):
        await clock.advance(1, wait_threads=True)
    await hop


def test_iso_helpers_round_trip_and_sort() -> None:
    a = datetime(2026, 10, 18, 12, 0, 0, tzinfo=UTC)
    b = a + timedelta(microseconds=5)
    assert utc_iso(a) == "2026-10-18T12:00:00.000000Z"
    assert parse_iso(utc_iso(b)) == b
    assert utc_iso(a) < utc_iso(b)
    plus2 = datetime(2026, 10, 18, 14, 0, tzinfo=timezone(timedelta(hours=2)))
    assert utc_iso(plus2) == utc_iso(a)
    with pytest.raises(ValueError):
        utc_iso(datetime(2026, 1, 1))  # deliberately naive
