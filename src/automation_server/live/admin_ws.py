"""``WS /ws/admin``: live health, state, presence and the audit tail for the admin dashboard
(architecture §4.2-4.3, §7.5-7.6, §11.5).

Handshake (architecture §4.2 rules 7-8): **accept first**, then authorize from the login session in the
signed cookie (``status.view``); without one, send an ``error`` frame and close with 4401 (4403 for a
session without the permission). ``security.admin_cidrs`` is already enforced by the middleware.
Neither the handshake nor the socket's re-checks count as activity for the session's idle timeout
(architecture §9.2): a dashboard left open, reconnecting by itself, still signs out after 30 idle
minutes. Commands do count (operating a control is the user at work).

Registered with the hub as ``kind="admin"`` with the session hash and user id, so logout, an admin
"kill session", a password change or a disable close it at once (``Hub.close_session`` /
``close_user``). :func:`automation_server.auth.sessions.session_watchdog` re-checks the session every
:data:`WATCHDOG_INTERVAL_S` (60 s) as the backstop (idle/absolute expiry, a CLI ``user disable`` in
another process) and closes with 4401.

Protocol (``live.protocol``; one schema for panels and admin):

- ``hello`` → ``snapshot`` (every control's state, device health **with** detail) followed by the
  current ``presence``; the same snapshot factory resyncs the socket after a queue overflow.
- ``ping`` → ``pong``.
- ``cmd`` → ``ack``. Needs ``controls.operate`` (re-checked against the session at most every
  :data:`PERMISSION_TTL_S`, in the receive loop, so a re-check never lets a later command overtake an
  earlier one); runs as ``Actor(kind=user)`` through ``ControlService.command``, so caps,
  broken/unavailable refusals, scene idempotency, state broadcast and the audit row are the service's.
  Commands run in their own tasks, started in arrival order, so a slow device never delays the receive
  loop (pings, other controls); the service serializes commands per control in that order.
- ``activity`` is accepted and ignored (admins have no elevation).
- Pushed by the hub: ``state``, ``health``, ``presence`` (on every register/unregister) and ``audit``
  (new rows, from the audit writer).

Limits (architecture §7.5): every frame is validated (``parse_client_message``), an invalid or oversize
frame closes with 1008; a token bucket of 40 messages/s (burst 80) per socket answers excess ``cmd``
with ``ack {ok:false, code:"rate"}`` and drops other excess frames; at most 8 sockets per client IP
(the hub refuses more: an ``error overload`` frame, which is not terminal for ``live.js``, then close
1013; the client backs off and retries). The bucket, the refusal and the overload answer are the panel
socket's too (``live.common``).

:class:`HealthHistory` keeps the dashboard's "recent health" bars: the worst status seen per device in
each :data:`HEALTH_SLOT_S` slot, sampled by every open admin socket (and by each dashboard render).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import anyio
from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from automation_server.auth import guards
from automation_server.auth.permissions import Permission, has_permission, permissions_for
from automation_server.auth.sessions import RECHECK_INTERVAL_S, UserSession, session_watchdog
from automation_server.core.controls import Actor, ActorKind
from automation_server.drivers.base import DeviceHealth, Health
from automation_server.live.common import TokenBucket, overloaded, refuse
from automation_server.live.hub import Connection, TooManyConnections
from automation_server.live.protocol import (
    CLOSE_FORBIDDEN,
    CLOSE_POLICY,
    CLOSE_UNAUTHORIZED,
    ActivityMsg,
    CmdMsg,
    HelloMsg,
    PingMsg,
    PongMsg,
    PresenceMsg,
    ProtocolError,
    SnapshotMsg,
    ack_message,
    parse_client_message,
    snapshot_message,
)
from automation_server.services import Services, services

if TYPE_CHECKING:
    pass

__all__ = [
    "HEALTH_SLOTS",
    "HEALTH_SLOT_S",
    "PERMISSION_TTL_S",
    "WATCHDOG_INTERVAL_S",
    "HealthHistory",
    "TokenBucket",
    "admin_snapshot",
    "health_history",
    "router",
    "socket_user",
]

log = logging.getLogger(__name__)

router = APIRouter()

WATCHDOG_INTERVAL_S: float = RECHECK_INTERVAL_S
"""Session re-check interval (module attribute so tests can shorten it)."""
PERMISSION_TTL_S: Final = 5.0
"""A ``cmd`` re-reads the session (role, still valid) when the last check is older than this."""

HEALTH_SLOT_S: Final = 30.0
"""One segment of the dashboard's recent-health bar."""
HEALTH_SLOTS: Final = 48
"""Segments shown (48 x 30 s = the last 24 minutes)."""


