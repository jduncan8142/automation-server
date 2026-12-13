"""QLC+ web/WebSocket API simulator (architecture §5.5, from ``docs/research/qlcplus-proto/mock_qlcplus.py``).

Reproduces the QLC+ 4.14.4 byte formats on ``/qlcplusWS`` (QLC+ research §2.4-2.9):

- **Handshake.** HTTP Basic auth when a ``password`` is set (401 with
  ``WWW-Authenticate: Basic realm="QLC+ web access"``), checked *before* the path as QLC+ does.
  Only ``/qlcplusWS`` upgrades; **every other path** (``/``, a wrong path, a trailing slash) gets 200
  and a stub VC page and, like QLC+ 4.x's fall-through to ``getVCHTML()`` (QLC+ research §2.7), wires
  one more copy of the widget/GM push connections (:attr:`QlcWsSimulator.vc_page_fetches`).
- **Requests.** ``getFunctionsNumber``, ``getFunctionsList`` (trailing ``|`` truncated, so an empty
  project replies ``QLC+API|getFunctionsList``), ``getFunctionType``, ``getFunctionStatus``,
  ``setFunctionStatus`` (no reply; broadcasts ``FUNCTION|id|Running/Stopped``), ``getWidgetsList``,
  ``getWidgetType``/``getWidgetStatus`` (4.13 omits the widget id), ``isProjectLoaded`` (a destructive
  read), ``GM_VALUE`` (no reply; ``uchar`` wrap), ``<wid>|<value>``. Unknown API names get an empty
  payload; too few arguments get no reply. Numbers parse like ``QString::toInt()`` (``"1.0"`` → 0).
- **Pushes.** ``FUNCTION|…`` to every client, always; ``GM_VALUE``/widget pushes only after ``GET /``,
  once per fetch (the 4.x duplicate-wiring bug).
- **Scenarios.** :meth:`~QlcWsSimulator.restart` (drop every socket, stop functions, GM back to 255,
  optionally renumber ids), :meth:`~QlcWsSimulator.load_project` (a project swap without a restart),
  :meth:`~QlcWsSimulator.external_set_function` (someone at the desk), :attr:`~QlcWsSimulator.hang`
  (read but never answer), a wrong password (401), and ``flavor="4.13"``, which never answers
  WebSocket pings (4.13's own WebSocket code handles only text and close frames).

Recorded for tests: :attr:`received` (every text frame), :attr:`http_paths` (every HTTP request
path), :attr:`handshakes`, :attr:`auth_failures` and :attr:`pings_received`. ``record=False`` (the
standalone :func:`serve`) keeps only the counters, so a long-running simulator does not grow.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Final

from websockets.asyncio.server import Server, ServerConnection
from websockets.asyncio.server import serve as ws_serve
from websockets.exceptions import ConnectionClosed
from websockets.frames import Frame, Opcode
from websockets.http11 import Request, Response
from websockets.protocol import Protocol

__all__ = ["DEMO_FUNCTIONS", "FLAVORS", "QlcWsSimulator", "SimWidget", "serve"]

log = logging.getLogger(__name__)


class _NoDebugLogger(logging.LoggerAdapter):
    """websockets logs request headers (``Authorization`` included) at DEBUG: never enable that."""

    def isEnabledFor(self, level: int) -> bool:
        return level > logging.DEBUG and self.logger.isEnabledFor(level)


FLAVORS: Final = ("4.14.4", "4.13")
DEMO_FUNCTIONS: Final[Mapping[int, str]] = {
    0: "Look Full",
    1: "Look Half",
    2: "Look Game",
    3: "Look Off",
    4: "Color Chase",
}
DEMO_TYPES: Final[Mapping[int, str]] = {4: "Chaser"}
RENUMBER_OFFSET: Final = 100
_INT = re.compile(r"^\s*[+-]?\d+\s*$")


def _to_int(text: str) -> int:
    """``QString::toInt()``: a plain decimal integer, anything else (``"1.0"``, ``"80.5"``) → 0."""
    return int(text) if _INT.match(text) else 0


@dataclass(slots=True)
class SimWidget:
    """A Virtual Console widget (only what the API exposes)."""

    caption: str
    type: str = "Button"
    """``Button`` (a Toggle button) or ``Slider``; other types report status 0."""
    value: int = 0
    function: int | None = None
    """For buttons: the attached function id."""


class QlcWsSimulator:
    """An in-process QLC+ WebSocket server. ``port=0`` picks an ephemeral port."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        functions: Mapping[int, str] | None = None,
        username: str | None = "automation",
        password: str | None = None,
        flavor: str = "4.14.4",
        types: Mapping[int, str] | None = None,
        widgets: Mapping[int, SimWidget] | None = None,
        record: bool = True,
    ) -> None:
        if flavor not in FLAVORS:
            raise ValueError(f"flavor must be one of {FLAVORS}, got {flavor!r}")
        self.host = host
        self.port = port
        self.functions: dict[int, str] = dict(functions or {})
        """Function id → name (tests may edit it directly, e.g. to rename a function)."""
        self.types: dict[int, str] = dict(types or {})
        """Function id → type (``Scene`` when absent)."""
        self.widgets: dict[int, SimWidget] = dict(widgets or {})
        self.username = username
        self.password = password
        """``None`` = QLC+ started without ``--web-auth`` (no authentication)."""
        self.flavor = flavor
        self.record = record
        """Keep every frame and HTTP path in :attr:`received` / :attr:`http_paths` (tests)."""
        self.running: set[int] = set()
        self.grand_master = 255
        self.hang = False
        """Emulate a wedged QLC+ web server: frames are read and recorded but never answered."""
        self.project_loaded = True
        """The ``isProjectLoaded`` flag (reading ``true`` clears it on 4.x)."""
        self.vc_page_fetches = 0
        self.received: list[str] = []
        self.http_paths: list[str] = []
        self.handshakes = 0
        self.auth_failures = 0
        self.pings_received = 0
        self.function_listeners: list[Callable[[int, bool], None]] = []
        """Called with ``(function_id, running)`` after every function start/stop (whoever caused it);
        the linked ``simulate qlcplus`` keeps its Virtual Console buttons in step through it."""
        self._server: Server | None = None
        self._clients: set[ServerConnection] = set()

    # ------------------------------------------------------------------ lifecycle
    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}/qlcplusWS"

    @property
    def clients(self) -> int:
        """Number of open WebSocket connections."""
        return len(self._clients)

    async def start(self) -> tuple[str, int]:
        self._server = await ws_serve(
            self._handler,
            self.host,
            self.port,
            process_request=self._process_request,
            compression=None,
            ping_interval=None,
            close_timeout=2,
            logger=_NoDebugLogger(log, {}),
        )
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.host, self.port

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def restart(self, *, renumber: bool = False) -> None:
        """Simulate QLC+ restarting (drops clients, GM back to 255, optionally new function ids)."""
        for ws in list(self._clients):
            await ws.close(code=1001, reason="QLC+ restarting")
        self.running.clear()
        self.grand_master = 255
        self.project_loaded = True
        self.vc_page_fetches = 0
        if renumber:
            self.functions = {fid + RENUMBER_OFFSET: name for fid, name in self.functions.items()}
            self.types = {fid + RENUMBER_OFFSET: kind for fid, kind in self.types.items()}
            for widget in self.widgets.values():
                if widget.function is not None:
                    widget.function += RENUMBER_OFFSET

    async def load_project(
        self, functions: Mapping[int, str], *, types: Mapping[int, str] | None = None
    ) -> None:
        """Load another project without restarting: sockets stay open, running functions stop (with
        pushes), the Grand Master resets to 255 and ids may change."""
        for function_id in sorted(self.running):
            await self._broadcast(f"FUNCTION|{function_id}|Stopped")
        self.running.clear()
        self.functions = dict(functions)
        self.types = dict(types or {})
        self.grand_master = 255
        self.project_loaded = True

    # ------------------------------------------------------------------ "desk" side
    async def external_set_function(self, function_id: int, running: bool) -> None:
        """Someone started or stopped a function from the desk, a MIDI fader or a VC button."""
        if self.apply_function_state(function_id, running):
            await self.push_function_state(function_id)

    def apply_function_state(self, function_id: int, running: bool) -> bool:
        """The state half of :meth:`external_set_function`, synchronously: start or stop the function
        and tell :attr:`function_listeners`; True when it changed (the caller then pushes it with
        :meth:`push_function_state`). Raises ``KeyError`` for an unknown function."""
        if function_id not in self.functions:
            raise KeyError(function_id)
        if running == (function_id in self.running):
            return False
        if running:
            self.running.add(function_id)
        else:
            self.running.discard(function_id)
        for listener in list(self.function_listeners):
            listener(function_id, running)
        return True

    async def push_function_state(self, function_id: int) -> None:
        """Push ``FUNCTION|id|Running/Stopped`` (the function's current state) to every client."""
        state = "Running" if function_id in self.running else "Stopped"
        await self._broadcast(f"FUNCTION|{function_id}|{state}")

    async def set_grand_master(self, value: int) -> None:
        """Set the Grand Master (``uchar``: 256 wraps to 0) and push it the way QLC+ 4.x does (only
        after a VC page fetch, once per fetch)."""
        self.grand_master = int(value) & 0xFF
        if self.vc_page_fetches:
            display = f"{round(self.grand_master / 2.55):02d}%"
            await self._broadcast(f"GM_VALUE|{self.grand_master}|{display}", copies=self.vc_page_fetches)

    async def push(self, text: str) -> None:
        """Send a raw frame to every client (duplicate pushes, odd frames)."""
        await self._broadcast(text)

    # ------------------------------------------------------------------ handshake
    def _authorized(self, request: Request) -> bool:
        if self.password is None:
            return True
        token = base64.b64encode(f"{self.username or ''}:{self.password}".encode()).decode("ascii")
        given = request.headers.get("Authorization", "")
        return hmac.compare_digest(given.encode(), f"Basic {token}".encode())

    def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        if self.record:
            self.http_paths.append(request.path)
        if not self._authorized(request):  # QLC+ authenticates before it looks at the path
            self.auth_failures += 1
            response = connection.respond(HTTPStatus.UNAUTHORIZED, "401 Unauthorized\n")
            response.headers["WWW-Authenticate"] = 'Basic realm="QLC+ web access"'
            return response
        if request.path != "/qlcplusWS":
            # Anything QLC+ does not handle falls through to getVCHTML(): 4.x wires another copy of
            # every widget/GM push connection each time.
            self.vc_page_fetches += 1
            return connection.respond(HTTPStatus.OK, "<html><body>Virtual Console</body></html>\n")
        self._hook_pings(connection.protocol)
        return None

    def _hook_pings(self, protocol: Protocol) -> None:
        """Count client pings; the 4.13 flavor also drops them (no pong)."""
        original = protocol.recv_frame

        def recv_frame(frame: Frame) -> None:
            if frame.opcode is Opcode.PING:
                self.pings_received += 1
                if self.flavor == "4.13":
                    return
            original(frame)

        protocol.recv_frame = recv_frame  # type: ignore[method-assign]

    async def _handler(self, ws: ServerConnection) -> None:
        self.handshakes += 1
        self._clients.add(ws)
        try:
            async for message in ws:
                if not isinstance(message, str):
                    continue
                if self.record:
                    self.received.append(message)
                if not self.hang:
                    await self._handle(ws, message)
        except ConnectionClosed:
            pass
        finally:
            self._clients.discard(ws)

    async def _broadcast(self, text: str, *, copies: int = 1) -> None:
        for ws in list(self._clients):
            for _ in range(copies):
                try:
                    await ws.send(text)
                except ConnectionClosed:
                    break

    # ------------------------------------------------------------------ protocol
    async def _handle(self, ws: ServerConnection, text: str) -> None:
        cmd = text.split("|")
        head = cmd[0]
        if head == "QLC+API":
            if len(cmd) >= 2:
                reply = await self._api(cmd)
                if reply is not None:
                    await ws.send(reply)
        elif head == "GM_VALUE":
            await self._set_grand_master(cmd)
        elif len(cmd) >= 2 and head.isdigit():
            await self._widget(int(head), cmd[1])
        # POLL, CH, QLC+CMD, QLC+SYS, QLC+IO, QLC+AUTH: never answered here.

    async def _api(self, cmd: list[str]) -> str | None:
        api = cmd[1]
        prefix = f"QLC+API|{api}|"
        if api == "getFunctionsNumber":
            return prefix + str(len(self.functions))
        if api == "getFunctionsList":
            return (prefix + "".join(f"{fid}|{name}|" for fid, name in self.functions.items()))[:-1]
        if api in ("getFunctionType", "getFunctionStatus"):
            if len(cmd) < 3:
                return None
            function_id = _to_int(cmd[2])
            if function_id not in self.functions:
                return prefix + "Undefined"
            if api == "getFunctionType":
                return prefix + self.types.get(function_id, "Scene")
            return prefix + ("Running" if function_id in self.running else "Stopped")
        if api == "setFunctionStatus":
            if len(cmd) >= 4 and (function_id := _to_int(cmd[2])) in self.functions:
                await self.external_set_function(function_id, _to_int(cmd[3]) != 0)
            return None
        if api == "getWidgetsNumber":
            return prefix + str(len(self.widgets))
        if api == "getWidgetsList":
            return (prefix + "".join(f"{wid}|{w.caption}|" for wid, w in self.widgets.items()))[:-1]
        if api in ("getWidgetType", "getWidgetStatus"):
            if len(cmd) < 3:
                return None
            widget_id = _to_int(cmd[2])
            widget = self.widgets.get(widget_id)
            id_field = "" if self.flavor == "4.13" else f"{widget_id}|"
            if api == "getWidgetType":
                return prefix + id_field + (widget.type if widget else "Unknown")
            return prefix + (id_field + str(widget.value) if widget is not None else "")
        if api == "isProjectLoaded":
            loaded, self.project_loaded = self.project_loaded, False  # destructive read on 4.x
            return prefix + ("true" if loaded else "false")
        return prefix  # unknown names still get an (empty) reply

    async def _set_grand_master(self, cmd: list[str]) -> None:
        if len(cmd) < 2:
            return
        await self.set_grand_master(_to_int(cmd[1]))  # uchar cast: 256 wraps to 0
        if self.flavor == "4.13":  # no `return` in 4.13: falls through into the widget handler (widget 0)
            await self._widget(0, cmd[1])

    async def _widget(self, widget_id: int, raw_value: str) -> None:
        widget = self.widgets.get(widget_id)
        if widget is None or not _INT.match(raw_value):
            return
        value = int(raw_value) & 0xFF
        if widget.type == "Slider":
            widget.value = value
            push = f"{widget_id}|SLIDER|{value}|{round(value / 2.55)}%"
        elif widget.type == "Button" and value and widget.function is not None:
            running = widget.function in self.running
            await self.external_set_function(widget.function, not running)
            widget.value = 0 if running else 255
            push = f"{widget_id}|BUTTON|{widget.value}"
        else:
            return
        if self.vc_page_fetches:
            await self._broadcast(push, copies=self.vc_page_fetches)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def serve(host: str = "127.0.0.1", port: int = 9999, **options: Any) -> None:
    """Run a :class:`QlcWsSimulator` until cancelled (``automation-server simulate qlcplus-ws``).

    Without options it serves a small demo show (:data:`DEMO_FUNCTIONS`) with no authentication and
    records nothing but counters. It is a development tool: keep it on loopback."""
    options.setdefault("functions", DEMO_FUNCTIONS)
    options.setdefault("types", DEMO_TYPES)
    options.setdefault("record", False)
    sim = QlcWsSimulator(host=host, port=port, **options)
    await sim.start()
    auth = "Basic auth" if sim.password is not None else "no auth"
    print(f"QLC+ {sim.flavor} WebSocket simulator on {sim.url} ({auth}); Ctrl+C to stop", flush=True)
    if not _is_loopback(host):
        print(f"warning: listening on {host}, reachable from the network", flush=True)
        if sim.password is None:
            print("warning: no password set: anyone who can reach it can drive it", flush=True)
    for function_id, name in sorted(sim.functions.items()):
        print(f"  function {function_id}: {name} ({sim.types.get(function_id, 'Scene')})", flush=True)
    try:
        await asyncio.Future()
    finally:
        await sim.stop()
