"""Backoff schedules: full and equal jitter, caps, determinism, reset."""

from __future__ import annotations

import itertools
import random

import pytest

from automation_server.drivers.common.backoff import Backoff, Jitter, equal_jitter, full_jitter


def take(it, n):  # type: ignore[no-untyped-def]
    return list(itertools.islice(it, n))


def test_full_jitter_bounds_and_cap() -> None:
    delays = take(full_jitter(base=0.5, cap=30.0, rng=random.Random(1)), 40)
    for n, d in enumerate(delays):
        assert 0.0 <= d <= min(30.0, 0.5 * 2**n)
    assert max(delays) <= 30.0


def test_equal_jitter_never_below_half() -> None:
    delays = take(equal_jitter(base=0.5, cap=10.0, rng=random.Random(2)), 40)
    for n, d in enumerate(delays):
        ceiling = min(10.0, 0.5 * 2**n)
        assert ceiling / 2 <= d <= ceiling


def test_deterministic_with_seeded_rng() -> None:
    a = take(full_jitter(rng=random.Random(42)), 10)
    b = take(full_jitter(rng=random.Random(42)), 10)
    assert a == b


def test_reset_restarts_the_schedule() -> None:
    b = Backoff(base=1.0, cap=8.0, jitter=Jitter.NONE)
    assert [b.next() for _ in range(5)] == [1.0, 2.0, 4.0, 8.0, 8.0]
    b.reset()
    assert b.next() == 1.0
    assert b.attempt == 1


def test_huge_attempt_counts_do_not_overflow() -> None:
    b = Backoff(base=0.5, cap=30.0, jitter=Jitter.NONE)
    b.attempt = 10_000
    assert b.next() == 30.0


@pytest.mark.parametrize(("base", "cap", "factor"), [(0, 1, 2), (1, 0, 2), (2, 1, 2), (1, 2, 0.5)])
def test_invalid_parameters(base: float, cap: float, factor: float) -> None:
    with pytest.raises(ValueError):
        Backoff(base=base, cap=cap, factor=factor)
