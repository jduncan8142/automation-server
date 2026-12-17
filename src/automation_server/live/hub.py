"""Connection registry, per-connection send queues and fan-out (architecture §7.5).

- Each connection gets an outbound queue (64 messages) and a writer task, so one slow kiosk never
  stalls the fan-out. **The writer is the socket's only sender:** handlers send everything (including
  the ``snapshot`` that answers ``hello``) through :meth:`Hub.send`, never ``websocket.send_text``.
- **Overflow:** :meth:`Hub.send` (sync, on the loop) finds the queue full, drops that connection's
  queued ``state``/``health``/``audit`` messages and presence markers, and sets ``conn.stale``. The
  connection's **writer task**, before sending its next message, sees ``stale``, clears it, calls
  ``conn.snapshot()`` and sends that fresh ``snapshot`` first — followed, on admin sockets, by the
  current presence (state messages and presence are absolute, so nothing is lost; a dropped audit tail
  is acceptable, the audit page has it all; a resync marker in the queue makes sure the writer wakes even
  when every queued message was dropped). While a connection is stale, new ``state``/``health``
  messages and presence updates are not queued at all: the coming resync covers them. A connection
  registered without ``snapshot`` is closed with 1008 on overflow instead, and so is one whose queue is
  still full of messages that cannot be dropped (acks, reloads, elevation, ...).
- **Presence is latest-wins:** a register/unregister queues at most one presence *marker* per admin
  socket; the writer builds the presence message from the current connection list when it sends it, so
  connection churn costs each admin at most one queue slot and never closes it.
- ``snapshot`` is a zero-argument callable supplied by the socket handler at :meth:`Hub.register`:
  ``panel_ws`` passes a closure over the panel slug, the ``hello`` section, the browser's ``as_elev``
  cookie and its holder (elevation is re-checked each time it is called, never cached), the build id
  and ``ControlService.snapshot``/``health`` with ``include_detail=False``; ``admin_ws`` passes one
  over the full state. The same callable answers ``hello`` and reconnects.
- Groups: ``panel:<slug>`` sockets receive state only for controls placed on that panel
  (:meth:`set_panel_controls`), and an advanced-only control only on an advanced-page socket whose
  ``advanced_ok`` predicate says it is elevated right now; health only for that panel's devices and
  without ``detail``; a broken control's error as ``Needs setup``; a scene group as the socket's own
  placement shows it (a hidden look as the "another look" sentinel, look notes naming only shown looks;
  ``core.looks``). Pushes follow the same rules as the panel snapshot (``panel_ws``). ``admin``
  sockets receive everything plus presence (sent on every register/unregister) and the audit tail.
- At most 8 sockets per client IP (:class:`TooManyConnections`).
- Terminal closes (:meth:`close_token`, :meth:`close_session`, :meth:`close_user`) stop the writer, send
  an ``error`` frame and close with 4401; :meth:`close_all` closes every socket with 1012 on shutdown,
  all at once; :meth:`close_panels` closes panel sockets (1012, or 4401 + ``revoked``) when the rules
  that authorized them change. Every close is bounded by ``close_timeout_s`` (event-loop time), so a
  client that stops reading can never stall a revocation or the shutdown.
- Implements ``core.controls.Publisher`` and ``auth.elevation.ElevationListener`` structurally.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import itertools
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final, Literal

from starlette.websockets import WebSocket

from automation_server.clock import Clock, utc_iso
from automation_server.core.model import Section, Theme
from automation_server.core.state import ControlState
from automation_server.drivers.base import DeviceHealth
from automation_server.live.protocol import (
    CLOSE_POLICY,
    CLOSE_SERVICE_RESTART,
    CLOSE_UNAUTHORIZED,
    NEEDS_SETUP,
    AuditEntryPayload,
    AuditMsg,
    ElevationMsg,
    ErrorCode,
    HealthMsg,
    PresenceInfo,
    PresenceMsg,
    ReloadMsg,
    ServerMessage,
    SnapshotMsg,
    StateMsg,
    ThemeMsg,
    dump,
    error_message,
    health_message,
    state_message,
)

if TYPE_CHECKING:
    from automation_server.core.controls import PanelView
    from automation_server.db.repo import AuditRecord

__all__ = ["Connection", "ConnectionKind", "Hub", "SnapshotFactory", "TooManyConnections"]

log = logging.getLogger(__name__)

ConnectionKind = Literal["panel", "admin"]
SnapshotFactory = Callable[[], SnapshotMsg]
"""Builds a fresh snapshot for one connection (sync, cheap, on the loop; see module docstring)."""

CLOSE_INTERNAL: Final = 1011


class _Marker(enum.Enum):
    """Queue markers the writer turns into messages when it gets to them."""

    RESYNC = enum.auto()
    """Wake the writer so it sends the snapshot of a stale connection."""
    PRESENCE = enum.auto()
    """Send the current presence (admin sockets; at most one queued per connection)."""


_RESYNC: Final = _Marker.RESYNC
_PRESENCE: Final = _Marker.PRESENCE
QueueItem = ServerMessage | _Marker
_COVERED: Final = (StateMsg, HealthMsg)
"""Absolute messages a resync snapshot replaces (never queued while a connection is stale)."""
_DROPPABLE: Final = (StateMsg, HealthMsg, AuditMsg, _Marker)
"""What an overflow may drop from a queue."""


class TooManyConnections(Exception):
    """The client IP already holds the maximum number of sockets."""


@dataclass(slots=True)
class Connection:
    """One accepted WebSocket and what it is authorized as (at the handshake)."""

    id: str
    kind: ConnectionKind
    websocket: WebSocket = field(repr=False)
    panel_slug: str | None = None
    section: Section = Section.MAIN
    ip: str | None = None
    user_agent: str = ""
    build: str = ""
    connected_at: float = 0.0
    last_seen: float = 0.0
    user_id: int | None = None
    username: str | None = None
    session_hash: str | None = field(default=None, repr=False)
    token_id: str | None = None
    elev_hash: str | None = field(default=None, repr=False)
    snapshot: SnapshotFactory | None = field(default=None, repr=False)
    """Called by the writer task after an overflow (and by the handler for ``hello``)."""
    advanced_ok: Callable[[], bool] | None = field(default=None, repr=False)
    """Panel sockets: True while this socket is on the advanced page **and** elevated (PIN or a signed-in
    user with ``panel.advanced``), checked live on every advanced-only push; None means never."""
    stale: bool = False
    """Set by :meth:`Hub.send` on overflow; cleared by the writer task when it sends the snapshot."""
    presence_queued: bool = False
    """A presence marker is waiting in this connection's queue."""
    closed: bool = False
    """The socket is gone (writer stopped, closed by the hub, or a send failed)."""
    queue: asyncio.Queue[QueueItem] | None = field(default=None, repr=False)
    writer: asyncio.Task[None] | None = field(default=None, repr=False)

    def presence(self) -> PresenceInfo:
        return PresenceInfo(
            conn=self.id,
            kind=self.kind,
            panel=self.panel_slug,
            ip=self.ip,
            user_agent=self.user_agent,
            build=self.build,
            connected_at=self.connected_at,
            last_seen=self.last_seen,
            user=self.username,
        )


