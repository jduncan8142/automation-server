"""Shelly Gen2+ WebSocket RPC simulator (``automation-server simulate shelly``).

A smart plug or relay with ``switches`` outputs on ``ws://<host>:<port>/rpc``:

- **Methods:** ``Shelly.GetStatus``, ``Shelly.GetConfig``, ``Shelly.GetDeviceInfo``, ``Switch.Set``,
  ``Switch.Toggle`` and ``Switch.GetStatus``; anything else gets error 404 ("No handler for …"), and a
  bad switch id error -103. Replies carry the request's ``id`` and ``dst`` = its ``src``.
- **Notifications:** an output change sends ``NotifyStatus`` to every client that has sent a request
  with a ``src`` (as Shelly does), whoever changed it (:meth:`ShellySimulator.press_button` is someone
  at the plug).
- **Authentication:** with a ``password``, every request needs a valid SHA-256 digest ``auth`` object;
  otherwise it gets error 401 whose message is the JSON challenge (realm, nonce, nc, algorithm).
- Only ``/rpc`` upgrades; other paths get 404.

Recorded for tests: :attr:`received` (every request's method) and :attr:`auth_failures`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import secrets
from http import HTTPStatus
from typing import Any, Final

from websockets.asyncio.server import Server, ServerConnection
from websockets.asyncio.server import serve as ws_serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from automation_server.drivers.shelly import RPC_PATH, digest_response

__all__ = ["ShellySimulator", "serve"]

log = logging.getLogger(__name__)

DEVICE_ID: Final = "shellyplugus-sim000001"


class _NoDebugLogger(logging.LoggerAdapter):
    def isEnabledFor(self, level: int) -> bool:
        return level > logging.DEBUG and self.logger.isEnabledFor(level)


class ShellySimulator:
    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        switches: int = 1,
        names: dict[int, str] | None = None,
        password: str | None = None,
        record: bool = True,
    ) -> None:
        self.host, self.port = host, port
        self.outputs: dict[int, bool] = dict.fromkeys(range(switches), False)
        self.names: dict[int, str] = dict(names or {})
        self.password = password
        self.record = record
        self.realm = DEVICE_ID
        self.nonce = secrets.randbelow(2**31)
        self.hang = False
        """Read requests but never answer (a wedged device)."""
        self.received: list[str] = []
        self.auth_failures = 0
        self._clients: set[ServerConnection] = set()
        self._subscribed: dict[ServerConnection, str] = {}
        self._server: Server | None = None

    # ------------------------------------------------------------------ lifecycle
    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}{RPC_PATH}"

    @property
    def clients(self) -> int:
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

    async def drop_clients(self) -> None:
        """Close every socket (a reboot or Wi-Fi drop); outputs are kept."""
        for ws in list(self._clients):
            await ws.close(code=1001, reason="rebooting")

    # ------------------------------------------------------------------ "someone at the plug"
    async def press_button(self, switch: int = 0, on: bool | None = None) -> None:
        """Toggle (or set) an output locally and notify subscribed clients."""
        await self._set(switch, (not self.outputs[switch]) if on is None else on, source="button")

    # ------------------------------------------------------------------ server
    def _process_request(self, _conn: ServerConnection, request: Request) -> Response | None:
        if request.path != RPC_PATH:
            return _conn.respond(HTTPStatus.NOT_FOUND, "Not Found\n")
        return None

    async def _handler(self, ws: ServerConnection) -> None:
        self._clients.add(ws)
        try:
            async for raw in ws:
                if isinstance(raw, str):
                    await self._handle(ws, raw)
        except ConnectionClosed:
            pass
        finally:
            self._clients.discard(ws)
            self._subscribed.pop(ws, None)

    async def _handle(self, ws: ServerConnection, raw: str) -> None:
        try:
            request = json.loads(raw)
        except ValueError:
            return
        if not isinstance(request, dict):
            return
        method = request.get("method")
        if self.record:
            self.received.append(str(method))
        src = request.get("src")
        if isinstance(src, str) and src:
            self._subscribed[ws] = src
        if self.hang:
            return
        reply: dict[str, Any] = {"id": request.get("id"), "src": self.realm, "dst": src}
        if self.password is not None and not self._authorized(request.get("auth")):
            self.auth_failures += 1
            challenge = {
                "auth_type": "digest",
                "nonce": self.nonce,
                "nc": 1,
                "realm": self.realm,
                "algorithm": "SHA-256",
            }
            reply["error"] = {"code": 401, "message": json.dumps(challenge)}
        else:
            params = request.get("params") if isinstance(request.get("params"), dict) else {}
            try:
                reply["result"] = await self._dispatch(str(method), params)
            except _RpcError as exc:
                reply["error"] = {"code": exc.code, "message": exc.message}
        await ws.send(json.dumps(reply))

    def _authorized(self, auth: object) -> bool:
        if not isinstance(auth, dict) or self.password is None:
            return False
        if auth.get("username") != "admin" or auth.get("realm") != self.realm:
            return False
        if auth.get("nonce") != self.nonce:
            return False
        expected = digest_response(self.password, self.realm, self.nonce, auth.get("cnonce", ""))
        return hmac.compare_digest(str(auth.get("response", "")), expected)

    async def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "Shelly.GetStatus":
            return {f"switch:{i}": self._switch_status(i) for i in self.outputs}
        if method == "Shelly.GetConfig":
            return {f"switch:{i}": {"id": i, "name": self.names.get(i)} for i in self.outputs}
        if method == "Shelly.GetDeviceInfo":
            return {"id": DEVICE_ID, "model": "SIM-PLUG", "gen": 4, "auth_en": self.password is not None}
        if method in ("Switch.Set", "Switch.Toggle", "Switch.GetStatus"):
            switch = params.get("id")
            if not isinstance(switch, int) or switch not in self.outputs:
                raise _RpcError(-103, f"Invalid argument 'id': no switch {switch!r}")
            if method == "Switch.GetStatus":
                return self._switch_status(switch)
            was_on = self.outputs[switch]
            if method == "Switch.Toggle":
                on = not was_on
            else:
                on = params.get("on")
                if not isinstance(on, bool):
                    raise _RpcError(-103, "Invalid argument 'on'")
            await self._set(switch, on, source="WS_in")
            return {"was_on": was_on}
        raise _RpcError(404, f"No handler for {method}")

    def _switch_status(self, switch: int) -> dict[str, Any]:
        return {"id": switch, "source": "init", "output": self.outputs[switch], "apower": 0.0}

    async def _set(self, switch: int, on: bool, *, source: str) -> None:
        changed = self.outputs[switch] is not on
        self.outputs[switch] = on
        if not changed:
            return
        for ws, dst in list(self._subscribed.items()):
            notification = {
                "src": self.realm,
                "dst": dst,
                "method": "NotifyStatus",
                "params": {"ts": 0, f"switch:{switch}": {"id": switch, "output": on, "source": source}},
            }
            with contextlib.suppress(ConnectionClosed):
                await ws.send(json.dumps(notification))


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def serve(host: str = "127.0.0.1", port: int = 8080, **options: Any) -> None:
    """Run a :class:`ShellySimulator` until cancelled. A development tool: keep it on loopback."""
    options.setdefault("record", False)
    sim = ShellySimulator(host=host, port=port, **options)
    await sim.start()
    auth = "digest auth" if sim.password is not None else "no auth"
    print(f"Shelly RPC simulator on {sim.url} ({auth}, {len(sim.outputs)} switch(es)); Ctrl+C to stop")
    if not _is_loopback(host):
        print(f"warning: listening on {host}, reachable from the network", flush=True)
    try:
        await asyncio.Future()
    finally:
        await sim.stop()
