"""Per-key latest-value coalescer for level writes (architecture §5.1, §7.4).

For each key (normally a device address):

- the first value after a quiet period is sent at once (**leading** edge);
- while values keep arriving, at most one send per ``interval`` goes out, always carrying the
  **latest** value (older pending values are dropped);
- the final value is **always** delivered (**trailing** edge), even if it arrived just after a send.

**Sends for one key never overlap.** Every send for a key happens in that key's single drain task;
:meth:`Coalescer.submit` only records the value (and starts the task when none is running), and
:meth:`Coalescer.flush` only asks the task to skip its interval wait and then *awaits* it — it never
sends itself and never busy-waits. A slow ``send`` simply stretches the spacing; keys are independent.
The X32 lab sent 47 packets for 300 slider moves with the final value delivered (X32 research §7.3).

**Errors.** ``send`` runs in the background, so its exceptions cannot reach the caller of
:meth:`submit`. They are logged once per outage (a warning with the traceback on the first failure,
then debug lines until a send succeeds again) and never stop later sends. Consequently a driver must
check availability **synchronously, before** ``submit()`` and raise ``DeviceUnavailable`` itself
(e.g. "socket not connected"), so ``ControlService`` can ack the command as failed (§7.3 step 4).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import Any, Final, cast

from automation_server.clock import Clock, SystemClock

__all__ = ["Coalescer"]

log = logging.getLogger(__name__)

SendFn = Callable[[Any, Any], Awaitable[None] | None]


class _Empty:
    __slots__ = ()


_EMPTY: Final = _Empty()


@dataclass(slots=True)
class _KeyState:
    leading: Any = _EMPTY
    """Value reserved for an immediate leading-edge send (taken by the drain task first)."""
    pending: Any = _EMPTY
    """Latest value waiting for the next interval slot."""
    last_sent: float = -math.inf
    task: asyncio.Task[None] | None = None
    """The key's drain task: the only place sends happen."""
    sleeper: asyncio.Future[None] | None = None
    """The current interval wait; :meth:`Coalescer.flush` cancels it to skip the wait."""
    urgent: bool = False
    """Set by flush until the drain task goes idle: deliver without waiting for the interval."""
    failing: bool = False
    """The last send failed (failures are logged once per outage)."""
    sends: int = field(default=0)


class Coalescer[K: Hashable, V]:
    """Latest-value-wins rate limiter with leading and trailing sends (see module docstring).

    ``send(key, value)`` may be a plain function or a coroutine function. Errors it raises are logged
    (once per outage) and do not stop later sends.
    """

    def __init__(
        self,
        send: Callable[[K, V], Awaitable[None] | None],
        *,
        interval: float = 1 / 30,
        clock: Clock | None = None,
        name: str = "coalescer",
    ) -> None:
        if interval < 0:
            raise ValueError("interval must be >= 0")
        self._send = cast(SendFn, send)
        self._interval = float(interval)
        self._clock = clock or SystemClock()
        self._name = name
        self._keys: dict[K, _KeyState] = {}
        self._closed = False

    @property
    def interval(self) -> float:
        return self._interval

    @interval.setter
    def interval(self, value: float) -> None:
        if value < 0:
            raise ValueError("interval must be >= 0")
        self._interval = float(value)

    def submit(self, key: K, value: V) -> None:
        """Queue ``value`` for ``key``; must be called from inside the running event loop.

        Never raises for send problems (see module docstring); raises ``RuntimeError`` once closed.
        """
        if self._closed:
            raise RuntimeError(f"{self._name} is closed")
        state = self._keys.get(key)
        if state is None:
            state = self._keys[key] = _KeyState()
        if state.task is not None and not state.task.done():
            state.pending = value  # the drain task will pick it up: latest value wins
            return
        now = self._clock.monotonic()
        if now - state.last_sent >= self._interval:
            # Leading edge: *this* value goes out first, even if more arrive before the task runs.
            state.leading = value
            state.pending = _EMPTY
            state.last_sent = now
        else:
            state.pending = value
        state.task = asyncio.get_running_loop().create_task(
            self._drain(key, state), name=f"{self._name}:{key!r}"
        )

    def pending(self) -> dict[K, V]:
        """Values queued but not yet sent, by key."""
        out: dict[K, V] = {}
        for k, s in self._keys.items():
            if s.pending is not _EMPTY:
                out[k] = cast(V, s.pending)
            elif s.leading is not _EMPTY:
                out[k] = cast(V, s.leading)
        return out

    def sends(self, key: K) -> int:
        """How many sends have gone out for ``key`` (diagnostics and tests)."""
        state = self._keys.get(key)
        return 0 if state is None else state.sends

    async def flush(self, key: K | None = None) -> None:
        """Deliver pending values now (for one key or all), ignoring the interval.

        Waits for an in-flight send to finish (without spinning), then the pending value goes out at
        once; values submitted while the flush runs go out at once too (still one at a time). Returns
        when the key's drain task is idle. Meant for shutdown (``aclose``), where nothing keeps
        submitting.
        """
        keys = [key] if key is not None else list(self._keys)
        for k in keys:
            state = self._keys.get(k)
            if state is None or state.task is None or state.task.done():
                continue
            state.urgent = True
            if state.sleeper is not None:
                state.sleeper.cancel()
            await asyncio.wait([state.task])

    async def aclose(self, *, flush: bool = True) -> None:
        """Stop the coalescer (later :meth:`submit` calls raise); by default deliver every pending
        value first."""
        self._closed = True
        if flush:
            await self.flush()
        tasks = [s.task for s in self._keys.values() if s.task is not None and not s.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _drain(self, key: K, state: _KeyState) -> None:
        try:
            if state.leading is not _EMPTY:
                value, state.leading = state.leading, _EMPTY
                await self._send_value(key, state, value)
            while state.pending is not _EMPTY:
                delay = state.last_sent + self._interval - self._clock.monotonic()
                if delay > 0 and not state.urgent:
                    await self._wait(state, delay)
                    continue  # re-check: flush, or the interval changed while sleeping
                value, state.pending = state.pending, _EMPTY
                await self._send_value(key, state, value)
        finally:
            state.urgent = False

    async def _wait(self, state: _KeyState, delay: float) -> None:
        """Sleep ``delay`` unless :meth:`flush` cancels the sleeper (which must not cancel us)."""
        sleeper = asyncio.ensure_future(self._clock.sleep(delay))
        state.sleeper = sleeper
        try:
            await asyncio.wait([sleeper])
        finally:
            state.sleeper = None
            if not sleeper.done():
                sleeper.cancel()

    async def _send_value(self, key: K, state: _KeyState, value: Any) -> None:
        state.last_sent = self._clock.monotonic()
        state.sends += 1
        try:
            result = self._send(key, value)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            if not state.failing:
                state.failing = True
                log.warning(
                    "%s: send failed for %r (further failures are not logged until a send succeeds)",
                    self._name,
                    key,
                    exc_info=True,
                )
            else:
                log.debug("%s: send failed again for %r", self._name, key, exc_info=True)
        else:
            if state.failing:
                state.failing = False
                log.info("%s: sends for %r work again", self._name, key)
        finally:
            # Spacing is measured from the end of a send, so slow sends never overlap or burst.
            state.last_sent = max(state.last_sent, self._clock.monotonic())
