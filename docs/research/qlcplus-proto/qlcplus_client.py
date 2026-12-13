"""Minimal, robust asyncio client for the QLC+ 4.14.x / 5.x WebSocket API.

Protocol facts this relies on (see docs/research/qlcplus.md for citations):
  * endpoint  ws://<host>:<port, default 9999>/qlcplusWS
  * text frames, fields separated by "|", no escaping, no request IDs
  * replies:  "QLC+API|<cmd>|<payload...>" sent synchronously, in order
  * pushes:   "FUNCTION|<id>|Running|Stopped" (always on),
              "<wid>|BUTTON|<0|127|255>", "<wid>|SLIDER|<val>|<display>",
              "GM_VALUE|<val>|<display>" (only after the VC page was fetched in 4.x)
  * some requests never get a reply (setFunctionStatus, widget set, GM_VALUE, CH,
    malformed requests) -> every awaited request needs a timeout.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

log = logging.getLogger("qlcplus")


class QlcProtocolError(RuntimeError):
    pass


# --------------------------------------------------------------------------- parsing
def parse_id_name_pairs(payload: list[str]) -> dict[int, str]:
    """Parse the flat `id|name|id|name` list of getFunctionsList/getWidgetsList.

    An empty project yields no payload at all (QLC+ truncates the trailing '|' of
    "QLC+API|getFunctionsList|", leaving "QLC+API|getFunctionsList").
    Names containing '|' are NOT escaped by QLC+ and make the list ambiguous.
    """
    if not payload or payload == [""]:
        return {}
    if len(payload) % 2:
        raise QlcProtocolError(
            f"odd field count ({len(payload)}): a function/widget name probably contains '|'"
        )
    out: dict[int, str] = {}
    for i in range(0, len(payload), 2):
        out[int(payload[i])] = payload[i + 1]
    return out


@dataclass
class Catalog:
    """ID <-> name index. IDs are what QLC+ wants; names are what config files use."""

    by_id: dict[int, str] = field(default_factory=dict)

    def ids_for(self, name: str) -> list[int]:
        key = name.strip().casefold()
        return sorted(i for i, n in self.by_id.items() if n.strip().casefold() == key)

    def resolve(self, name: str) -> int | None:
        ids = self.ids_for(name)
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            log.warning("ambiguous QLC+ name %r -> ids %s; pin an id in config", name, ids)
        return None


@dataclass
class QlcState:
    connected: bool = False
    functions: Catalog = field(default_factory=Catalog)
    widgets: Catalog = field(default_factory=Catalog)
    running: set[int] = field(default_factory=set)       # function ids
    widget_values: dict[int, int] = field(default_factory=dict)
    grand_master: int | None = None                       # last known/asserted GM


Listener = Callable[[str, dict], Awaitable[None] | None]


# --------------------------------------------------------------------------- client
class QlcPlusClient:
    def __init__(
        self,
        url: str = "ws://127.0.0.1:9999/qlcplusWS",
        *,
        username: str | None = None,
        password: str | None = None,
        request_timeout: float = 3.0,
        heartbeat_interval: float = 5.0,
        catalog_refresh_every: int = 12,          # full list refresh every N heartbeats
        widget_poll_interval: float | None = 1.0,
        watched_widgets: tuple[int, ...] = (),
        backoff_initial: float = 0.5,
        backoff_max: float = 30.0,
        reassert_grand_master: bool = True,
    ) -> None:
        self.url = url
        self._headers = {}
        if username is not None:
            token = base64.b64encode(f"{username}:{password or ''}".encode()).decode()
            self._headers["Authorization"] = f"Basic {token}"
        self.request_timeout = request_timeout
        self.heartbeat_interval = heartbeat_interval
        self.catalog_refresh_every = catalog_refresh_every
        self.widget_poll_interval = widget_poll_interval
        self.watched_widgets = watched_widgets
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.reassert_grand_master = reassert_grand_master

        self.state = QlcState()
        self._ws: ClientConnection | None = None
        self._api_lock = asyncio.Lock()           # one outstanding QLC+API request at a time
        self._pending: tuple[str, asyncio.Future[list[str]]] | None = None
        self._listeners: list[Listener] = []
        self._stop = asyncio.Event()
        self._connected_evt = asyncio.Event()
        self._desired_gm: int | None = None

    # ------------------------------------------------------------------ public API
    def add_listener(self, cb: Listener) -> None:
        self._listeners.append(cb)

    async def wait_connected(self, timeout: float | None = None) -> None:
        await asyncio.wait_for(self._connected_evt.wait(), timeout)

    async def stop(self) -> None:
        self._stop.set()
        if self._ws is not None:
            await self._ws.close()

    async def start_function(self, fid: int) -> None:
        await self._send(f"QLC+API|setFunctionStatus|{fid}|1")   # no reply by design

    async def stop_function(self, fid: int) -> None:
        await self._send(f"QLC+API|setFunctionStatus|{fid}|0")

    async def activate_exclusive(self, fid: int, group: list[int]) -> None:
        """Start `fid`, then stop the other running members of its group.

        Start-before-stop lets the functions' own fade times cross-fade instead of
        dipping to black. QLC+ itself has no notion of groups outside a VC Solo Frame.
        """
        await self.start_function(fid)
        for other in group:
            if other != fid and other in self.state.running:
                await self.stop_function(other)

    async def set_grand_master(self, value: int) -> None:
        value = max(0, min(255, int(value)))
        self._desired_gm = value
        self.state.grand_master = value
        await self._send(f"GM_VALUE|{value}")                    # write-only in 4.x
        await self._emit("grand_master", {"value": value})

    async def set_widget_value(self, wid: int, value: int) -> None:
        # Slider: raw value in the slider's own range (QLC+ 4 does not rescale WS input).
        # Button: >0 = press, 0 = release (toggle buttons toggle on press).
        await self._send(f"{wid}|{max(0, min(255, int(value)))}")

    async def get_function_status(self, fid: int) -> str:
        return (await self.request("getFunctionStatus", fid))[0]

    async def get_widget_status(self, wid: int) -> list[str]:
        payload = await self.request("getWidgetStatus", wid)
        # 4.14+ prefixes the widget id; 4.13 does not. Unknown widget -> [] / [""].
        if len(payload) >= 2 and payload[0] == str(wid):
            payload = payload[1:]
        return payload

    async def refresh_catalogs(self) -> None:
        funcs = parse_id_name_pairs(await self.request("getFunctionsList"))
        widgets = parse_id_name_pairs(await self.request("getWidgetsList"))
        changed = funcs != self.state.functions.by_id
        self.state.functions.by_id = funcs
        self.state.widgets.by_id = widgets
        self.state.running &= set(funcs)
        if changed:
            await self._emit("catalog", {"functions": funcs, "widgets": widgets})
            # A (re)loaded project resets the Grand Master to 255 (VirtualConsole::postLoad).
            if self.reassert_grand_master and self._desired_gm is not None:
                await self._send(f"GM_VALUE|{self._desired_gm}")

    async def request(self, cmd: str, *args: object) -> list[str]:
        """Send QLC+API|cmd|args and await the reply payload (fields after the cmd)."""
        msg = "|".join(["QLC+API", cmd, *map(str, args)])
        async with self._api_lock:
            fut: asyncio.Future[list[str]] = asyncio.get_running_loop().create_future()
            self._pending = (cmd, fut)
            try:
                await self._send(msg)
                return await asyncio.wait_for(fut, self.request_timeout)
            except TimeoutError:
                # No request ids exist, so a late reply could be mis-attributed to the
                # next request. Safest recovery: drop the socket and resync from scratch.
                log.warning("QLC+ request %r timed out; recycling connection", msg)
                if self._ws is not None:
                    await self._ws.close(code=1011, reason="request timeout")
                raise
            finally:
                self._pending = None

    # ------------------------------------------------------------------ main loop
    async def run(self) -> None:
        delay = self.backoff_initial
        while not self._stop.is_set():
            started = asyncio.get_running_loop().time()
            try:
                async with connect(
                    self.url,
                    additional_headers=self._headers or None,
                    open_timeout=5,
                    ping_interval=None,     # QLC+ <= 4.13 never answers client pings
                    close_timeout=2,
                    compression=None,       # Qt/QLC+ do not negotiate permessage-deflate
                    max_size=4 * 2**20,
                ) as ws:
                    self._ws = ws
                    await self._session(ws)
            except InvalidStatus as exc:   # e.g. 401 wrong credentials, 404 wrong path
                log.error("QLC+ refused the handshake: HTTP %s", exc.response.status_code)
            except (OSError, TimeoutError, ConnectionClosed) as exc:
                log.info("QLC+ connection lost/failed: %r", exc)
            except QlcProtocolError as exc:
                log.error("QLC+ protocol error: %s", exc)
            finally:
                self._ws = None
                if self.state.connected:
                    self.state.connected = False
                    self._connected_evt.clear()
                    await self._emit("connection", {"connected": False})
            if self._stop.is_set():
                break
            if asyncio.get_running_loop().time() - started > 30:
                delay = self.backoff_initial          # it was a healthy session
            sleep_for = random.uniform(0, delay)      # "full jitter"
            log.info("reconnecting to QLC+ in %.2fs", sleep_for)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), sleep_for)
            delay = min(self.backoff_max, delay * 2)

    async def _session(self, ws: ClientConnection) -> None:
        reader = asyncio.create_task(self._reader(ws), name="qlc-reader")
        tasks = [reader]
        try:
            await self._resync()
            self.state.connected = True
            self._connected_evt.set()
            await self._emit("connection", {"connected": True})
            tasks.append(asyncio.create_task(self._heartbeat(), name="qlc-heartbeat"))
            if self.watched_widgets and self.widget_poll_interval:
                tasks.append(asyncio.create_task(self._poll_widgets(), name="qlc-poll"))
            # Any task ending (socket closed, request timeout) ends the session.
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)  # retrieve all
        errors = [r for r in results if isinstance(r, Exception)]
        if errors:
            raise errors[0]

    async def _resync(self) -> None:
        """Run after every (re)connect: QLC+ may have restarted or loaded another project."""
        await self.refresh_catalogs()
        # Update the live set in place: QLC+ answers and pushes on one ordered socket, so a
        # FUNCTION push that lands after a reply is newer than that reply and must win.
        for fid in list(self.state.functions.by_id):   # production: only the mapped ids
            if (await self.get_function_status(fid)) == "Running":
                self.state.running.add(fid)
            else:
                self.state.running.discard(fid)
        await self._emit("functions", {"running": sorted(self.state.running)})
        if self.reassert_grand_master and self._desired_gm is not None:
            await self._send(f"GM_VALUE|{self._desired_gm}")

    async def _heartbeat(self) -> None:
        beats = 0
        while True:
            await asyncio.sleep(self.heartbeat_interval)
            beats += 1
            # getFunctionsNumber: always answered, no side effects. (Do NOT use
            # isProjectLoaded on 4.x: reading it clears the flag for other clients.)
            count = int((await self.request("getFunctionsNumber"))[0])
            # A swapped project can have the same count, so also refresh periodically.
            if count != len(self.state.functions.by_id) or beats % self.catalog_refresh_every == 0:
                await self.refresh_catalogs()

    async def _poll_widgets(self) -> None:
        while True:
            for wid in self.watched_widgets:
                payload = await self.get_widget_status(wid)
                if payload and payload[0].lstrip("-").isdigit():
                    await self._set_widget_value(wid, int(payload[0]))
            await asyncio.sleep(self.widget_poll_interval)

    # ------------------------------------------------------------------ inbound
    async def _reader(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                await self._dispatch(raw)
        finally:
            # fail fast instead of letting an in-flight request wait for its timeout
            if self._pending and not self._pending[1].done():
                self._pending[1].set_exception(ConnectionError("QLC+ connection closed"))

    async def _dispatch(self, msg: str) -> None:
        parts = msg.split("|")
        head = parts[0]
        if head == "QLC+API" and len(parts) >= 2:
            if self._pending and self._pending[0] == parts[1] and not self._pending[1].done():
                self._pending[1].set_result(parts[2:])
            else:
                log.debug("unsolicited/late API reply ignored: %s", msg)
        elif head == "FUNCTION" and len(parts) >= 3:
            fid, running = int(parts[1]), parts[2] == "Running"
            before = fid in self.state.running
            (self.state.running.add if running else self.state.running.discard)(fid)
            if before != running:                     # pushes may be duplicated: dedupe
                await self._emit("function", {"id": fid, "running": running})
        elif head == "GM_VALUE" and len(parts) >= 2:
            self.state.grand_master = int(parts[1])
            await self._emit("grand_master", {"value": int(parts[1])})
        elif head == "ALERT":
            log.warning("QLC+ alert: %s", "|".join(parts[1:]))
        elif len(parts) >= 3 and head.isdigit():
            wid, kind = int(head), parts[1]
            if kind in ("SLIDER", "BUTTON") and parts[2].lstrip("-").isdigit():
                await self._set_widget_value(wid, int(parts[2]))

    async def _set_widget_value(self, wid: int, value: int) -> None:
        if self.state.widget_values.get(wid) != value:
            self.state.widget_values[wid] = value
            await self._emit("widget", {"id": wid, "value": value})

    async def _emit(self, kind: str, data: dict) -> None:
        for cb in list(self._listeners):
            try:
                res = cb(kind, data)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # never let a UI listener kill the device loop
                log.exception("listener failed for %s", kind)

    async def _send(self, msg: str) -> None:
        if self._ws is None:
            raise ConnectionError("QLC+ not connected")
        await self._ws.send(msg)
