"""Time sources.

Everything that needs "now" takes a :class:`Clock` so tests can drive time with :class:`FakeClock`
instead of sleeping. Two kinds of time are kept apart on purpose:

- **monotonic** seconds for timeouts, throttles, coalescing and elevation expiry (never jumps);
- **wall** time (epoch seconds / aware UTC datetimes) for display, audit rows and DB timestamps.

DB timestamps are UTC ISO-8601 strings in one fixed format (:func:`utc_iso`) so that they also
sort and compare correctly as text inside SQLite.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

import anyio.to_thread

__all__ = ["Clock", "FakeClock", "SystemClock", "parse_iso", "utc_iso"]


@runtime_checkable
class Clock(Protocol):
    """A source of monotonic and wall-clock time, plus a matching ``sleep``."""

    def monotonic(self) -> float:
        """Seconds from an arbitrary origin; never goes backwards."""
        ...

    def time(self) -> float:
        """Wall-clock seconds since the Unix epoch."""
        ...

    def now(self) -> datetime:
        """Wall-clock time as an aware UTC datetime."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait ``seconds`` of *this clock's* monotonic time."""
        ...


class SystemClock:
    """The real clock."""

    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class FakeClock:
    """A manually advanced clock for tests.

    ``sleep()`` suspends until :meth:`advance` moves monotonic time past the deadline, so code
    under test that sleeps (timers, backoff, coalescers) can be stepped deterministically::

        clock = FakeClock()
        task = asyncio.create_task(thing_that_sleeps(clock))
        await clock.advance(2.0)      # wakes every sleeper due within the next 2 s
    """

    def __init__(self, *, wall: float = 1_790_000_000.0, monotonic: float = 1_000.0) -> None:
        self._wall = float(wall)
        self._mono = float(monotonic)
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._counter = itertools.count()

    def monotonic(self) -> float:
        return self._mono

    def time(self) -> float:
        return self._wall

    def now(self) -> datetime:
        return datetime.fromtimestamp(self._wall, UTC)

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self._mono + seconds, next(self._counter), fut))
        await fut

    @property
    def sleepers(self) -> int:
        """Number of tasks currently blocked in :meth:`sleep`."""
        return sum(1 for _, _, fut in self._sleepers if not fut.done())

    def set_wall(self, wall: float) -> None:
        """Jump the wall clock (monotonic time is unaffected), e.g. to simulate an NTP step."""
        self._wall = float(wall)

    async def advance(self, seconds: float = 0.0, *, wait_threads: bool = False) -> None:
        """Move both clocks forward and run every sleeper that became due, in deadline order.

        Sleepers are woken one deadline at a time with the clock set to that deadline, and the
        event loop is yielded to after each wake, so chains such as "sleep, act, sleep again"
        inside the advanced window all run.

        A yield is not enough when a woken task hops to a worker thread (``anyio.to_thread``) that
        reads the clock, as the session watchdog does: the thread could see a later time than the
        deadline it woke at, or the task could re-arm its sleep only after this call returned (so
        relative to the final time, and never due). With ``wait_threads=True`` every step also waits
        (real time, at most :data:`THREAD_WAIT_S`) until no task holds a thread from anyio's default
        limiter, so each such hop finishes, and its task sleeps again, before the clock moves on.
        """
        if seconds < 0:
            raise ValueError("cannot advance a clock backwards")
        settle = _settle_threads if wait_threads else _yield
        target = self._mono + seconds
        await settle()
        while self._sleepers and self._sleepers[0][0] <= target:
            deadline, _, fut = heapq.heappop(self._sleepers)
            if fut.done():
                continue
            self._wall += deadline - self._mono
            self._mono = deadline
            fut.set_result(None)
            await settle()
        self._wall += target - self._mono
        self._mono = target
        await settle()


THREAD_WAIT_S = 5.0
"""Longest (real) time ``FakeClock.advance(wait_threads=True)`` waits for worker threads per step."""


async def _settle_threads() -> None:
    """Yield until no task is waiting on a worker thread of anyio's default limiter.

    Idle is only trusted when it holds across a further round of yields: a task resumed from one hop
    may pass a checkpoint before it takes the limiter for the next."""
    limiter = anyio.to_thread.current_default_thread_limiter()
    give_up = time.monotonic() + THREAD_WAIT_S
    idle_once = False
    while True:
        await _yield()
        if limiter.borrowed_tokens == 0:
            if idle_once:
                return
            idle_once = True
            continue
        idle_once = False
        if time.monotonic() > give_up:
            raise TimeoutError(
                f"FakeClock.advance(wait_threads=True): {limiter.borrowed_tokens} worker thread(s) "
                f"still busy after {THREAD_WAIT_S} s"
            )
        await asyncio.sleep(0.001)  # real time: let the thread finish and post its result


async def _yield(rounds: int = 3) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


_ISO_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"


def utc_iso(dt: datetime) -> str:
    """Format an aware datetime as fixed-width UTC ISO-8601 (``2026-10-18T12:00:00.000000Z``)."""
    if dt.tzinfo is None:
        raise ValueError("naive datetimes are not allowed; use an aware UTC datetime")
    return dt.astimezone(UTC).strftime(_ISO_FMT)


def parse_iso(value: str) -> datetime:
    """Parse a timestamp written by :func:`utc_iso` (or any ISO-8601 string with an offset)."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)