class Hub:
    def __init__(
        self, clock: Clock, *, queue_size: int = 64, max_per_ip: int = 8, close_timeout_s: float = 1.0
    ) -> None:
        self.clock = clock
        self.queue_size = queue_size
        self.max_per_ip = max_per_ip
        self.close_timeout_s = close_timeout_s
        self._connections: dict[str, Connection] = {}
        self._routes: dict[str, frozenset[str]] = {}
        self._advanced_only: dict[str, frozenset[str]] = {}
        self._panel_seen: dict[str, tuple[float, str | None]] = {}
        self._devices: dict[str, frozenset[str]] | None = None
        self._ids = itertools.count(1)
        self._closers: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ registry
    async def register(
        self,
        websocket: WebSocket,
        *,
        kind: ConnectionKind,
        panel_slug: str | None = None,
        ip: str | None = None,
        user_agent: str = "",
        user_id: int | None = None,
        username: str | None = None,
        session_hash: str | None = None,
        token_id: str | None = None,
        elev_hash: str | None = None,
        snapshot: SnapshotFactory | None = None,
        advanced_ok: Callable[[], bool] | None = None,
    ) -> Connection:
        """Track an **accepted** socket and start its writer. Raises :class:`TooManyConnections`.

        ``snapshot`` builds this connection's fresh snapshot after a queue overflow (module docstring).
        """
        if ip is not None and sum(1 for c in self._connections.values() if c.ip == ip) >= self.max_per_ip:
            raise TooManyConnections(ip)
        now = self.clock.time()
        conn = Connection(
            id=f"c{next(self._ids)}",
            kind=kind,
            websocket=websocket,
            panel_slug=panel_slug,
            ip=ip,
            user_agent=user_agent[:256],
            connected_at=now,
            last_seen=now,
            user_id=user_id,
            username=username,
            session_hash=session_hash,
            token_id=token_id,
            elev_hash=elev_hash,
            snapshot=snapshot,
            advanced_ok=advanced_ok,
            queue=asyncio.Queue(maxsize=self.queue_size),
        )
        conn.writer = asyncio.create_task(self._write_loop(conn, conn.queue), name=f"hub:{conn.id}")
        self._connections[conn.id] = conn
        self._publish_presence()
        return conn

    def _forget(self, conn_id: str) -> Connection | None:
        """Drop a connection; a panel socket leaves its "last seen" (time, address) behind."""
        found = self._connections.pop(conn_id, None)
        if found is not None and found.kind == "panel" and found.panel_slug:
            self._panel_seen[found.panel_slug] = (self.clock.time(), found.ip)
        return found

    def panel_last_seen(self, panel_slug: str) -> tuple[float, str | None] | None:
        """``(wall time, IP)`` a socket of this panel was last connected (now, while one is), or None
        when none was since the server started. Covers allowlist and open-mode panels, which have no
        pairing tokens to remember it."""
        live = [c for c in self._connections.values() if c.kind == "panel" and c.panel_slug == panel_slug]
        if live:
            return self.clock.time(), live[-1].ip
        return self._panel_seen.get(panel_slug)

    async def unregister(self, conn: Connection | str) -> None:
        conn_id = conn if isinstance(conn, str) else conn.id
        found = self._forget(conn_id)
        if found is None:
            return
        found.closed = True
        await self._stop_writer(found)
        self._publish_presence()

    def connection(self, conn_id: str) -> Connection | None:
        return self._connections.get(conn_id)

    def connections(
        self, *, kind: ConnectionKind | None = None, panel_slug: str | None = None
    ) -> list[Connection]:
        return [
            c
            for c in self._connections.values()
            if (kind is None or c.kind == kind) and (panel_slug is None or c.panel_slug == panel_slug)
        ]

    def presence(self) -> list[PresenceInfo]:
        return [c.presence() for c in self._connections.values()]

    def touch(self, conn: Connection) -> None:
        conn.last_seen = self.clock.time()

    # ------------------------------------------------------------------ sending
    def send(self, conn: Connection | str, message: ServerMessage) -> bool:
        """Queue a message for one connection; False when it is gone (or was just closed for
        overflowing). Never blocks; see the module docstring for overflow handling."""
        target = self._connections.get(conn) if isinstance(conn, str) else conn
        if target is None or target.closed or target.queue is None:
            return False
        if target.stale and isinstance(message, _COVERED):
            return True  # the snapshot the writer is about to send already covers it
        try:
            target.queue.put_nowait(message)
            return True
        except asyncio.QueueFull:
            pass
        if not self._overflow(target, target.queue):
            return False
        if isinstance(message, _DROPPABLE):
            return True  # covered by the resync the writer sends next (or an acceptable loss)
        try:
            target.queue.put_nowait(message)
            return True
        except asyncio.QueueFull:
            log.warning("connection %s is not reading; closing", target.id)
            self._close_later(target, CLOSE_POLICY)
            return False

    def _overflow(self, target: Connection, queue: asyncio.Queue[QueueItem]) -> bool:
        """The queue is full: drop what may be dropped and mark the connection stale (the writer
        resyncs it). False when the connection had to be closed instead (no snapshot factory)."""
        if target.snapshot is None:
            log.warning("connection %s overflowed and has no snapshot; closing", target.id)
            self._close_later(target, CLOSE_POLICY)
            return False
        dropped = self._purge(target, queue)
        if not target.stale:
            log.info("connection %s fell behind; dropped %d queued messages", target.id, dropped)
            target.stale = True
        if not queue.full():
            queue.put_nowait(_RESYNC)  # wakes the writer even if everything queued was dropped
        return True

    @staticmethod
    def _purge(conn: Connection, queue: asyncio.Queue[QueueItem]) -> int:
        """Drop queued state/health/audit messages and markers; returns how many went."""
        items: list[QueueItem] = []
        while not queue.empty():
            items.append(queue.get_nowait())
        keep = [item for item in items if not isinstance(item, _DROPPABLE)]
        for item in keep:
            queue.put_nowait(item)
        conn.presence_queued = False
        return len(items) - len(keep)

    def _queue_presence(self, conn: Connection) -> None:
        """Ask the writer to send the current presence (at most one marker queued per connection)."""
        if conn.closed or conn.queue is None or conn.presence_queued or conn.stale:
            return  # already queued, or the writer sends presence right after its resync snapshot
        try:
            conn.queue.put_nowait(_PRESENCE)
        except asyncio.QueueFull:
            self._overflow(conn, conn.queue)  # presence follows the resync snapshot
            return
        conn.presence_queued = True

    def _presence_message(self) -> PresenceMsg:
        return PresenceMsg(connections=self.presence())

    async def _write_loop(self, conn: Connection, queue: asyncio.Queue[QueueItem]) -> None:
        """The connection's only sender: drains its queue onto the socket."""
        try:
            while True:
                item = await queue.get()
                if conn.stale:
                    conn.stale = False
                    if not await self._send_snapshot(conn):
                        return
                    if conn.kind == "admin" and not conn.presence_queued:
                        await conn.websocket.send_text(dump(self._presence_message()))
                if item is _PRESENCE:
                    conn.presence_queued = False
                    await conn.websocket.send_text(dump(self._presence_message()))
                elif not isinstance(item, _Marker):
                    await conn.websocket.send_text(dump(item))
        except asyncio.CancelledError:
            raise
        except Exception:  # the socket went away: the handler's receive loop unregisters it
            log.debug("connection %s: send failed", conn.id, exc_info=True)
            conn.closed = True

    async def _send_snapshot(self, conn: Connection) -> bool:
        if conn.snapshot is None:
            return True
        try:
            snapshot = conn.snapshot()
        except Exception:
            log.exception("connection %s: building the snapshot failed; closing", conn.id)
            conn.closed = True
            with contextlib.suppress(Exception):
                await conn.websocket.close(code=CLOSE_INTERNAL)
            return False
        await conn.websocket.send_text(dump(snapshot))
        return True

    async def _stop_writer(self, conn: Connection) -> None:
        writer = conn.writer
        if writer is None or writer.done() or writer is asyncio.current_task():
            return
        writer.cancel()
        await asyncio.wait([writer])  # never re-raises the writer's outcome; our own cancel still works

    def _close_later(self, conn: Connection, code: int) -> None:
        """Close from sync code (``send`` runs inside a fan-out): mark it now, close in a task."""
        conn.closed = True
        task = asyncio.create_task(self._close(conn, code), name=f"hub:close:{conn.id}")
        self._closers.add(task)
        task.add_done_callback(self._closers.discard)

    async def _close(self, conn: Connection, code: int, error: ErrorCode | None = None) -> None:
        """Stop the writer, optionally send a terminal ``error`` frame, close and forget the socket."""
        conn.closed = True
        await self._stop_writer(conn)
        await self._close_socket(conn, code, error)
        if self._forget(conn.id) is not None:
            self._publish_presence()

    async def _close_socket(self, conn: Connection, code: int, error: ErrorCode | None = None) -> None:
        """Send the optional ``error`` frame and close, giving up after ``close_timeout_s``."""
        try:
            async with asyncio.timeout(self.close_timeout_s):
                if error is not None:
                    await conn.websocket.send_text(dump(error_message(error)))
                await conn.websocket.close(code=code)
        except Exception:  # already closed, never fully accepted, or not reading (timeout)
            log.debug("closing %s failed", conn.id, exc_info=True)

    def _fan_out(self, message: ServerMessage, *, kind: ConnectionKind | None = None) -> None:
        for conn in list(self._connections.values()):
            if kind is None or conn.kind == kind:
                self.send(conn, message)

    # ------------------------------------------------------------------ Publisher (core.controls)
    def set_panel_controls(
        self,
        routes: Mapping[str, frozenset[str]],
        *,
        advanced_only: Mapping[str, frozenset[str]] | None = None,
        devices: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        """Per panel slug: every control its sockets may receive, the ones only an elevated
        advanced-page socket may receive, and the devices whose health it receives (None: all)."""
        self._routes = dict(routes)
        self._advanced_only = dict(advanced_only or {})
        self._devices = dict(devices) if devices is not None else None

    def _panel_gets(self, conn: Connection, control_id: str) -> bool:
        slug = conn.panel_slug or ""
        if control_id not in self._routes.get(slug, ()):
            return False
        if control_id not in self._advanced_only.get(slug, ()):
            return True
        return self._advanced_now(conn)

    @staticmethod
    def _advanced_now(conn: Connection) -> bool:
        """An advanced-page panel socket that is elevated right now (never cached)."""
        if conn.section is not Section.ADVANCED or conn.advanced_ok is None:
            return False
        try:
            return conn.advanced_ok()
        except Exception:
            log.exception("connection %s: the elevation check failed", conn.id)
            return False

    def publish_state(
        self,
        control_id: str,
        state: ControlState,
        *,
        broken: bool = False,
        view: PanelView | None = None,
    ) -> None:
        """Fan a state change out to admin sockets and to the panel sockets that may see the control
        (see the module docstring); panels get a broken control's error as ``Needs setup``.

        ``view(slug, advanced)`` (scene groups) is the state as one panel viewer may see it: a look its
        placement hides is neither named nor keyed (``core.looks.panel_view``). Each panel socket gets
        the view of its own placement — the advanced one only while it is an advanced-page socket that
        is elevated now (``advanced_ok``, checked live) — built once per (panel, section) per push."""
        message = state_message(control_id, state)
        built: dict[tuple[str, bool], StateMsg] = {}

        def public(conn: Connection) -> StateMsg:
            slug = conn.panel_slug or ""
            advanced = view is not None and conn.section is Section.ADVANCED and self._advanced_now(conn)
            key = (slug, advanced)
            found = built.get(key)
            if found is None:
                shown = view(slug, advanced) if view is not None else state
                if broken and shown.error:
                    shown = replace(shown, error=NEEDS_SETUP)
                found = built[key] = message if shown is state else state_message(control_id, shown)
            return found

        for conn in list(self._connections.values()):
            if conn.kind == "admin":
                self.send(conn, message)
            elif self._panel_gets(conn, control_id):
                self.send(conn, public(conn))

    def publish_health(self, device_id: str, health: DeviceHealth) -> None:
        """Fan a device health change out to admin sockets (with ``detail``) and to the panel sockets
        whose panel uses the device (without it)."""
        full = health_message(device_id, health)
        bare = health_message(device_id, health, include_detail=False)
        for conn in list(self._connections.values()):
            if conn.kind == "admin":
                self.send(conn, full)
            elif self._devices is None or device_id in self._devices.get(conn.panel_slug or "", ()):
                self.send(conn, bare)

    def publish_reload(self, panel_slug: str | None = None) -> None:
        """Tell one panel's sockets (or all panel sockets) to reload."""
        for conn in self.connections(kind="panel", panel_slug=panel_slug):
            self.send(conn, ReloadMsg())

    def reload_panels_connected_before(
        self, before: float, *, skip: Callable[[Connection], bool] = lambda _c: False
    ) -> tuple[int, int]:
        """The nightly reload (architecture §14.3): tell every panel socket opened before ``before``
        (``clock.time()``) to reload, except those ``skip`` keeps (a live PIN elevation — never pull the
        advanced page from under someone). Sockets opened later (the reloaded pages coming back) are
        left alone, so the caller can retry the skipped ones without reloading anything twice.
        Returns ``(reloaded, skipped)``."""
        reloaded = skipped = 0
        for conn in self.connections(kind="panel"):
            if conn.connected_at >= before:
                continue
            if skip(conn):
                skipped += 1
                continue
            self.send(conn, ReloadMsg())
            reloaded += 1
        return reloaded, skipped

    def publish_theme(self, panel_slug: str, mode: Theme) -> None:
        """Push a panel's new stored theme to its sockets."""
        message = ThemeMsg(mode=mode)
        for conn in self.connections(kind="panel", panel_slug=panel_slug):
            self.send(conn, message)

    # ------------------------------------------------------------------ auth fan-outs
    def publish_elevation_end(self, elev_hash: str) -> None:
        """Send ``elevation {active: false}`` to the sockets that carried this elevation."""
        message = ElevationMsg(active=False)
        for conn in list(self._connections.values()):
            if conn.elev_hash is not None and conn.elev_hash == elev_hash:
                self.send(conn, message)

    def publish_audit(self, records: Sequence[AuditRecord]) -> None:
        """Admin live audit tail."""
        if not records or not any(c.kind == "admin" for c in self._connections.values()):
            return
        entries = [
            AuditEntryPayload(
                id=r.id,
                ts=utc_iso(r.ts),
                actor_type=str(r.actor_type),
                actor_id=r.actor_id,
                action=r.action,
                target=r.target,
                detail=dict(r.detail),
            )
            for r in records
        ]
        self._fan_out(AuditMsg(entries=entries), kind="admin")

    def _publish_presence(self) -> None:
        for conn in list(self._connections.values()):
            if conn.kind == "admin":
                self._queue_presence(conn)

    async def close_token(self, token_id: str, *, code: int = CLOSE_UNAUTHORIZED) -> int:
        """Close every socket opened with a (now revoked) panel token; returns the count."""
        return await self._close_where(lambda c: c.token_id == token_id, code, "revoked")

    async def close_session(self, session_hash: str, *, code: int = CLOSE_UNAUTHORIZED) -> int:
        """Close every socket opened with a (now revoked) login session."""
        return await self._close_where(lambda c: c.session_hash == session_hash, code, "unauthorized")

    async def close_user(self, user_id: int, *, code: int = CLOSE_UNAUTHORIZED) -> int:
        """Close every socket of a user (disabled, deleted, password changed)."""
        return await self._close_where(lambda c: c.user_id == user_id, code, "unauthorized")

    async def close_panel(
        self,
        panel_slug: str,
        *,
        keep: Callable[[Connection], bool] | None = None,
        code: int = CLOSE_UNAUTHORIZED,
    ) -> int:
        """Close a panel's sockets (except those ``keep`` accepts) after its access was tightened, or
        the panel was renamed or deleted: they must authorize again. Returns the count."""
        return await self._close_where(
            lambda c: c.kind == "panel" and c.panel_slug == panel_slug and not (keep is not None and keep(c)),
            code,
            "unauthorized",
        )

    async def close_panels(
        self, slugs: Iterable[str] | None = None, *, code: int = CLOSE_SERVICE_RESTART
    ) -> int:
        """Close the panel sockets of ``slugs`` (every panel socket when None); returns the count.

        For a change to how kiosks are authorized (panel access mode, allowlist, panel removed): with
        1012 (default) the client reconnects and its handshake is checked under the new rules; with
        4401 (a removed panel) it also gets the terminal ``revoked`` frame."""
        wanted = None if slugs is None else frozenset(slugs)
        doomed = [
            c
            for c in self._connections.values()
            if c.kind == "panel" and (wanted is None or c.panel_slug in wanted)
        ]
        for conn in doomed:
            conn.closed = True
        error: ErrorCode | None = "revoked" if code == CLOSE_UNAUTHORIZED else None
        await asyncio.gather(*(self._close(c, code, error) for c in doomed), return_exceptions=True)
        return len(doomed)

    async def _close_where(self, match: Callable[[Connection], bool], code: int, error: ErrorCode) -> int:
        doomed = [c for c in self._connections.values() if match(c)]
        for conn in doomed:
            conn.closed = True
        await asyncio.gather(*(self._close(c, code, error) for c in doomed), return_exceptions=True)
        return len(doomed)

    async def close_all(self, *, code: int = CLOSE_SERVICE_RESTART) -> None:
        """Server shutdown: close every socket with 1012 so clients reconnect — concurrently, each
        bounded by ``close_timeout_s``."""
        doomed = list(self._connections.values())
        self._connections.clear()
        for conn in doomed:
            conn.closed = True

        async def shut(conn: Connection) -> None:
            await self._stop_writer(conn)
            await self._close_socket(conn, code)

        await asyncio.gather(*(shut(c) for c in doomed), return_exceptions=True)
        closers = list(self._closers)
        if closers:
            await asyncio.gather(*closers, return_exceptions=True)