def worst_health(a: Health | None, b: Health) -> Health:
    """The more severe of two statuses (``a`` may be None: no sample yet)."""
    if a is None or b.severity >= a.severity:
        return b
    return a


class HealthHistory:
    """Worst health per device per time slot, for the dashboard's recent-health bars. Thread-safe
    (the dashboard renders in the threadpool, sockets sample on the loop)."""

    def __init__(self, *, slot_s: float = HEALTH_SLOT_S, slots: int = HEALTH_SLOTS) -> None:
        self.slot_s = slot_s
        self.slots = slots
        self._lock = threading.Lock()
        self._data: dict[str, dict[int, Health]] = {}

    def slot(self, now: float) -> int:
        return int(now // self.slot_s)

    def observe(self, health: Mapping[str, DeviceHealth], now: float) -> None:
        """Record one sample of every device's health at wall time ``now``."""
        slot = self.slot(now)
        oldest = slot - self.slots + 1
        with self._lock:
            for device_id in [d for d in self._data if d not in health]:
                del self._data[device_id]
            for device_id, current in health.items():
                slots = self._data.setdefault(device_id, {})
                slots[slot] = worst_health(slots.get(slot), current.status)
                for old in [s for s in slots if s < oldest]:
                    del slots[old]

    def bars(self, device_id: str, now: float) -> list[Health | None]:
        """The last :attr:`slots` slots, oldest first (None = not observed)."""
        slot = self.slot(now)
        with self._lock:
            slots = dict(self._data.get(device_id, {}))
        return [slots.get(s) for s in range(slot - self.slots + 1, slot + 1)]


_HISTORY_LOCK: Final = threading.Lock()
"""Guards the lazy creation of ``svc.console.health_history`` (dashboard renders run in threads)."""


def health_history(svc: Services) -> HealthHistory:
    """The :class:`HealthHistory` of this app instance (``svc.console.health_history``)."""
    with _HISTORY_LOCK:
        history = svc.console.health_history
        if not isinstance(history, HealthHistory):
            history = svc.console.health_history = HealthHistory()
        return history


def admin_snapshot(svc: Services) -> SnapshotMsg:
    """Every control's state and every device's health (with detail) for admin sockets."""
    health = svc.controls.health()
    health_history(svc).observe(health, svc.clock.time())
    return snapshot_message(
        build=svc.build,
        now_ms=int(svc.clock.time() * 1000),
        states=svc.controls.snapshot(),
        health=health,
        include_detail=True,
    )


async def socket_user(websocket: WebSocket) -> UserSession | None:
    """The live login session of a socket's cookie, **without** touching it: opening or re-opening
    the socket (the dashboard reconnects by itself) is not user activity (architecture §9.2)."""
    return await guards.current_user_async(websocket, touch=False)


@dataclass(slots=True)
class _Session:
    """What the socket is authorized as; refreshed by :meth:`check` (role changes, revocation)."""

    svc: Services
    user: UserSession
    checked_at: float

    async def check(self) -> UserSession | None:
        """The session for a command: re-read (and touched: operating is activity) when the last
        check is older than :data:`PERMISSION_TTL_S`; None when it is gone."""
        now = self.svc.clock.monotonic()
        if now - self.checked_at < PERMISSION_TTL_S:
            return self.user
        live = await anyio.to_thread.run_sync(
            partial(self.svc.auth.sessions.resolve_hash, self.user.sid_hash, touch=True)
        )
        if live is None:
            return None
        self.user, self.checked_at = live, now
        return live


class _AdminSocket:
    """One accepted, authorized admin socket: receive loop, commands, watchdog, health sampler."""

    def __init__(self, svc: Services, websocket: WebSocket, conn: Connection, session: _Session) -> None:
        self.svc = svc
        self.websocket = websocket
        self.conn = conn
        self.session = session
        self.bucket = TokenBucket(svc.clock)
        self.tasks: set[asyncio.Task[None]] = set()

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coro, name=name)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def run(self) -> None:
        watchdog = self._spawn(self._watch(), f"admin:{self.conn.id}:watchdog")
        self._spawn(self._sample(), f"admin:{self.conn.id}:health")
        try:
            await self._receive()
        finally:
            watchdog.cancel()
            for task in list(self.tasks):
                task.cancel()
            if self.tasks:
                await asyncio.wait(list(self.tasks), timeout=1.0)

    async def _watch(self) -> None:
        await session_watchdog(
            self.svc.auth.sessions, self.session.user.sid_hash, self.svc.clock, interval_s=WATCHDOG_INTERVAL_S
        )
        log.info("admin socket %s: session ended; closing", self.conn.id)
        await self.svc.hub.close_session(self.session.user.sid_hash)

    async def _sample(self) -> None:
        history = health_history(self.svc)
        while True:
            history.observe(self.svc.controls.health(), self.svc.clock.time())
            await self.svc.clock.sleep(HEALTH_SLOT_S / 2)

    async def _receive(self) -> None:
        while True:
            message = await self.websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            raw = message.get("text")
            if raw is None:
                raw = message.get("bytes") or b""
            try:
                parsed = parse_client_message(raw)
            except ProtocolError:
                log.info("admin socket %s: invalid frame; closing", self.conn.id)
                await self.svc.hub.unregister(self.conn)
                with contextlib.suppress(Exception):
                    await self.websocket.close(code=CLOSE_POLICY)
                return
            self.svc.hub.touch(self.conn)
            allowed = self.bucket.take()
            if isinstance(parsed, CmdMsg):
                if not allowed:
                    self.svc.hub.send(
                        self.conn, ack_message(parsed.id, ok=False, error="Too many commands", code="rate")
                    )
                    continue
                # Checked here, not in the command task: the (rare) re-read hops to a thread, and
                # tasks waiting on separate hops could reach the service out of arrival order.
                user = await self.session.check()
                if user is None:
                    await self.svc.hub.close_session(self.session.user.sid_hash)
                    return
                self._spawn(self._command(parsed, user), f"admin:{self.conn.id}:cmd:{parsed.id}")
            elif not allowed:
                continue
            elif isinstance(parsed, HelloMsg):
                self.conn.build = parsed.build
                self.svc.hub.send(self.conn, admin_snapshot(self.svc))
                self.svc.hub.send(self.conn, PresenceMsg(connections=self.svc.hub.presence()))
            elif isinstance(parsed, PingMsg):
                self.svc.hub.send(self.conn, PongMsg())
            elif isinstance(parsed, ActivityMsg):
                pass

    async def _command(self, cmd: CmdMsg, user: UserSession) -> None:
        if not has_permission(user.role, Permission.CONTROLS_OPERATE):
            self.svc.hub.send(
                self.conn,
                ack_message(
                    cmd.id, ok=False, error="You may view but not operate controls", code="forbidden"
                ),
            )
            return
        actor = Actor(
            ActorKind.USER,
            conn_id=self.conn.id,
            user_id=user.user_id,
            username=user.username,
            permissions=frozenset(p.value for p in permissions_for(user.role)),
            ip=self.conn.ip,
        )
        result = await self.svc.controls.command(actor, cmd.control, cmd.op, cmd.value)
        self.svc.hub.send(
            self.conn,
            ack_message(
                cmd.id,
                ok=result.ok,
                applied=result.applied,
                noop=result.noop,
                error=result.error,
                code=result.code,
            ),
        )


