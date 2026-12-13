"""Reconnect backoff schedules (AWS "Exponential Backoff and Jitter").

- **Full jitter** (``qlcplus.ws`` reconnects, 0.5 → 30 s): ``uniform(0, min(cap, base·factorⁿ))``.
- **Equal jitter** (the browser ``LiveSocket``, 0.5 → 10 s): ``t/2 + uniform(0, t/2)`` with
  ``t = min(cap, base·factorⁿ)``, so a delay never collapses to zero.

Pass an explicit ``random.Random`` to make a schedule deterministic in tests. This randomness only
spreads reconnects; it is not security-sensitive.
"""

from __future__ import annotations

import enum
import random
from collections.abc import Iterator

__all__ = ["Backoff", "Jitter", "equal_jitter", "full_jitter"]

_MAX_EXPONENT = 64  # base * factor**64 is far beyond any cap; avoids float overflow


class Jitter(enum.StrEnum):
    FULL = "full"
    EQUAL = "equal"
    NONE = "none"


def _ceiling(attempt: int, base: float, cap: float, factor: float) -> float:
    return min(cap, base * factor ** min(attempt, _MAX_EXPONENT))


def _validate(base: float, cap: float, factor: float) -> None:
    if base <= 0 or cap <= 0:
        raise ValueError("base and cap must be positive")
    if cap < base:
        raise ValueError("cap must be >= base")
    if factor < 1:
        raise ValueError("factor must be >= 1")


class Backoff:
    """A resettable backoff schedule: call :meth:`next` after each failure, :meth:`reset` on success."""

    def __init__(
        self,
        *,
        base: float = 0.5,
        cap: float = 30.0,
        factor: float = 2.0,
        jitter: Jitter | str = Jitter.FULL,
        rng: random.Random | None = None,
    ) -> None:
        _validate(base, cap, factor)
        self.base, self.cap, self.factor = float(base), float(cap), float(factor)
        self.jitter = Jitter(jitter)
        self._rng = rng if rng is not None else random.Random()  # noqa: S311 - jitter, not crypto
        self.attempt = 0

    def peek_ceiling(self) -> float:
        """Upper bound of the next delay (before jitter)."""
        return _ceiling(self.attempt, self.base, self.cap, self.factor)

    def next(self) -> float:
        """The delay before the next attempt, in seconds; advances the schedule."""
        ceiling = self.peek_ceiling()
        self.attempt += 1
        match self.jitter:
            case Jitter.FULL:
                return self._rng.uniform(0.0, ceiling)
            case Jitter.EQUAL:
                half = ceiling / 2.0
                return half + self._rng.uniform(0.0, half)
            case _:
                return ceiling

    def reset(self) -> None:
        self.attempt = 0

    def __iter__(self) -> Iterator[float]:
        while True:
            yield self.next()


def full_jitter(
    *, base: float = 0.5, cap: float = 30.0, factor: float = 2.0, rng: random.Random | None = None
) -> Iterator[float]:
    """Infinite iterator of full-jitter delays: ``uniform(0, min(cap, base·factorⁿ))``."""
    return iter(Backoff(base=base, cap=cap, factor=factor, jitter=Jitter.FULL, rng=rng))


def equal_jitter(
    *, base: float = 0.5, cap: float = 10.0, factor: float = 2.0, rng: random.Random | None = None
) -> Iterator[float]:
    """Infinite iterator of equal-jitter delays: ``t/2 + uniform(0, t/2)``, ``t = min(cap, base·factorⁿ)``."""
    return iter(Backoff(base=base, cap=cap, factor=factor, jitter=Jitter.EQUAL, rng=rng))
