"""``WS /ws/panel/{slug}``: the live socket of a wall panel (architecture §4.2-4.3, §7.5-7.6, §9.5-9.6).
- **Accept first, then authorize** (beforeware never runs on WebSockets; a close before accept would
  become an HTTP 403 the browser sees as 1006 — that includes a malformed slug, which is refused after
  the accept). Credential: the panel credential for *this* slug (pairing cookie, allowlisted IP,
  ``open`` mode) or a user session with ``panel.use``. Failure sends an ``error`` frame, then closes:
  ``unpaired`` + 4401 (no credential), ``forbidden`` + 4403 (unknown panel, or a device credential
  that belongs to another panel). Both are terminal for the client.
- **Authorization outlives nothing** (§4.2 rule 8). A device credential is re-resolved while the socket
  is used (every frame, at most every :data:`CREDENTIAL_RECHECK_S`): after an auth-mode switch, an
  allowlist change or a revoked token it is refused like a new socket (``revoked``/``forbidden`` +
  4401/4403); pairing-token revocation also closes it at once through the hub. User sockets re-check
  their session every 60 s (``auth.sessions.session_watchdog``); logout and session kills close them at
  once (``Hub.close_session``).
- **At most 8 sockets per client IP** (``Hub.register``): the 9th gets ``error overload`` and close
  1013 (try again later), never a terminal code.
- **Registered with the hub** with a snapshot factory, the pairing token id (revoking it closes the
  socket with 4401), the session hash (user sockets) and the hash of the browser's ``as_elev`` cookie
  (elevation expiry pushes ``{"type": "elevation", "active": false}``).
- **Every frame is validated** by ``live.protocol.parse_client_message``; an invalid one closes the
  socket with 1008 (frames are capped at 64 KiB by ``serve`` and 4 KiB by the parser).
- **Token bucket** 40 msg/s, burst 80, per socket: an excess ``cmd`` is answered with
  ``ack {ok: false, code: "rate"}`` and never executed; other excess frames are dropped. The receive
  loop yields after every frame, so the hub's writer drains acks during a burst.
- ``hello`` → ``snapshot`` (``section`` only selects which placements it describes and is never a
  grant; it carries ``elevation {active, expires_in}``). Scene groups are sent as the socket's own
  placement shows them (``ControlService.panel_state``): a look it hides is neither named nor keyed, in
  snapshots, ``state`` pushes (the hub) and ``ack`` warnings (worded by ``ControlService.command`` for
  the actor) alike. ``ping`` → ``pong``. ``activity`` (advanced
  page) touches the elevation and answers with its new ``expires_in``. Both are answered at once.
- ``cmd`` runs in a per-socket worker task, in order, so pings are answered while a slow device holds
  a command: a ``set`` of a level superseded by a newer one for the same control is skipped
  (``ack {ok: true, noop: true}``) and a command that waited more than :data:`STALE_COMMAND_S` is
  refused (``unavailable``) — commands never run late (§7.6). Each runs through
  ``ControlService.command`` with an :class:`~automation_server.core.controls.Actor` built **when it
  runs**: panel slug, holder, and whether this browser's ``as_elev`` is live for this panel *right
  now* (never cached).
- **Elevation is used only by advanced-page sockets** (``hello.section == "advanced"``): a main-page
  socket acts with the main placements and their caps even while its browser is elevated, and its
  commands never keep the elevation alive — only advanced commands and ``activity`` do (§9.5). The
  section can only narrow what a socket may do.
- **Signed-in users.** A session is consulted even when the device holds a credential: a user with
  ``panel.advanced`` stands in for the PIN on the advanced page (commands are then audited as that
  user), re-checked with the credential. Without a device credential, a user with ``panel.use`` acts
  as that panel (placement caps apply).
- Presence text is sanitized: ``hello.build`` keeps ``[A-Za-z0-9._+-]`` only and the User-Agent loses
  control characters (the admin console shows both).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final

import anyio
from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketState

from automation_server.auth.elevation import MAX_ELEV_ID_LENGTH, hash_elev_id
from automation_server.auth.guards import (
    client_ip,
    current_user_async,
    elevation_cookie,
    panel_cookie,
    panel_credential,
    panel_credential_async,
    session_hash,
)
from automation_server.auth.panels import PanelCredential
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.sessions import UserSession, session_watchdog
from automation_server.core.controls import Actor, ActorKind
from automation_server.core.model import Section, is_valid_slug
from automation_server.core.state import ControlState
from automation_server.live.common import RATE_BURST, RATE_PER_S, TokenBucket, overloaded, refuse
from automation_server.live.hub import Connection, TooManyConnections
from automation_server.live.protocol import (
    CLOSE_FORBIDDEN,
    CLOSE_POLICY,
    CLOSE_TRY_AGAIN,
    CLOSE_UNAUTHORIZED,
    NEEDS_SETUP,
    ActivityMsg,
    CmdMsg,
    ElevationMsg,
    ErrorCode,
    HelloMsg,
    PingMsg,
    PongMsg,
    ProtocolError,
    ServerMessage,
    SnapshotMsg,
    ack_message,
    parse_client_message,
    snapshot_message,
)
from automation_server.services import Services, services

__all__ = [
    "CLOSE_TRY_AGAIN",
    "CREDENTIAL_RECHECK_S",
    "RATE_BURST",
    "RATE_PER_S",
    "STALE_COMMAND_S",
    "TokenBucket",
    "public_states",
    "router",
]

log = logging.getLogger(__name__)

router = APIRouter()

CREDENTIAL_RECHECK_S: Final = 2.0
"""How often (at most) a device socket re-resolves its credential and its signed-in user."""
STALE_COMMAND_S: Final = 1.0
"""A command still queued after this long (a slow device held the previous one) is refused."""
COMMAND_QUEUE: Final = int(RATE_BURST)
"""Commands a socket may have waiting (one burst of the token bucket)."""

_BUILD_DROP: Final = re.compile(r"[^A-Za-z0-9._+\-]")


def _clean_build(text: str) -> str:
    return _BUILD_DROP.sub("", text)[:64]


def _clean_agent(text: str) -> str:
    return "".join(ch for ch in text if ch.isprintable())[:256]


def public_states(states: Mapping[str, ControlState], broken: Mapping[str, str]) -> dict[str, ControlState]:
    """States as a panel may see them: a broken control's reason becomes "Needs setup" (it can name
    addresses or carry driver text)."""
    return {
        cid: replace(state, error=NEEDS_SETUP) if cid in broken and state.error else state
        for cid, state in states.items()
    }


@dataclass(frozen=True, slots=True)
class _Refusal:
    code: ErrorCode
    close_code: int
    message: str


def _is_level_set(message: CmdMsg) -> bool:
    value = message.value
    return message.op == "set" and isinstance(value, int | float) and not isinstance(value, bool)


class _PanelSocket:
    """What one accepted socket is authorized as, and how to answer it."""

    def __init__(
        self,
        svc: Services,
        websocket: WebSocket,
        slug: str,
        credential: PanelCredential | None,
        user: UserSession | None,
    ) -> None:
        self.svc = svc
        self.websocket = websocket
        self.slug = slug
        self.credential = credential
        self.user = user
        self.user_ok = user is not None
        self.sid_hash = session_hash(websocket) if user is not None else None
        self.ip = client_ip(websocket)
        raw = elevation_cookie(websocket) if credential is not None else None
        self.elev_cookie = raw if raw and len(raw) <= MAX_ELEV_ID_LENGTH else None
        self.elev_hash = hash_elev_id(self.elev_cookie) if self.elev_cookie else None
        self.section = Section.MAIN
        self.conn: Connection | None = None
        self.bucket = TokenBucket(svc.clock)
        self.checked_at = svc.clock.monotonic()
        self.commands: asyncio.Queue[tuple[CmdMsg, float]] = asyncio.Queue(maxsize=COMMAND_QUEUE)
        self.latest: dict[str, int] = {}
        """Control id → id of the newest queued level ``set`` (older ones are skipped)."""

    # ------------------------------------------------------------------ authorization (live, per call)
    @property
    def on_advanced(self) -> bool:
        return self.section is Section.ADVANCED

    def pin_elevated(self, *, touch: bool) -> bool:
        """This browser's ``as_elev`` is live for this panel and holder (checked now, never cached)."""
        if self.credential is None or self.elev_cookie is None:
            return False
        found = self.svc.auth.elevations.check(
            self.elev_cookie, panel_id=self.credential.panel_id, holder=self.credential.holder, touch=touch
        )
        return found is not None

    def advanced_ok(self) -> bool:
        """The hub's live check before an advanced-only push: this socket is on the advanced page and
        elevated now (the same rule as :meth:`snapshot`)."""
        return self.on_advanced and (self.pin_elevated(touch=False) or self.user_advanced())

    def user_advanced(self) -> bool:
        return (
            self.user_ok
            and self.user is not None
            and has_permission(self.user.role, Permission.PANEL_ADVANCED)
        )

    def actor(self) -> Actor:
        """The command actor, built for **this** command (see the module docstring)."""
        conn_id = self.conn.id if self.conn is not None else None
        advanced = self.on_advanced
        if self.credential is not None:
            pin = advanced and self.pin_elevated(touch=True)  # an advanced command keeps it alive
            if pin or not (advanced and self.user_advanced()):
                return Actor(
                    ActorKind.PANEL,
                    conn_id=conn_id,
                    panel_id=self.credential.panel_id,
                    panel_slug=self.slug,
                    elevated=pin,
                    holder=self.credential.holder,
                    ip=self.ip,
                )
        # a user socket, or a device whose signed-in user stands in for the PIN (audited as the user)
        assert self.user is not None  # noqa: S101 - a socket has a credential or a user
        permissions = {Permission.PANEL_USE.value}
        if advanced and self.user_advanced():
            permissions.add(Permission.PANEL_ADVANCED.value)
        return Actor(
            ActorKind.USER,
            conn_id=conn_id,
            panel_slug=self.slug,
            user_id=self.user.user_id,
            username=self.user.username,
            permissions=frozenset(permissions),
            ip=self.ip,
        )

    def _resolve(self) -> tuple[PanelCredential | None, bool, bool]:
        """Sync (DB): ``(credential for this slug, belongs to another panel, session still live)``."""
        websocket = self.websocket
        found = panel_credential(websocket, self.slug)
        elsewhere = False
        if found is None:
            other = self.svc.auth.panels.resolve_any(cookie=panel_cookie(websocket), client_ip=self.ip)
            elsewhere = other is not None and other.slug != self.slug
        live = True
        if self.sid_hash is not None and self.user_ok:
            live = self.svc.auth.sessions.resolve_hash(self.sid_hash, touch=False) is not None
        return found, elsewhere, live

    async def recheck(self) -> _Refusal | None:
        """Re-resolve a device socket's credential (and its signed-in user) at most every
        :data:`CREDENTIAL_RECHECK_S`; the refusal to send when the credential is gone."""
        if self.credential is None:
            return None  # user sockets: the hub (logout, kill) and the session watchdog
        now = self.svc.clock.monotonic()
        if now - self.checked_at < CREDENTIAL_RECHECK_S:
            return None
        self.checked_at = now
        found, elsewhere, live = await anyio.to_thread.run_sync(self._resolve)
        if found is None:
            if elsewhere:
                return _Refusal("forbidden", CLOSE_FORBIDDEN, "This device belongs to another panel")
            return _Refusal("revoked", CLOSE_UNAUTHORIZED, "This device is no longer allowed here")
        if found != self.credential:  # e.g. open → allowlist: the holder may change, so may the PIN's
            self.credential = found
            if self.conn is not None:
                self.conn.token_id = found.token_id
        had_user = self.user_advanced()
        if not live:
            self.user_ok = False
        if had_user and not self.user_advanced() and self.on_advanced:
            self.send(self.elevation_message())  # the signed-in grant ended: back to the main page
        return None

    # ------------------------------------------------------------------ messages
    def _panel_device_ids(self) -> set[str]:
        site = self.svc.controls.site
        panel = site.panel(self.slug)
        if panel is None:
            return set()
        devices: set[str] = set()
        for control_id in panel.control_ids():
            control = site.control(control_id)
            if control is not None:
                devices |= control.device_ids()
        return devices

    def snapshot(self) -> SnapshotMsg:
        """Fresh snapshot for this socket (the hub calls it after an overflow, too)."""
        controls = self.svc.controls
        pin = self.pin_elevated(touch=False)
        elevated = pin or self.user_advanced()
        advanced = elevated and self.on_advanced
        ids = controls.visible_controls(self.slug, elevated=advanced)
        devices = self._panel_device_ids()
        health = {d: h for d, h in controls.health().items() if d in devices}
        expires = self.svc.auth.elevations.expires_in(self.elev_cookie) if pin else None
        # each scene group as this socket's placement shows it (a hidden look is neither named nor keyed)
        viewed = {
            cid: controls.panel_state(self.slug, cid, state, advanced=advanced)
            for cid, state in controls.snapshot(ids).items()
        }
        return snapshot_message(
            build=self.svc.build,
            now_ms=int(self.svc.clock.time() * 1000),
            states=public_states(viewed, controls.broken()),
            health=health,
            elevation_active=elevated,
            elevation_expires_in=expires,
            include_detail=False,
        )

    def elevation_message(self) -> ElevationMsg:
        pin = self.pin_elevated(touch=False)
        if pin:
            left = self.svc.auth.elevations.expires_in(self.elev_cookie)
            return ElevationMsg(active=True, expires_in=max(0, int(left)) if left is not None else None)
        return ElevationMsg(active=self.user_advanced())

    def send(self, message: ServerMessage) -> None:
        if self.conn is not None:
            self.svc.hub.send(self.conn, message)

    async def handle(self, message: HelloMsg | PingMsg | CmdMsg | ActivityMsg) -> None:
        allowed = self.bucket.take()
        if isinstance(message, CmdMsg):
            if not allowed:
                self.send(
                    ack_message(message.id, ok=False, error="Too many commands; slow down", code="rate")
                )
                return
            self.enqueue(message)
            return
        if not allowed:
            return  # excess non-command frames are dropped
        if isinstance(message, HelloMsg):
            self.section = message.section
            if self.conn is not None:
                self.conn.section = message.section
                self.conn.build = _clean_build(message.build)
            self.send(self.snapshot())
        elif isinstance(message, PingMsg):
            self.send(PongMsg())
        elif isinstance(message, ActivityMsg):
            if self.on_advanced and self.credential is not None and self.elev_cookie is not None:
                self.svc.auth.elevations.touch(
                    self.elev_cookie, panel_id=self.credential.panel_id, holder=self.credential.holder
                )
            self.send(self.elevation_message())

    # ------------------------------------------------------------------ commands
    def enqueue(self, message: CmdMsg) -> None:
        try:
            self.commands.put_nowait((message, self.svc.clock.monotonic()))
        except asyncio.QueueFull:
            self.send(ack_message(message.id, ok=False, error="Busy, try again", code="unavailable"))
            return
        if _is_level_set(message):
            self.latest[message.control] = message.id

    async def run_commands(self) -> None:
        """The socket's command worker: one command at a time, in order (see the module docstring)."""
        while True:
            message, queued_at = await self.commands.get()
            level_set = _is_level_set(message)
            if level_set and self.latest.get(message.control) != message.id:
                self.send(ack_message(message.id, ok=True, noop=True))  # a newer value follows
                continue
            if level_set:
                del self.latest[message.control]
            if self.svc.clock.monotonic() - queued_at > STALE_COMMAND_S:
                self.send(ack_message(message.id, ok=False, error="Busy, try again", code="unavailable"))
                continue
            result = await self.svc.controls.command(self.actor(), message.control, message.op, message.value)
            self.send(
                ack_message(
                    message.id,
                    ok=result.ok,
                    applied=result.applied,
                    noop=result.noop,
                    error=result.error,
                    code=result.code,
                )
            )

    async def watch_session(self, sid_hash: str) -> None:
        """Backstop for user sockets (logout, kill and disable close them at once through the hub):
        when the session expires or disappears, close with 4401."""
        await session_watchdog(self.svc.auth.sessions, sid_hash, self.svc.clock)
        self.user_ok = False
        await self.svc.hub.close_session(sid_hash)