@router.websocket("/ws/admin", name="ws_admin")
async def admin_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    svc = services(websocket)
    user = await socket_user(websocket)
    if user is None:
        await refuse(
            websocket, error="unauthorized", close_code=CLOSE_UNAUTHORIZED, message="Sign in required"
        )
        return
    if not has_permission(user.role, Permission.STATUS_VIEW):
        await refuse(websocket, error="forbidden", close_code=CLOSE_FORBIDDEN, message="Not allowed")
        return
    try:
        conn = await svc.hub.register(
            websocket,
            kind="admin",
            ip=guards.client_ip(websocket),
            user_agent=websocket.headers.get("user-agent", ""),
            user_id=user.user_id,
            username=user.username,
            session_hash=user.sid_hash,
            snapshot=lambda: admin_snapshot(svc),
        )
    except TooManyConnections:
        await overloaded(websocket)
        return
    session = _Session(svc, user, svc.clock.monotonic())
    try:
        await _AdminSocket(svc, websocket, conn, session).run()
    except WebSocketDisconnect:
        pass
    finally:
        await svc.hub.unregister(conn)
        if (
            websocket.client_state is WebSocketState.CONNECTED
            and websocket.application_state is WebSocketState.CONNECTED
        ):
            with contextlib.suppress(Exception):
                await websocket.close()
