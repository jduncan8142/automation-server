"""``qlcplus.ws``: QLC+ web/WebSocket API client (architecture §5.4).

Productionizes ``docs/research/qlcplus-proto/qlcplus_client.py``:

- ``websockets.asyncio.client.connect(url, additional_headers=Basic, ping_interval=None,
  compression=None, open_timeout=5, proxy=None)``; a hand-written reconnect loop with full-jitter
  backoff 0.5 → 30 s (:mod:`automation_server.drivers.common.backoff`), reset after a session that
  lasted 30 s; 401 → Health ERROR "bad credentials", and it keeps retrying. The URL path must be
  ``/qlcplusWS``: QLC+ 4.x answers every other path with its Virtual Console page, and each such
  fetch wires another copy of the widget and Grand Master pushes;
- one outstanding ``QLC+API`` request under a lock, matched by command name, 3 s timeout (a timeout
  closes the socket and the reconnect resyncs). QLC+ has no request ids but answers in request
  order, so a request whose caller gave up (cancelled) after it was sent is remembered as an
  *orphan* and its late reply is dropped instead of answering the next request with the same name;
- replies are applied in **reader order**: a ``getFunctionStatus`` reply updates the known state the
  moment the reader sees it, so a ``FUNCTION`` push that follows it on the socket always wins, and
  callers report the newest known state rather than the raw reply;
- integers only on the wire (:mod:`automation_server.drivers.qlcplus.protocol`);
- heartbeat ``getFunctionsNumber`` every 5 s. The catalog is refreshed when the count differs from the
  count the last list was fetched at, on every 12th beat, or after a push named an unknown id;
- resync after every connect: function list (cross-checked against ``getFunctionsNumber``) →
  resolve names → ``getFunctionStatus`` for watched functions → re-assert the Grand Master if a value
  is held. Name resolution starts from scratch each session, so pushes that arrive before the list
  (after a restart that renumbered ids) are never mapped through the previous session's ids;
- a function list that changes inside a live session (a project load or an edit) is re-synced and
  then surfaced as a brief DEGRADED "QLC+ project changed" → ONLINE health blip, so ``reassert_on``
  controls (the seed's Grand Master over OSC) and the post-ONLINE ``read()`` run as on a reconnect;
- addresses (:data:`ADDRESS_RE`): ``function:<name>`` / ``function#<id>`` (RECALL, READ) and ``gm``
  (LEVEL, ``round(v·255)`` clamped). ``stop-group`` and ``widget:<caption>`` are deferred past v1;
- recall starts the target, then sends a stop to every other member of ``group``. QLC+ stops a
  function only if it is running (QLC+ research §2.8), so exclusivity never depends on cached state
  (start first so the functions' own fades cross). Starting a function that is already running is
  harmless, so the driver sets ``idempotent_recall`` (the main screen may re-apply a look). A member
  that cannot be resolved (bad address, missing, renamed or duplicate name, unreadable list) is never
  skipped quietly: everything else is still sent, the member becomes a binding error, and the recall
  raises :class:`~automation_server.drivers.base.RecallIncomplete`. So does a socket that drops after
  the start but before every stop went out; the stops still owed are remembered with their target
  and the function list of the time. Right after the next connect's function list (before its status
  reads) the target's status is read first, and the owed stops go out only if the target is still
  Running — otherwise someone has moved on and they are dropped (logged). They are also dropped when
  the function list changed (a project reload), for addresses nothing binds any more
  (:meth:`QlcWsDriver.command_points` after a reload), and one by one when a newer recall's target or
  group covers the address (the newer recall started or stopped it itself);
- command-only look addresses (``command_points``, not only watched ones) are resolved at every
  function-list load, so a look whose function is missing, renamed or duplicated is a binding error
  ("Needs setup") before the show, not when someone picks another look;
- ``FUNCTION|id|Running/Stopped`` pushes → confirmed PointEvents for watched functions only, emitted
  on change; chaser children and other unwatched functions are tracked but never reported;
- the Grand Master is write-only on 4.x: the driver holds the last value it was told to send and
  re-asserts it after a reconnect or a catalog change; writes are reported (when ``gm`` is watched)
  with ``confirmed=False``, and :meth:`QlcWsDriver.can_confirm` says so per address. A ``GM_VALUE``
  push (QLC+ 5, or 4.x after someone opened QLC+'s own web page) is reported confirmed and is what
  ``read("gm")`` returns, but it does not replace the held value: the server owns the GM (§6.2
  re-sends the last *commanded* value), and QLC+ 5 also pushes the 255 it resets to on a project load;
- duplicate/missing names and ``|`` in names become binding errors
  (``BaseDriver._emit_binding_error``); the driver never guesses. An unreadable function list also
  makes the device DEGRADED (logged once per episode, re-fetched on the normal refresh rules);
- never fetches ``GET /`` and never sends ``QLC+SYS``, ``QLC+IO``, ``QLC+CMD``, ``loadProject``,
  ``getWidgetSubIdList`` or ``isProjectLoaded``.

The password comes from the device's ``secret`` reference (``DriverContext.secret``), never config; a
secret needs a ``username``. Without a username the driver connects unauthenticated, logs a warning
and says so in the health detail (QLC+ without ``--web-auth`` lets anyone on the LAN reboot it).
websockets logs handshake headers at DEBUG level, so it gets a logger that never enables DEBUG and the
``Authorization`` header cannot reach a log.

**Timing** (heartbeat, request timeout, backoff) runs on the driver's :class:`~automation_server.clock.Clock`
so tests step it with ``FakeClock``; the TCP/WebSocket handshake (``open_timeout``), the close
handshake and the final Grand Master flush in :meth:`QlcWsDriver.stop` use real time.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import logging
import re
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, ClassVar, Final
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI

from automation_server.drivers.base import (
    AddressKind,
    BaseDriver,
    Capability,
    DeviceUnavailable,
    DiscoveredPoint,
    DriverConfigError,
    DriverContext,
    Health,
    InvalidAddress,
    PointEvent,
    PointValue,
    RecallIncomplete,
    Sink,
)
from automation_server.drivers.common.backoff import Backoff, Jitter
from automation_server.drivers.common.coalesce import Coalescer
from automation_server.drivers.qlcplus.protocol import (
    GM_MAX,
    ApiReply,
    FunctionPush,
    GmPush,
    QlcProtocolError,
    api_request,
    gm_command,
    level_to_gm,
    parse_count,
    parse_frame,
    parse_function_list,
    parse_function_status,
    resolve_function,
    set_function_status,
)

__all__ = ["ADDRESS_RE", "GM_ADDRESS", "WS_PATH", "QlcRequestTimeout", "QlcWsConfig", "QlcWsDriver"]

log = logging.getLogger(__name__)

ADDRESS_RE: Final[dict[AddressKind, re.Pattern[str]]] = {
    AddressKind.RECALL: re.compile(r"^(function:[^|\x00-\x1f]{1,100}|function#\d{1,6})$"),
    AddressKind.LEVEL: re.compile(r"^gm$"),
}
GM_ADDRESS: Final = "gm"
WS_PATH: Final = "/qlcplusWS"
"""The only path QLC+ upgrades to a WebSocket; every other path serves (and re-wires) its VC page."""
HEALTHY_SESSION_S: Final = 30.0
"""A session at least this long resets the reconnect backoff."""
CLOSE_TIMEOUT_S: Final = 2.0
MAX_FRAME_BYTES: Final = 4 * 2**20
CATALOG_CHANGED: Final = "QLC+ project changed: re-synced"
UNAUTHENTICATED: Final = "no authentication: start QLC+ with --web-auth and set a username"


class QlcRequestTimeout(TimeoutError):
    """QLC+ did not answer a ``QLC+API`` request in time (the socket is being recycled)."""


class _NoDebugLogger(logging.LoggerAdapter):
    """websockets logs every handshake header, including ``Authorization``, at DEBUG level. This
    adapter reports DEBUG as disabled (websockets checks once per connection), so credentials never
    reach a log even with ``--verbose``."""

    def isEnabledFor(self, level: int) -> bool:
        return level > logging.DEBUG and self.logger.isEnabledFor(level)


_WS_LOGGER: Final = _NoDebugLogger(logging.getLogger(f"{__name__}.websocket"), {})


@dataclass(frozen=True, slots=True)
class _Request:
    """A ``QLC+API`` request on the wire: what its reply answers and, for status reads, which id."""

    command: str
    function_id: int | None


@dataclass(frozen=True, slots=True)
class _Owed:
    """Stops a recall could not send before the socket dropped."""

    serial: int
    target: str
    """The address the recall started (the stops are sent only while it is still running)."""
    members: tuple[str, ...]
    """Group member addresses still to stop (removed one by one as newer recalls cover them)."""
    catalog: dict[int, str] | None
    """The function list when they were owed (a different list now: a project reload, drop them)."""


@dataclass(frozen=True, slots=True)
class _Pending:
    request: _Request
    future: asyncio.Future[tuple[str, ...]]


class QlcWsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str = Field(pattern=r"^wss?://[^\s]+$", max_length=300)
    """``ws://<host>:9999/qlcplusWS``: exactly that path, no credentials and no query string."""
    username: str | None = Field(None, max_length=64, pattern=r"^[^:\s]+$")
    """Level-20 account in QLC+'s password file; the password is the device's ``secret``."""
    request_timeout_s: float = Field(3.0, gt=0, le=30)
    heartbeat_s: float = Field(5.0, gt=0, le=60)
    backoff_min_s: float = Field(0.5, gt=0)
    backoff_max_s: float = Field(30.0, gt=0)
    catalog_refresh_beats: int = Field(12, ge=1, le=10_000)
    """Refresh the function list every N heartbeats even when the count is unchanged."""
    open_timeout_s: float = Field(5.0, gt=0, le=60)
    level_hz: float = Field(30.0, gt=0, le=60)
    """Grand Master write rate (latest value wins; the final value is always sent)."""

    @field_validator("url")
    @classmethod
    def _qlc_websocket_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if "@" in parts.netloc:
            raise ValueError("put the password in the device's secret, not in the URL")
        if parts.query or parts.fragment:
            raise ValueError("QLC+ only accepts the bare /qlcplusWS path (no query string)")
        if parts.path != WS_PATH:
            raise ValueError(
                f"the URL path must be {WS_PATH} (QLC+ answers any other path with its web page, "
                "and every such request adds duplicate push wiring)"
            )
        return url

    @model_validator(mode="after")
    def _backoff_order(self) -> QlcWsConfig:
        if self.backoff_max_s < self.backoff_min_s:
            raise ValueError("backoff_max_s must be >= backoff_min_s")
        return self


