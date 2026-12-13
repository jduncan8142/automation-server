"""Latest-value coalescer: leading send, rate limit, latest wins, final value always delivered."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from automation_server.clock import FakeClock
from automation_server.drivers.common.coalesce import Coalescer


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_leading_send_is_immediate(fake_clock: FakeClock) -> None:
    sent: list[tuple[str, float]] = []
    c: Coalescer[str, float] = Coalescer(lambda k, v: sent.append((k, v)), interval=0.05, clock=fake_clock)
    c.submit("/fader", 0.1)
    await settle()
    assert sent == [("/fader", 0.1)]
    await c.aclose()


async def test_burst_is_coalesced_and_final_value_delivered(fake_clock: FakeClock) -> None:
    sent: list[float] = []
    c: Coalescer[str, float] = Coalescer(lambda k, v: sent.append(v), interval=0.05, clock=fake_clock)
    for i in range(1, 11):
        c.submit("/fader", i / 10)
    await settle()
    assert sent == [0.1]  # leading edge only
    await fake_clock.advance(0.05)
    assert sent == [0.1, 1.0]  # trailing edge carries the latest value, intermediates dropped
    await fake_clock.advance(1.0)
    assert sent == [0.1, 1.0]
    await c.aclose()


async def test_rate_limit_during_a_long_drag(fake_clock: FakeClock) -> None:
    sent: list[float] = []
    c: Coalescer[str, float] = Coalescer(lambda k, v: sent.append(v), interval=1 / 30, clock=fake_clock)
    moves = 300
    for i in range(moves):  # 300 moves over ~1.66 s, like the X32 lab
        c.submit("/fader", i / (moves - 1))
        await fake_clock.advance(1.66 / moves)
    await fake_clock.advance(0.1)
    assert sent[-1] == 1.0
    assert len(sent) <= 1.66 * 30 + 3
    assert len(sent) >= 30


async def test_keys_are_independent(fake_clock: FakeClock) -> None:
    sent: list[tuple[str, int]] = []
    c: Coalescer[str, int] = Coalescer(lambda k, v: sent.append((k, v)), interval=0.05, clock=fake_clock)
    c.submit("a", 1)
    c.submit("b", 1)
    c.submit("a", 2)
    await settle()
    assert sent == [("a", 1), ("b", 1)]
    await fake_clock.advance(0.05)
    assert sent == [("a", 1), ("b", 1), ("a", 2)]
    assert c.sends("a") == 2 and c.sends("b") == 1
    await c.aclose()


async def test_async_send_and_flush(fake_clock: FakeClock) -> None:
    sent: list[int] = []

    async def send(key: str, value: int) -> None:
        await asyncio.sleep(0)
        sent.append(value)

    c: Coalescer[str, int] = Coalescer(send, interval=10.0, clock=fake_clock)
    c.submit("k", 1)
    await settle()
    c.submit("k", 2)
    c.submit("k", 3)
    assert c.pending() == {"k": 3}
    await c.flush()  # skip the 10 s wait
    assert sent == [1, 3]
    assert c.pending() == {}
    await c.aclose()


async def test_aclose_delivers_pending_then_rejects(fake_clock: FakeClock) -> None:
    sent: list[int] = []
    c: Coalescer[str, int] = Coalescer(lambda k, v: sent.append(v), interval=5.0, clock=fake_clock)
    c.submit("k", 1)
    await settle()
    c.submit("k", 2)
    await c.aclose()
    assert sent == [1, 2]
    with pytest.raises(RuntimeError):
        c.submit("k", 3)


async def test_send_errors_do_not_stop_later_sends(fake_clock: FakeClock) -> None:
    sent: list[int] = []

    def send(key: str, value: int) -> None:
        if value == 1:
            raise OSError("network unreachable")
        sent.append(value)

    c: Coalescer[str, int] = Coalescer(send, interval=0.05, clock=fake_clock)
    c.submit("k", 1)
    await settle()
    c.submit("k", 2)
    await fake_clock.advance(0.05)
    assert sent == [2]
    await c.aclose()


async def test_real_clock_smoke() -> None:
    sent: list[int] = []
    c: Coalescer[str, int] = Coalescer(lambda k, v: sent.append(v), interval=0.01)
    for i in range(20):
        c.submit("k", i)
    await asyncio.sleep(0.05)
    assert sent[0] == 0 and sent[-1] == 19 and len(sent) <= 3
    await c.aclose()


def test_negative_interval_is_rejected() -> None:
    with pytest.raises(ValueError):
        Coalescer(lambda k, v: None, interval=-1)


class GatedSend:
    """An async send that blocks until released, recording overlap."""

    def __init__(self) -> None:
        self.sent: list[int] = []
        self.release = asyncio.Event()
        self.active = 0
        self.max_active = 0

    async def __call__(self, key: str, value: int) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await self.release.wait()
            self.sent.append(value)
        finally:
            self.active -= 1


async def test_flush_waits_for_an_in_flight_send_without_overlap(fake_clock: FakeClock) -> None:
    send = GatedSend()
    c: Coalescer[str, int] = Coalescer(send, interval=0.05, clock=fake_clock)
    c.submit("k", 1)  # leading send starts and blocks
    await settle()
    c.submit("k", 2)
    flushing = asyncio.create_task(c.flush("k"))
    await settle()
    assert not flushing.done() and send.active == 1
    send.release.set()
    await asyncio.wait_for(flushing, 1)
    assert send.sent == [1, 2] and send.max_active == 1
    await c.aclose()


async def test_submit_during_a_flush_never_overlaps(fake_clock: FakeClock) -> None:
    send = GatedSend()
    c: Coalescer[str, int] = Coalescer(send, interval=10.0, clock=fake_clock)
    c.submit("k", 1)
    await settle()
    c.submit("k", 2)
    send.release.set()
    await settle()  # 1 delivered; 2 waits for the 10 s interval
    send.release.clear()
    flushing = asyncio.create_task(c.flush("k"))
    await settle()  # flush skipped the wait: 2 is in flight (blocked)
    assert send.active == 1
    c.submit("k", 3)  # arrives while flush's send is in flight
    await settle()
    assert send.active == 1  # no second, overlapping send
    send.release.set()
    await asyncio.wait_for(flushing, 1)
    await fake_clock.advance(10.0)
    assert send.sent == [1, 2, 3] and send.max_active == 1
    await c.aclose()


async def test_flush_does_not_spin_while_a_send_is_slow() -> None:
    """Regression: flush used to busy-wait with sleep(0) for the whole duration of a send."""

    async def slow(key: str, value: int) -> None:
        await asyncio.sleep(0.25)

    c: Coalescer[str, int] = Coalescer(slow, interval=0.01)
    c.submit("k", 1)
    await asyncio.sleep(0)
    c.submit("k", 2)
    cpu = time.process_time()
    await c.flush("k")
    assert time.process_time() - cpu < 0.1  # ~0.5 s of waiting, nearly no CPU
    await c.aclose()


async def test_send_failures_are_logged_once_per_outage(
    fake_clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    healthy = False

    def send(key: str, value: int) -> None:
        if not healthy:
            raise OSError("unreachable")

    c: Coalescer[str, int] = Coalescer(send, interval=0.05, clock=fake_clock)
    with caplog.at_level(logging.DEBUG, logger="automation_server.drivers.common.coalesce"):
        for i in range(5):
            c.submit("k", i)
            await fake_clock.advance(0.06)
        healthy = True
        c.submit("k", 99)
        await fake_clock.advance(0.06)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and warnings[0].exc_info is not None
    assert any("work again" in r.getMessage() for r in caplog.records)
    await c.aclose()
