"""``shelly.rpc``: Shelly Gen2+ relays and smart plugs over the local WebSocket RPC (``ws://<host>/rpc``).

One driver for every Shelly with the Gen2+ RPC API (Plus, Pro, Gen3 and Gen4 devices, e.g. the Shelly
Plug US Gen4 or the Shelly Plus Uni): simple on/off of a relay output. No cloud account is used.

**Addresses** (:data:`ADDRESS_RE`): ``switch:<id>:on`` and ``switch:<id>:off`` (RECALL, READ), where
``<id>`` is the relay's component id (``0`` on a single-outlet plug). A plug is modelled as a
``scene_group`` control with an *On* and an *Off* option bound to those two addresses, so panels, look
filters, caps, re-apply and the audit trail work as for lighting looks. ``switch:0:on`` reports ``True``
while the output is on and ``switch:0:off`` reports ``True`` while it is off.

**Recall** sends ``Switch.Set {id, on}``. Setting an output to the state it already has is harmless, so
the driver sets ``idempotent_recall``. Other members of ``group`` on the same device: a
``switch:<k>:on`` member on another relay is switched off (one look per relay, like a lighting look
stopping the others); ``switch:<k>:off`` members need nothing. A member that could not be switched off
after the target was set raises :class:`~automation_server.drivers.base.RecallIncomplete`.

**Feedback.** After every connect the driver sends ``Shelly.GetStatus`` (Shelly pushes notifications
only to a client that has sent a request) and then applies ``NotifyStatus`` / ``NotifyFullStatus``
pushes, so a press of the plug's own button or a change from the Shelly app shows up at once. A
``Shelly.GetStatus`` every ``heartbeat_s`` doubles as the liveness check and a resync. Points are
emitted only when they change; after a reconnect every watched point is reported again.

**Requests** are JSON-RPC 2.0 frames with an ``id`` and a ``src``; replies are matched by id and wait
at most ``request_timeout_s`` (a timeout closes the socket and the reconnect resyncs). Only
:data:`METHODS` are ever sent.

**Authentication** is optional. When the device has a password (Shelly's user is always ``admin``)
the device row's ``secret`` reference holds it; the driver answers Shelly's 401 challenge with the
SHA-256 digest Shelly documents and adds an ``auth`` object to every request. A wrong or missing
password makes the device ERROR ("bad credentials" / "device needs a password").

**Timing** (heartbeat, request timeout, backoff) runs on the driver's :class:`~automation_server.clock.Clock`
so tests step it with ``FakeClock``; the TCP/WebSocket handshake (``open_timeout_s``) uses real time.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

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
    RecallIncomplete,
    Sink,
)
from automation_server.drivers.common.backoff import Backoff, Jitter

__all__ = [
    "ADDRESS_RE",
    "METHODS",
    "RPC_PATH",
    "ShellyConfig",
    "ShellyDriver",
    "ShellyRequestTimeout",
    "ShellyRpcError",
    "digest_response",
]

log = logging.getLogger(__name__)

ADDRESS_RE: Final = re.compile(r"^switch:(\d{1,2}):(on|off)$")
RPC_PATH: Final = "/rpc"
METHODS: Final = frozenset(
    {"Shelly.GetStatus", "Shelly.GetConfig", "Shelly.GetDeviceInfo", "Switch.Set", "Switch.GetStatus"}
)
"""Everything the driver may send: reads and ``Switch.Set``. Never reboot, update, config or script calls."""
USERNAME: Final = "admin"
"""Shelly's only RPC user."""
HEALTHY_SESSION_S: Final = 30.0
MAX_FRAME_BYTES: Final = 1 * 2**20
BAD_CREDENTIALS: Final = "bad credentials"
NEEDS_PASSWORD: Final = "device needs a password: set the secret"  # noqa: S105 - a message
NOTIFY_METHODS: Final = frozenset({"NotifyStatus", "NotifyFullStatus"})


class ShellyRequestTimeout(TimeoutError):
    """The Shelly did not answer an RPC request in time (the socket is being recycled)."""