class QlcWsDriver(BaseDriver):
    kind: ClassVar[str] = "qlcplus.ws"
    config_model: ClassVar[type[BaseModel]] = QlcWsConfig
    icon: ClassVar[str] = "activity"
    address_hints: ClassVar[Mapping[AddressKind, str]] = {
        AddressKind.RECALL: "A QLC+ function: function:<name> or function#<id> (pick from the list)",
        AddressKind.LEVEL: "gm: the QLC+ Grand Master (write-only; the server re-asserts it)",
        AddressKind.MUTE: "QLC+ has no mutes",
    }

    def describe_endpoint(self) -> str:
        config = self.config
        return config.url if isinstance(config, QlcWsConfig) else ""

    base_capabilities: ClassVar[Capability] = (
        Capability.RECALL | Capability.LEVEL | Capability.READ | Capability.SUBSCRIBE
        | Capability.HEALTH | Capability.DISCOVER
    )  # fmt: skip
    idempotent_recall = True
    """Starting a running function changes nothing (QLC+ research §2.8); the stops go out again."""

    def __init__(self, device_id: str, config: BaseModel, context: DriverContext | None = None) -> None:
        super().__init__(device_id, config, context)
        if not isinstance(config, QlcWsConfig):
            raise DriverConfigError(f"{self.kind} needs a QlcWsConfig, got {type(config).__name__}")
        if self.context.secret and config.username is None:
            raise DriverConfigError(
                f"{self.kind}: a password (secret) is set but no username; set the QLC+ level-20 account"
            )
        self._cfg = config
        self._ws: ClientConnection | None = None
        self._lock: asyncio.Lock | None = None
        self._pending: _Pending | None = None
        self._orphans: deque[_Request] = deque()
        """Requests sent on this socket whose caller gave up before the reply (oldest first)."""
        self._session_ok = False
        self._catalog_loaded = False
        """True once this session has fetched the function list (readable or not)."""
        self._catalog: dict[int, str] | None = {}
        """Function id → name; ``None`` while the list is unreadable (a name contains ``|``)."""
        self._catalog_count: int | None = None
        """``getFunctionsNumber`` when the list was last fetched (compared by the heartbeat)."""
        self._catalog_suspect = False
        """A push or reply named an id the catalog lacks: refresh on the next heartbeat."""
        self._list_error: str | None = None
        """Why the list is unreadable (logged once per episode)."""
        self._status: dict[int, bool] = {}
        """Known running state by function id (pushes and status replies), for every function."""
        self._resolved: dict[str, int] = {}
        """Watched function address → id (rebuilt from the catalog in each session)."""
        self._reported: dict[str, tuple[PointValue, bool]] = {}
        """Last emitted ``(value, confirmed)`` per address (pushes are deduplicated)."""
        self._gm_held: int | None = None
        """The Grand Master value the server last sent (re-asserted after a reconnect/project load)."""
        self._gm_pushed: int | None = None
        """The last ``GM_VALUE`` push seen since our last write (QLC+ 5, or 4.x after a VC page fetch)."""
        self._coalescer: Coalescer[str, int] | None = None
        self._owed: list[_Owed] = []
        """Stops dropped connections owed (module docstring), oldest first."""
        self._owed_serial = itertools.count(1)
        self._recall_errors: set[str] = set()
        """Group members a recall reported as binding errors that neither ``watch()`` nor
        ``command_points()`` names; re-checked on every catalog refresh and cleared once they resolve."""

    # ------------------------------------------------------------------ protocol
    def check_address(self, address: str, kind: AddressKind) -> None:
        pattern = ADDRESS_RE.get(kind)
        if pattern is None or not pattern.fullmatch(address):
            raise InvalidAddress(f"qlcplus.ws: {address!r} is not a valid {kind} address")

    def can_confirm(self, address: str) -> bool:
        """Whether a command to ``address`` is ever confirmed by the device. ``gm`` is write-only on
        QLC+ 4.x, so its writes stay ``confirmed=False`` (assumed); function state is confirmed by
        ``FUNCTION`` pushes. A hint for ``ControlService`` §7.3 step 5, which otherwise infers PENDING
        from the device-wide READ|SUBSCRIBE capabilities."""
        return address != GM_ADDRESS

    @property
    def connected(self) -> bool:
        """True while a session is up and resynced."""
        return self._session_ok

    async def start(self, sink: Sink) -> None:
        await super().start(sink)
        if self._cfg.username is None:
            log.warning("%s: connecting to QLC+ without authentication (%s)", self.device_id, UNAUTHENTICATED)
        self._lock = asyncio.Lock()
        self._coalescer = Coalescer(
            self._send_gm, interval=1.0 / self._cfg.level_hz, clock=self.clock, name=f"{self.device_id}:gm"
        )
        self._spawn(self._run(), name=f"{self.kind}:{self.device_id}:connection")

    async def stop(self) -> None:
        coalescer, self._coalescer = self._coalescer, None
        if coalescer is not None:
            try:  # the final Grand Master value still goes out while the socket is open
                await asyncio.wait_for(coalescer.flush(), CLOSE_TIMEOUT_S)
            except TimeoutError:
                log.warning("%s: could not send the final Grand Master value before stopping", self.device_id)
            await coalescer.aclose(flush=False)
        await super().stop()
        self._end_session()

    def watch(self, points: Mapping[str, AddressKind]) -> None:
        super().watch(points)
        if self._ws is None or not self._catalog_loaded:
            return  # resolved by the next resync
        stale = self._resolve_watched()
        if stale:
            self._spawn(self._read_statuses_quietly(stale), name=f"{self.kind}:{self.device_id}:status")

    def command_points(self, points: Mapping[str, AddressKind]) -> None:
        """Every address the server sends commands to (``drivers.base``): command-only looks are
        resolved like watched ones (now when connected, else at the next function list), and owed stops
        for addresses nothing binds any more are dropped."""
        super().command_points(points)
        bound = set(points)
        for owed in list(self._owed):
            if owed.target not in bound:
                self._drop_owed(owed, "its looks are no longer bound")
            else:
                self._narrow_owed(owed, bound.__contains__, why="its looks are no longer bound")
        if self._ws is not None and self._catalog_loaded:
            self._resolve_watched()

    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None:
        """Start ``address``, then stop every other ``group`` member (a no-op in QLC+ for a member
        that is not running).

        Raises ``DeviceUnavailable`` when nothing was sent (not connected, or the target itself cannot
        be resolved) and :class:`RecallIncomplete` when the target was started but some members may
        still be running: they could not be resolved (each becomes a binding error), or the socket
        dropped before their stop went out (those stops are owed to the next connect)."""
        self.check_address(address, AddressKind.RECALL)
        target = self._resolve_for_command(address)
        others: list[tuple[str, int]] = []
        unresolved: list[str] = []
        for member in dict.fromkeys(group):
            if member == address:
                continue
            function_id, error = self._resolve_member(member)
            if function_id is None:
                unresolved.append(member)
                if member not in self.watched:  # watched ones are reported by the resync already
                    self._recall_errors.add(member)
                    self._emit_binding_error(member, error)
                continue
            if function_id != target and function_id not in {fid for _, fid in others}:
                others.append((member, function_id))
        await self._send(set_function_status(target, True))
        self._supersede_owed({address, *group})  # this recall started or stops them itself
        for index, (_member, function_id) in enumerate(others):
            try:
                await self._send(set_function_status(function_id, False))
            except DeviceUnavailable as exc:
                owed = tuple(m for m, _ in others[index:])
                catalog = dict(self._catalog) if self._catalog is not None else None
                self._owed.append(_Owed(next(self._owed_serial), address, owed, catalog))
                log.warning(
                    "%s: the connection dropped after starting %s; %d stop(s) owed to the next connect: %s",
                    self.device_id,
                    address,
                    len(owed),
                    ", ".join(owed),
                )
                raise RecallIncomplete(
                    f"QLC+ connection dropped after the start; stops owed: {', '.join(owed)}",
                    started=True,
                    unstopped=[*owed, *unresolved],
                ) from exc
        if unresolved:
            log.warning("%s: recall of %s could not stop %s", self.device_id, address, ", ".join(unresolved))
            raise RecallIncomplete(
                f"could not stop {', '.join(unresolved)} (not found in QLC+)",
                started=True,
                unstopped=unresolved,
            )

    def _resolve_member(self, member: str) -> tuple[int | None, str | None]:
        """``(function id, None)`` for a resolvable group member, else ``(None, reason)``."""
        if not ADDRESS_RE[AddressKind.RECALL].fullmatch(member):
            return None, f"{member!r} is not a QLC+ function address"
        resolved = self._resolved.get(member)
        if resolved is not None:
            return resolved, None
        result = resolve_function(member, self._catalog)
        return result.function_id, result.error

    async def set_level(self, address: str, value: float) -> None:
        """``gm``: send ``GM_VALUE|round(value·255)`` (coalesced) and hold it for re-assertion."""
        self.check_address(address, AddressKind.LEVEL)
        if self._ws is None or self._coalescer is None:
            raise DeviceUnavailable("QLC+ web API is not connected")
        gm = level_to_gm(value)
        self._gm_held = gm
        self._gm_pushed = None
        self._coalescer.submit(GM_ADDRESS, gm)

    async def read(self, address: str) -> PointEvent | None:
        if address == GM_ADDRESS:
            if self._gm_pushed is not None:
                return PointEvent(self.device_id, GM_ADDRESS, self._gm_pushed / GM_MAX, confirmed=True)
            if self._gm_held is None:
                return None
            return PointEvent(self.device_id, GM_ADDRESS, self._gm_held / GM_MAX, confirmed=False)
        if not ADDRESS_RE[AddressKind.RECALL].fullmatch(address) or not self._catalog_loaded:
            return None
        function_id = self._resolved.get(address)
        if function_id is None:
            function_id = resolve_function(address, self._catalog).function_id
        if function_id is None:
            return None
        try:
            await self._request("getFunctionStatus", function_id)  # applied in reader order
        except (DeviceUnavailable, QlcRequestTimeout, QlcProtocolError):
            return None
        running = self._status.get(function_id)  # the reply, or a push that followed it
        if running is None:
            return None
        return PointEvent(self.device_id, address, running, confirmed=True)

    async def discover(self) -> list[DiscoveredPoint]:
        """Every QLC+ function (address, name, type) plus the Grand Master."""
        try:
            count = parse_count(await self._request("getFunctionsNumber"))
            catalog = parse_function_list(await self._request("getFunctionsList"), expected=count)
            types = {fid: await self._function_type(fid) for fid in sorted(catalog)}
        except QlcProtocolError as exc:
            raise DeviceUnavailable(str(exc)) from exc
        except QlcRequestTimeout as exc:
            raise DeviceUnavailable("QLC+ did not answer") from exc
        counts = Counter(catalog.values())
        points = [
            DiscoveredPoint(
                GM_ADDRESS,
                AddressKind.LEVEL,
                "Grand Master",
                group="Grand Master",
                detail="write-only on QLC+ 4.x: the server holds and re-asserts the value",
            )
        ]
        for function_id, name in sorted(catalog.items()):
            address = f"function:{name}"
            if counts[name] > 1 or not ADDRESS_RE[AddressKind.RECALL].fullmatch(address):
                address = f"function#{function_id}"
            points.append(
                DiscoveredPoint(
                    address, AddressKind.RECALL, name, group=types[function_id], detail=f"id {function_id}"
                )
            )
        return points

    # ------------------------------------------------------------------ connection loop
    async def _run(self) -> None:
        cfg = self._cfg
        backoff = Backoff(base=cfg.backoff_min_s, cap=cfg.backoff_max_s, jitter=Jitter.FULL)
        while True:
            started = self.clock.monotonic()
            status, detail = await self._connect_once()
            self._set_health(status, detail)
            if self.clock.monotonic() - started >= HEALTHY_SESSION_S:
                backoff.reset()
            delay = backoff.next()
            log.debug("%s: reconnecting in %.2f s", self.device_id, delay)
            await self.clock.sleep(delay)

    async def _connect_once(self) -> tuple[Health, str]:
        """One connection attempt and, if it opens, one session. Returns the health to report next."""
        cfg = self._cfg
        try:
            async with connect(
                cfg.url,
                additional_headers=self._auth_headers(),
                ping_interval=None,  # QLC+ 4.13 never answers pings; the heartbeat is getFunctionsNumber
                compression=None,  # Qt never negotiates permessage-deflate
                open_timeout=cfg.open_timeout_s,
                proxy=None,  # a LAN device connection must not follow *_proxy environment variables
                close_timeout=CLOSE_TIMEOUT_S,
                max_size=MAX_FRAME_BYTES,
                logger=_WS_LOGGER,
            ) as ws:
                await self._session(ws)
            return Health.OFFLINE, "QLC+ closed the connection"
        except InvalidStatus as exc:
            return self._refused(exc.response.status_code)
        except InvalidURI:
            return Health.ERROR, "invalid URL"
        except QlcRequestTimeout:
            return Health.OFFLINE, "QLC+ stopped answering (request timed out)"
        except QlcProtocolError as exc:
            return Health.OFFLINE, f"unexpected reply from QLC+: {exc}"
        except (ConnectionClosed, DeviceUnavailable):
            return Health.OFFLINE, "connection lost"
        except InvalidHandshake as exc:
            return Health.OFFLINE, f"handshake failed: {exc}"
        except (OSError, TimeoutError) as exc:
            return Health.OFFLINE, f"cannot connect: {str(exc) or type(exc).__name__}"
        except Exception:
            log.exception("%s: unexpected error in the QLC+ connection", self.device_id)
            return Health.OFFLINE, "unexpected error (see the server log)"
        finally:
            self._end_session()

    def _refused(self, status_code: int) -> tuple[Health, str]:
        if status_code in (401, 403):
            if self._cfg.username is None:
                hint = " (no username configured)"
            elif not self.context.secret:
                hint = " (no password configured)"
            else:
                hint = ""
            return Health.ERROR, f"bad credentials{hint}"
        if status_code == 404:
            return Health.ERROR, "QLC+ web API not found at this URL (HTTP 404)"
        if 200 <= status_code < 400:  # a web page instead of an upgrade: not QLC+'s WebSocket endpoint
            return Health.ERROR, f"not the QLC+ WebSocket endpoint (HTTP {status_code})"
        return Health.OFFLINE, f"QLC+ refused the connection (HTTP {status_code})"

    def _auth_headers(self) -> dict[str, str] | None:
        if self._cfg.username is None:
            return None
        token = base64.b64encode(f"{self._cfg.username}:{self.context.secret or ''}".encode()).decode("ascii")
        return {"Authorization": f"Basic {token}"}

    async def _session(self, ws: ClientConnection) -> None:
        self._ws = ws
        self._status.clear()
        self._resolved = {}  # ids may have changed while we were away: resolve from this session's list
        self._reported.clear()  # the first resync of a session reports every watched point
        self._orphans.clear()
        self._catalog_loaded = False
        self._catalog_suspect = False
        self._gm_pushed = None
        reader = asyncio.create_task(self._reader(ws), name=f"{self.device_id}:reader")
        tasks: set[asyncio.Task[Any]] = {reader}
        try:
            await self._refresh_catalog(force_status=True)
            if self._gm_held is not None:
                await self._send(gm_command(self._gm_held))  # QLC+ resets the GM to 255 on load
            self._session_ok = True
            self._set_health(*self._online_health())
            tasks.add(asyncio.create_task(self._heartbeat(), name=f"{self.device_id}:heartbeat"))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if not task.cancelled() and (exc := task.exception()) is not None:
                    raise exc
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _end_session(self) -> None:
        self._ws = None
        self._session_ok = False
        self._catalog_loaded = False
        self._orphans.clear()
        self._fail_pending(DeviceUnavailable("QLC+ connection closed"))

    def _online_health(self) -> tuple[Health, str]:
        if self._catalog is None:
            return Health.DEGRADED, "function list unreadable: a QLC+ function name contains '|'"
        if self._cfg.username is None:
            return Health.ONLINE, UNAUTHENTICATED
        return Health.ONLINE, ""

    async def _heartbeat(self) -> None:
        cfg = self._cfg
        beats = 0
        while True:
            await self.clock.sleep(cfg.heartbeat_s)
            beats += 1
            count = parse_count(await self._request("getFunctionsNumber"))
            suspect, self._catalog_suspect = self._catalog_suspect, False
            if suspect or count != self._catalog_count or beats % cfg.catalog_refresh_beats == 0:
                if await self._refresh_catalog(force_status=False, count=count):
                    if self._gm_held is not None:
                        await self._send(gm_command(self._gm_held))  # a project (re)load resets the GM
                    # Surface the change like a reconnect: ControlService runs reassert_on and read()
                    # on the transition back to ONLINE (architecture §6.2, §7.2).
                    self._set_health(Health.DEGRADED, CATALOG_CHANGED)
                self._set_health(*self._online_health())

    # ------------------------------------------------------------------ catalog and state
    async def _refresh_catalog(self, *, force_status: bool, count: int | None = None) -> bool:
        """Fetch the function list, re-resolve watched names and read the status of every watched
        function whose id is new (all of them when ``force_status`` or the list changed).
        Returns True when the list changed (always False for the first fetch of a session)."""
        catalog, count, error = await self._fetch_catalog(count)
        if error != self._list_error:
            if error is not None:
                log.warning("%s: %s", self.device_id, error)
            else:
                log.info("%s: the QLC+ function list is readable again", self.device_id)
            self._list_error = error
        changed = self._catalog_loaded and catalog != self._catalog
        self._catalog = catalog
        self._catalog_count = count
        self._catalog_loaded = True
        if catalog is not None:
            for function_id in [fid for fid in self._status if fid not in catalog]:
                del self._status[function_id]
        stale = self._resolve_watched()
        if force_status and self._owed:
            await self._send_owed_stops()  # before the statuses are read and reported
        await self._read_statuses(set(self._resolved.values()) if force_status or changed else stale)
        return changed

    def _supersede_owed(self, covered: set[str]) -> None:
        """A recall went out for ``covered`` (its target and group): it started or stops those
        addresses itself, so no owed stop for them may follow it."""
        for owed in list(self._owed):
            self._narrow_owed(owed, lambda member: member not in covered)

    def _narrow_owed(self, owed: _Owed, keep: Callable[[str], bool], *, why: str | None = None) -> None:
        """Keep only the members of ``owed`` that ``keep`` accepts; an owed stop left with none is
        dropped (logged with ``why`` when given, else silently: nothing is owed any more)."""
        members = tuple(m for m in owed.members if keep(m))
        if not members:
            if why is not None:
                self._drop_owed(owed, why)
            else:
                self._owed.remove(owed)
        elif members != owed.members:
            self._owed[self._owed.index(owed)] = replace(owed, members=members)

    def _drop_owed(self, owed: _Owed, why: str) -> None:
        if owed in self._owed:
            self._owed.remove(owed)
            log.warning(
                "%s: dropped %d owed stop(s) of %s: %s", self.device_id, len(owed.members), owed.target, why
            )

    def _current_owed(self, owed: _Owed) -> _Owed | None:
        """``owed`` as it is now (newer recalls may have narrowed it), or None when it is gone."""
        return next((o for o in self._owed if o.serial == owed.serial), None)

    async def _send_owed_stops(self) -> None:
        """Send the stops dropped connections owed (module docstring): only while the function list is
        the one they were owed under, and only after reading that the target still runs. A member a
        newer recall covered meanwhile (even while these go out) is skipped; one that no longer
        resolves is logged and dropped."""
        for owed in list(self._owed):
            if owed not in self._owed:
                continue
            if self._catalog is None or owed.catalog != self._catalog:
                self._drop_owed(owed, "the QLC+ function list changed (project reloaded)")
                continue
            target, error = self._resolve_member(owed.target)
            if target is None:
                self._drop_owed(owed, f"the target cannot be resolved ({error})")
                continue
            await self._request("getFunctionStatus", target)  # applied by the reader
            current = self._current_owed(owed)
            if current is None:
                continue  # a newer recall covered every member while we asked
            if self._status.get(target) is not True:
                self._drop_owed(current, "the target is no longer running (someone moved on)")
                continue
            sent = 0
            for member in current.members:
                latest = self._current_owed(owed)
                if latest is None or member not in latest.members:
                    continue  # covered by a newer recall meanwhile
                function_id, error = self._resolve_member(member)
                if function_id is None:
                    log.warning("%s: owed stop for %s not sent: %s", self.device_id, member, error)
                else:
                    await self._send(set_function_status(function_id, False))  # raises: still owed
                    sent += 1
                latest = self._current_owed(owed)
                if latest is not None:
                    self._narrow_owed(latest, lambda other, done=member: other != done)
            log.info("%s: sent %d owed stop(s) for %s after reconnecting", self.device_id, sent, owed.target)

    async def _fetch_catalog(self, count: int | None) -> tuple[dict[int, str] | None, int, str | None]:
        """``(catalog or None, count, error)``. The list must parse into exactly ``getFunctionsNumber``
        entries; one retry with a fresh count rules out a project change between the two requests."""
        error: str | None = None
        fetched = 0
        for _ in range(2):
            fetched = count if count is not None else parse_count(await self._request("getFunctionsNumber"))
            payload = await self._request("getFunctionsList")
            try:
                return parse_function_list(payload, expected=fetched), fetched, None
            except QlcProtocolError as exc:
                error, count = str(exc), None
        return None, fetched, error

    def _resolve_watched(self) -> set[int]:
        """Re-resolve every watched function address against the catalog and report binding errors.
        Returns the ids whose status must be (re)read because an address now points at them."""
        resolved: dict[str, int] = {}
        for address in self.watched:
            if address == GM_ADDRESS:
                continue
            result = resolve_function(address, self._catalog)
            self._emit_binding_error(address, result.error)
            if result.function_id is not None:
                resolved[address] = result.function_id
        commanded = {
            address
            for address, kind in (self.commanded or {}).items()
            if kind is AddressKind.RECALL and address not in self.watched
        }
        for address in sorted(commanded):  # command-only looks: a problem shows before the show
            self._emit_binding_error(address, self._resolve_member(address)[1])
        for address in self.binding_errors:
            if address in self.watched or address in commanded:
                continue
            if address in self._recall_errors:  # a group member a recall could not stop
                error = self._resolve_member(address)[1]
                if error is None:
                    self._recall_errors.discard(address)
                self._emit_binding_error(address, error)
            else:
                self._emit_binding_error(address, None)
        moved = {a for a in self._resolved if resolved.get(a) != self._resolved[a]}
        for address in moved:
            self._reported.pop(address, None)
        stale = {fid for address, fid in resolved.items() if self._resolved.get(address) != fid}
        self._resolved = resolved
        return stale

    async def _read_statuses(self, function_ids: set[int]) -> None:
        for function_id in sorted(function_ids):
            await self._request("getFunctionStatus", function_id)  # applied by the reader
            self._publish_function(function_id)  # the newest known state, never an overtaken reply

    async def _read_statuses_quietly(self, function_ids: set[int]) -> None:
        try:
            await self._read_statuses(function_ids)
        except (DeviceUnavailable, QlcRequestTimeout, QlcProtocolError) as exc:
            log.debug("%s: status read after a watch change failed: %s", self.device_id, exc)

    async def _function_type(self, function_id: int) -> str:
        payload = await self._request("getFunctionType", function_id)
        return payload[0] if payload and payload[0] else "Undefined"

    def _publish_function(self, function_id: int) -> None:
        running = self._status.get(function_id)
        if running is None:
            return
        for address, resolved in self._resolved.items():
            if resolved == function_id:
                self._report(address, running, confirmed=True)

    def _report(self, address: str, value: PointValue, *, confirmed: bool) -> None:
        if self._reported.get(address) == (value, confirmed):
            return
        self._reported[address] = (value, confirmed)
        self._emit_point(address, value, confirmed=confirmed)

    def _resolve_for_command(self, address: str) -> int:
        if self._ws is None:
            raise DeviceUnavailable("QLC+ web API is not connected")
        if not self._catalog_loaded:
            raise DeviceUnavailable("QLC+ function list not loaded yet")
        resolved = self._resolved.get(address)
        if resolved is not None:
            return resolved
        result = resolve_function(address, self._catalog)
        if result.function_id is None:
            raise DeviceUnavailable(result.error or f"cannot resolve {address!r}")
        return result.function_id

    def _note_unknown_id(self, function_id: int) -> None:
        if self._catalog_loaded and self._catalog is not None and function_id not in self._catalog:
            self._catalog_suspect = True  # a project change the count did not reveal (yet)

    # ------------------------------------------------------------------ wire
    async def _reader(self, ws: ClientConnection) -> None:
        try:
            async for message in ws:
                health = self._health  # keep last_seen fresh for the admin page (no event)
                self._set_health(health.status, health.detail, last_seen=self.clock.time())
                if isinstance(message, str):
                    self._dispatch(message)
        finally:
            self._fail_pending(DeviceUnavailable("QLC+ connection closed"))

    def _dispatch(self, text: str) -> None:
        try:
            frame = parse_frame(text)
            match frame:
                case ApiReply(command=command, payload=payload):
                    self._on_reply(command, payload)
                case FunctionPush(function_id=function_id, running=running):
                    self._status[function_id] = running
                    self._note_unknown_id(function_id)
                    self._publish_function(function_id)
                case GmPush(value=value):
                    self._gm_pushed = value
                    if GM_ADDRESS in self.watched:
                        self._report(GM_ADDRESS, value / GM_MAX, confirmed=True)
                case _:
                    pass
        except Exception:  # a bad frame must never take the reader down
            log.exception("%s: failed to handle a QLC+ frame", self.device_id)

    def _on_reply(self, command: str, payload: tuple[str, ...]) -> None:
        """Match a reply to its request. QLC+ answers in request order, so orphans (requests whose
        caller gave up) are matched first; an orphan passed over was never answered."""
        while self._orphans:
            orphan = self._orphans.popleft()
            if orphan.command == command:
                with contextlib.suppress(QlcProtocolError):
                    self._apply_reply(orphan, payload)  # still a true snapshot at this point
                return
        pending = self._pending
        if pending is None or pending.request.command != command or pending.future.done():
            log.debug("%s: ignoring an unsolicited QLC+ reply to %r", self.device_id, command)
            return
        try:
            self._apply_reply(pending.request, payload)
        except QlcProtocolError as exc:
            pending.future.set_exception(exc)
            return
        pending.future.set_result(payload)

    def _apply_reply(self, request: _Request, payload: tuple[str, ...]) -> None:
        """Apply a status reply to the known state now, in reader order (a later push wins)."""
        if request.command != "getFunctionStatus" or request.function_id is None:
            return
        running = parse_function_status(payload)
        if running is None:  # "Undefined": the id is gone
            self._status.pop(request.function_id, None)
            self._catalog_suspect = True
        else:
            self._status[request.function_id] = running

    async def _request(self, command: str, *args: int) -> tuple[str, ...]:
        """Send ``QLC+API|command|args`` and return the reply payload (one request at a time)."""
        message = api_request(command, *args)
        request = _Request(command, args[0] if command == "getFunctionStatus" else None)
        ws, lock = self._ws, self._lock
        if ws is None or lock is None:
            raise DeviceUnavailable("QLC+ web API is not connected")
        async with lock:
            if self._ws is not ws:
                raise DeviceUnavailable("QLC+ connection closed")
            future: asyncio.Future[tuple[str, ...]] = asyncio.get_running_loop().create_future()
            self._pending = _Pending(request, future)
            sent = False
            try:
                try:
                    # send() writes the frame before it can yield, so once entered the request is out.
                    sent = True
                    await ws.send(message)
                except ConnectionClosed as exc:
                    sent = False
                    raise DeviceUnavailable("QLC+ connection closed") from exc
                if not await self._wait(future, self._cfg.request_timeout_s):
                    # A wedged QLC+: recycle the socket (the reconnect resyncs everything).
                    self._spawn(self._close(ws, "request timeout"), name=f"{self.device_id}:close")
                    raise QlcRequestTimeout(f"QLC+ did not answer {command}")
                return future.result()
            finally:
                self._pending = None
                if not future.done():
                    future.cancel()
                    if sent and self._ws is ws:
                        # The caller gave up (cancelled or timed out) after the request went out. QLC+
                        # still answers, and without request ids that late reply would answer the
                        # next request with the same name: the reader drops it instead.
                        self._orphans.append(request)

    async def _wait(self, future: asyncio.Future[Any], seconds: float) -> bool:
        """Wait for ``future`` up to ``seconds`` of the driver's clock (not ``asyncio.timeout``, so a
        ``FakeClock`` drives it in tests); True when it is done."""
        timer = asyncio.ensure_future(self.clock.sleep(seconds))
        try:
            await asyncio.wait({future, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
        return future.done()

    def _fail_pending(self, exc: Exception) -> None:
        pending = self._pending
        if pending is not None and not pending.future.done():
            pending.future.set_exception(exc)

    async def _send(self, message: str) -> None:
        ws = self._ws
        if ws is None:
            raise DeviceUnavailable("QLC+ web API is not connected")
        try:
            await ws.send(message)
        except ConnectionClosed as exc:
            raise DeviceUnavailable("QLC+ connection closed") from exc

    async def _send_gm(self, _address: str, value: int) -> None:
        """Coalescer callback: one ``GM_VALUE`` write, reported as assumed (4.x cannot read it back).
        Reported before the send so a confirming ``GM_VALUE`` push can never be overtaken by it."""
        if self._ws is None:
            raise DeviceUnavailable("QLC+ web API is not connected")
        if GM_ADDRESS in self.watched:
            self._report(GM_ADDRESS, value / GM_MAX, confirmed=False)
        await self._send(gm_command(value))

    async def _close(self, ws: ClientConnection, reason: str) -> None:
        with contextlib.suppress(Exception):
            await ws.close(code=1011, reason=reason)