async def _belongs_elsewhere(websocket: WebSocket, svc: Services, slug: str) -> bool:
    """True when the device holds a valid credential for a *different* panel (wrong slug → 4403)."""

    def resolve() -> bool:
        found = svc.auth.panels.resolve_any(cookie=panel_cookie(websocket), client_ip=client_ip(websocket))
        return found is not None and found.slug != slug

    return await anyio.to_thread.run_sync(resolve)


async def _stop(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


@router.websocket("/ws/panel/{slug}", name="ws_panel")
async def panel_socket(websocket: WebSocket, slug: str) -> None:
    await websocket.accept()  # always accept first, then authorize (architecture §4.2 rule 7)
    svc = services(websocket)
    if not is_valid_slug(slug) or svc.controls.site.panel(slug) is None:
        await refuse(websocket, error="forbidden", close_code=CLOSE_FORBIDDEN, message="Unknown panel")
        return
    credential = await panel_credential_async(websocket, slug)
    signed_in = await current_user_async(websocket)
    # a session without panel rights adds nothing to a device credential (and grants nothing alone)
    panel_user = signed_in is not None and has_permission(signed_in.role, Permission.PANEL_USE)
    user = signed_in if panel_user else None
    if credential is None and user is None:
        if signed_in is not None:
            await refuse(websocket, error="forbidden", close_code=CLOSE_FORBIDDEN, message="Not allowed")
        elif await _belongs_elsewhere(websocket, svc, slug):
            await refuse(
                websocket,
                error="forbidden",
                close_code=CLOSE_FORBIDDEN,
                message="This device belongs to another panel",
            )
        else:
            await refuse(
                websocket,
                error="unpaired",
                close_code=CLOSE_UNAUTHORIZED,
                message="This device is not paired",
            )
        return

    socket = _PanelSocket(svc, websocket, slug, credential, user)
    user_socket = credential is None  # its identity is the session: the hub closes it on logout/kill
    try:
        socket.conn = await svc.hub.register(
            websocket,
            kind="panel",
            panel_slug=slug,
            ip=socket.ip,
            user_agent=_clean_agent(websocket.headers.get("user-agent", "")),
            user_id=user.user_id if user is not None else None,
            username=user.username if user is not None else None,
            session_hash=socket.sid_hash if user_socket else None,
            token_id=credential.token_id if credential is not None else None,
            elev_hash=socket.elev_hash,
            snapshot=socket.snapshot,
            advanced_ok=socket.advanced_ok,
        )
    except TooManyConnections:
        await overloaded(websocket)
        return

    conn = socket.conn
    worker = asyncio.create_task(socket.run_commands(), name=f"ws:{conn.id}:commands")
    watchdog = (
        asyncio.create_task(socket.watch_session(socket.sid_hash), name=f"ws:{conn.id}:session")
        if user_socket and socket.sid_hash
        else None
    )
    try:
        while True:
            frame = await websocket.receive()
            if frame["type"] == "websocket.disconnect":
                break
            raw = frame.get("text")
            if raw is None:
                raw = frame.get("bytes") or b""
            try:
                message = parse_client_message(raw)
            except ProtocolError:
                await svc.hub.unregister(conn)  # stops the writer: from here this handler sends
                await refuse(websocket, error="invalid", close_code=CLOSE_POLICY, message="Invalid message")
                break
            refusal = await socket.recheck()
            if refusal is not None:
                await svc.hub.unregister(conn)
                await refuse(
                    websocket, error=refusal.code, close_code=refusal.close_code, message=refusal.message
                )
                break
            svc.hub.touch(conn)
            await socket.handle(message)
            await asyncio.sleep(0)  # let the writer drain (acks of a burst) and the worker run
    except Exception:  # a socket error ends this connection only
        if websocket.client_state is not WebSocketState.DISCONNECTED:
            log.debug("panel socket %s failed", conn.id, exc_info=True)
    finally:
        await _stop(watchdog)
        await _stop(worker)
        await svc.hub.unregister(conn)