class ShellyRpcError(Exception):
    """The Shelly answered with a JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class _NoDebugLogger(logging.LoggerAdapter):
    """websockets logs every frame at DEBUG level; the digest ``auth`` object must never reach a log."""

    def isEnabledFor(self, level: int) -> bool:
        return level > logging.DEBUG and self.logger.isEnabledFor(level)


_WS_LOGGER: Final = _NoDebugLogger(logging.getLogger(f"{__name__}.websocket"), {})


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def digest_response(password: str, realm: str, nonce: int | str, cnonce: int | str, nc: int = 1) -> str:
    """Shelly's SHA-256 digest: ``sha256(ha1:nonce:nc:cnonce:auth:ha2)`` with
    ``ha1 = sha256("admin:realm:password")`` and ``ha2 = sha256("dummy_method:dummy_uri")``."""
    ha1 = _sha256(f"{USERNAME}:{realm}:{password}")
    ha2 = _sha256("dummy_method:dummy_uri")
    return _sha256(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")


class ShellyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = Field(pattern=r"^[A-Za-z0-9.\-:\[\]]+$", min_length=1, max_length=253)
    """IP address or hostname of the Shelly (give it a DHCP reservation)."""
    port: int = Field(80, ge=1, le=65535)
    request_timeout_s: float = Field(3.0, gt=0, le=30)
    heartbeat_s: float = Field(10.0, gt=0, le=300)
    backoff_min_s: float = Field(0.5, gt=0)
    backoff_max_s: float = Field(30.0, gt=0)
    open_timeout_s: float = Field(5.0, gt=0, le=60)


def parse_address(address: str) -> tuple[int, bool]:
    """``switch:<id>:on|off`` → ``(id, on)``. Raises :class:`InvalidAddress`."""
    match = ADDRESS_RE.match(address)
    if match is None:
        raise InvalidAddress(f"shelly.rpc: expected switch:<id>:on or switch:<id>:off, got {address!r}")
    return int(match.group(1)), match.group(2) == "on"


class ShellyDriver(BaseDriver):
    kind: ClassVar[str] = "shelly.rpc"
    config_model: ClassVar[type[BaseModel]] = ShellyConfig
    base_capabilities: ClassVar[Capability] = (
        Capability.RECALL | Capability.READ | Capability.SUBSCRIBE | Capability.HEALTH | Capability.DISCOVER
    )
    icon: ClassVar[str] = "power"
    address_hints: ClassVar[Mapping[AddressKind, str]] = {
        AddressKind.RECALL: "switch:0:on or switch:0:off (the relay's id; 0 on a single-outlet plug)",
    }
    idempotent_recall = True

    def __init__(self, device_id: str, config: BaseModel, context: DriverContext | None = None) -> None:
        super().__init__(device_id, config, context)
        if not isinstance(config, ShellyConfig):
            raise DriverConfigError(f"shelly.rpc needs a ShellyConfig, got {type(config).__name__}")
        self.cfg: ShellyConfig = config
        self._ws: ClientConnection | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._outputs: dict[int, bool] = {}
        """Relay id → output, as last reported by the device in this session."""
        self._reported: dict[str, bool] = {}
        """Address → value last emitted (change-only reporting; cleared on disconnect)."""
        self._challenge: dict[str, Any] | None = None
        self._src = f"automation-{device_id}"[:64]

    # ------------------------------------------------------------------ protocol
    def describe_endpoint(self) -> str:
        return f"{self.cfg.host}:{self.cfg.port}"

    @property
    def url(self) -> str:
        return f"ws://{self.describe_endpoint()}{RPC_PATH}"

    def check_address(self, address: str, kind: AddressKind) -> None:
        if kind is not AddressKind.RECALL:
            raise InvalidAddress(f"shelly.rpc accepts only recall addresses (switch:<id>:on|off), not {kind}")
        parse_address(address)

    async def start(self, sink: Sink) -> None:
        await super().start(sink)
        self._spawn(self._run(), name=f"shelly:{self.device_id}")

    async def stop(self) -> None:
        await self._cancel_tasks()
        await self._close()
        self._sink = None

    def watch(self, points: Mapping[str, AddressKind]) -> None:
        super().watch(points)
        self._reported = {a: v for a, v in self._reported.items() if a in points}
        self._report_all()

    @property
    def connected(self) -> bool:
        return self._ws is not None

    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None:
        relay, on = parse_address(address)
        await self._switch(relay, on)
        unstopped: list[str] = []
        for other in group:
            try:
                other_relay, other_on = parse_address(other)
            except InvalidAddress:
                unstopped.append(other)
                continue
            if other_relay == relay or not other_on:
                continue
            try:
                await self._switch(other_relay, False)
            except (DeviceUnavailable, ShellyRpcError, TimeoutError):
                unstopped.append(other)
        if unstopped:
            raise RecallIncomplete(
                f"{self.device_id}: could not switch off {', '.join(unstopped)}",
                started=True,
                unstopped=unstopped,
            )

    async def read(self, address: str) -> PointEvent | None:
        relay, on = parse_address(address)
        if not self.connected:
            return None
        try:
            result = await self._call("Switch.GetStatus", {"id": relay})
        except (DeviceUnavailable, ShellyRpcError, TimeoutError):
            return None
        output = result.get("output")
        if not isinstance(output, bool):
            return None
        self._apply({f"switch:{relay}": {"output": output}})
        return PointEvent(self.device_id, address, output if on else not output, True)

    async def discover(self) -> list[DiscoveredPoint]:
        status = await self._call("Shelly.GetStatus", {})
        try:
            config = await self._call("Shelly.GetConfig", {})
        except (ShellyRpcError, TimeoutError):
            config = {}
        found: list[DiscoveredPoint] = []
        for key in sorted(status, key=_component_order):
            relay = _relay_id(key)
            if relay is None:
                continue
            comp = config.get(key)
            name = comp.get("name") if isinstance(comp, dict) else None
            label = name if isinstance(name, str) and name else f"Switch {relay}"
            for state in ("on", "off"):
                found.append(
                    DiscoveredPoint(
                        address=f"switch:{relay}:{state}",
                        kind=AddressKind.RECALL,
                        label=f"{label} {state.capitalize()}",
                        group="Switches",
                    )
                )
        return found

    # ------------------------------------------------------------------ commands
    async def _switch(self, relay: int, on: bool) -> None:
        await self._call("Switch.Set", {"id": relay, "on": on})
        self._apply({f"switch:{relay}": {"output": on}})

    async def _call(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Send one request and return its ``result``; retries once after a 401 challenge."""
        if method not in METHODS:
            raise ValueError(f"shelly.rpc never sends {method!r}")
        for attempt in range(2):
            reply = await self._request(method, params)
            error = reply.get("error")
            if not isinstance(error, dict):
                result = reply.get("result")
                return result if isinstance(result, dict) else {}
            code = error.get("code")
            message = str(error.get("message", ""))[:300]
            if code == 401:
                if self.context.secret is None:
                    self._set_health(Health.ERROR, NEEDS_PASSWORD)
                    raise DeviceUnavailable(NEEDS_PASSWORD)
                challenge = _parse_challenge(message)
                if attempt == 0 and challenge is not None:
                    self._challenge = challenge
                    continue
                self._set_health(Health.ERROR, BAD_CREDENTIALS)
                raise DeviceUnavailable(BAD_CREDENTIALS)
            raise ShellyRpcError(code if isinstance(code, int) else -1, message)
        raise DeviceUnavailable(BAD_CREDENTIALS)  # pragma: no cover - loop always returns or raises

    async def _request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        ws = self._ws
        if ws is None:
            raise DeviceUnavailable(f"{self.device_id}: not connected")
        request_id = next(self._ids)
        frame: dict[str, Any] = {"id": request_id, "src": self._src, "method": method, "params": dict(params)}
        if self._challenge is not None and self.context.secret is not None:
            frame["auth"] = self._auth()
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            try:
                await ws.send(json.dumps(frame, separators=(",", ":")))
            except ConnectionClosed as exc:
                raise DeviceUnavailable(f"{self.device_id}: connection closed") from exc
            return await self._wait(future)
        finally:
            self._pending.pop(request_id, None)

    async def _wait(self, future: asyncio.Future[dict[str, Any]]) -> dict[str, Any]:
        timer = asyncio.ensure_future(self.clock.sleep(self.cfg.request_timeout_s))
        try:
            await asyncio.wait({future, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
        if future.done():
            return future.result()
        future.cancel()
        log.warning("%s: no RPC reply within %gs; reconnecting", self.device_id, self.cfg.request_timeout_s)
        ws = self._ws
        if ws is not None:
            self._spawn(ws.close(), name=f"shelly:{self.device_id}:close")
        raise ShellyRequestTimeout(f"{self.device_id}: no answer within {self.cfg.request_timeout_s:g} s")

    def _auth(self) -> dict[str, Any]:
        challenge = self._challenge or {}
        secret = self.context.secret or ""
        realm = str(challenge.get("realm", ""))
        nonce = challenge.get("nonce", "")
        cnonce = secrets.randbelow(2**31)
        return {
            "realm": realm,
            "username": USERNAME,
            "nonce": nonce,
            "cnonce": cnonce,
            "response": digest_response(secret, realm, nonce, cnonce),
            "algorithm": "SHA-256",
        }

    # ------------------------------------------------------------------ connection
    async def _run(self) -> None:
        backoff = Backoff(base=self.cfg.backoff_min_s, cap=self.cfg.backoff_max_s, jitter=Jitter.FULL)
        while True:
            started = self.clock.monotonic()
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except (OSError, InvalidHandshake, InvalidURI, TimeoutError, ConnectionClosed) as exc:
                if self._health.status is not Health.ERROR:
                    self._set_health(Health.OFFLINE, f"{self.describe_endpoint()}: {_short(exc)}")
            except DeviceUnavailable:
                pass  # health already set (credentials)
            except Exception:
                log.exception("%s: session crashed", self.device_id)
                self._set_health(Health.OFFLINE, "unexpected error (see log)")
            finally:
                await self._close()
            if self.clock.monotonic() - started >= HEALTHY_SESSION_S:
                backoff.reset()
            await self.clock.sleep(backoff.next())

    async def _session(self) -> None:
        ws = await connect(
            self.url,
            open_timeout=self.cfg.open_timeout_s,
            ping_interval=None,
            compression=None,
            proxy=None,
            max_size=MAX_FRAME_BYTES,
            logger=_WS_LOGGER,
        )
        self._ws = ws
        reader = self._spawn(self._reader(ws), name=f"shelly:{self.device_id}:reader")
        try:
            await self._resync()
            self._set_health(Health.ONLINE, "", last_seen=self.clock.time())
            while not reader.done():
                beat = asyncio.ensure_future(self.clock.sleep(self.cfg.heartbeat_s))
                try:
                    await asyncio.wait({reader, beat}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    beat.cancel()
                if reader.done():
                    break
                await self._resync()
                self._set_health(Health.ONLINE, "", last_seen=self.clock.time())
            if (exc := reader.exception()) is not None:
                raise exc
            raise ConnectionError("connection closed")
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader

    async def _resync(self) -> None:
        status = await self._call("Shelly.GetStatus", {})
        self._apply(status)

    async def _reader(self, ws: ClientConnection) -> None:
        async for raw in ws:
            if not isinstance(raw, str):
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                log.warning("%s: ignored a non-JSON frame", self.device_id)
                continue
            if not isinstance(message, dict):
                continue
            request_id = message.get("id")
            if isinstance(request_id, int) and ("result" in message or "error" in message):
                future = self._pending.get(request_id)
                if future is not None and not future.done():
                    future.set_result(message)
                continue
            if message.get("method") in NOTIFY_METHODS and isinstance(message.get("params"), dict):
                self._apply(message["params"])
                self._health = replace(self._health, last_seen=self.clock.time())

    async def _close(self) -> None:
        ws, self._ws = self._ws, None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(DeviceUnavailable(f"{self.device_id}: connection closed"))
        self._pending.clear()
        self._outputs.clear()
        self._reported.clear()
        if ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), 2.0)

    # ------------------------------------------------------------------ state
    def _apply(self, status: Mapping[str, Any]) -> None:
        """Take the ``switch:<n>`` components of a status or notification and report changes."""
        changed = False
        for key, comp in status.items():
            relay = _relay_id(key)
            if relay is None or not isinstance(comp, dict):
                continue
            output = comp.get("output")
            if isinstance(output, bool) and self._outputs.get(relay) is not output:
                self._outputs[relay] = output
                changed = True
        if changed:
            self._report_all()

    def _report_all(self) -> None:
        for address in self.watched:
            try:
                relay, on = parse_address(address)
            except InvalidAddress:
                continue
            output = self._outputs.get(relay)
            if output is None:
                continue
            value = output if on else not output
            if self._reported.get(address) is not value:
                self._reported[address] = value
                self._emit_point(address, value, confirmed=True)


def _relay_id(key: str) -> int | None:
    if not key.startswith("switch:"):
        return None
    tail = key[len("switch:") :]
    return int(tail) if tail.isdigit() and len(tail) <= 2 else None


def _component_order(key: str) -> tuple[int, str]:
    relay = _relay_id(key)
    return (relay if relay is not None else 1_000, key)


def _parse_challenge(message: str) -> dict[str, Any] | None:
    try:
        challenge = json.loads(message)
    except ValueError:
        return None
    if not isinstance(challenge, dict) or "nonce" not in challenge or "realm" not in challenge:
        return None
    return challenge


def _short(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text[:200]
