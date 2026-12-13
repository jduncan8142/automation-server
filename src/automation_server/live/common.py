"""What both live sockets (``/ws/panel/{slug}`` and ``/ws/admin``) share (architecture §7.5-7.6).

- :class:`TokenBucket` with :data:`RATE_PER_S` / :data:`RATE_BURST`: 40 messages/s, burst 80, per socket.
  An excess ``cmd`` is answered ``ack {ok:false, code:"rate"}``; other excess frames are dropped.
- :func:`refuse`: the terminal refusal of an accepted socket — an ``error`` frame, then the close code.
- Too many sockets from one address (``Hub`` raises ``TooManyConnections``): both sockets send an
  ``error`` frame with code ``overload`` and close with ``CLOSE_TRY_AGAIN`` (1013). ``overload`` is not
  in ``live.js``'s terminal errors, so the client backs off and retries.
"""

from __future__ import annotations

import contextlib
from typing import Final

from starlette.websockets import WebSocket

from automation_server.clock import Clock
from automation_server.live.protocol import CLOSE_TRY_AGAIN, ErrorCode, dump, error_message

__all__ = ["RATE_BURST", "RATE_PER_S", "TokenBucket", "overloaded", "refuse"]

RATE_PER_S: Final = 40.0
RATE_BURST: Final = 80.0


class TokenBucket:
    """``rate`` tokens per second up to ``burst``; :meth:`take` spends one (clock-driven, testable)."""

    def __init__(self, clock: Clock, *, rate: float = RATE_PER_S, burst: float = RATE_BURST) -> None:
        self.clock = clock
        self.rate = rate
        self.burst = burst
        self.tokens = burst
        self.last = clock.monotonic()

    def take(self) -> bool:
        now = self.clock.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


async def refuse(websocket: WebSocket, *, error: ErrorCode, close_code: int, message: str = "") -> None:
    """Terminal refusal of an accepted socket: an ``error`` frame, then ``close_code``."""
    with contextlib.suppress(Exception):
        await websocket.send_text(dump(error_message(error, message)))
        await websocket.close(code=close_code)


async def overloaded(websocket: WebSocket) -> None:
    """Too many sockets from this address: ``error overload`` (not terminal for the client) + 1013."""
    await refuse(
        websocket,
        error="overload",
        close_code=CLOSE_TRY_AGAIN,
        message="Too many connections from this device",
    )
