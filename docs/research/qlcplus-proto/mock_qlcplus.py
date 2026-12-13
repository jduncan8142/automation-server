"""In-process fake of the QLC+ WebSocket API for tests and UI development.

Implements the subset our server uses, byte-for-byte in the formats of
QLC+ 4.14.4 webaccess/src/webaccess.cpp, plus switches for known quirks.
Run standalone:  python mock_qlcplus.py --port 9999
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
from dataclasses import dataclass, field
from http import HTTPStatus

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed


@dataclass
class MockFunction:
    name: str
    type: str = "Scene"          # Scene, Chaser, EFX, Collection, Script, RGBMatrix, Show, ...
    running: bool = False


@dataclass
class MockWidget:
    caption: str
    type: str = "Button"         # Button, Slider, Frame, Solo frame, Cue list, ... (translated in real QLC+!)
    value: int = 0               # Button: 0/127/255, Slider: 0-255
    function: int | None = None  # for Buttons: attached function id


@dataclass
class MockQlcPlus:
    functions: dict[int, MockFunction] = field(default_factory=dict)
    widgets: dict[int, MockWidget] = field(default_factory=dict)
    flavor: str = "4.14"         # "4.13": getWidgetStatus/getWidgetType replies lack the widget id
    credentials: tuple[str, str] | None = None   # emulate --web-auth (HTTP Basic on the upgrade)
    vc_push_enabled: bool = False                 # 4.x: widget/GM pushes only after GET "/"
    mute: bool = False                            # emulate a hung QLC+ (no replies)
    grand_master: int = 255
    received: list[str] = field(default_factory=list)
    _clients: set[ServerConnection] = field(default_factory=set)
    _server: object | None = None

    # ------------------------------------------------------------ lifecycle
    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        self._server = await serve(self._handler, host, port, process_request=self._process_request,
                                   compression=None)
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def restart(self, renumber: bool = False) -> None:
        """Emulate QLC+ quitting and coming back: all sockets drop, functions stop,
        GM resets to 255, pushes need re-priming. `renumber` emulates a re-authored
        project where the same names got new IDs."""
        for ws in list(self._clients):
            await ws.close(code=1001)
        for f in self.functions.values():
            f.running = False
        self.grand_master = 255
        self.vc_push_enabled = False
        if renumber:
            self.functions = {fid + 100: f for fid, f in self.functions.items()}

    # ------------------------------------------------------------ "desk" side
    async def external_set_function(self, fid: int, running: bool) -> None:
        """Somebody started/stopped a function from the QLC+ desktop / a MIDI fader."""
        f = self.functions[fid]
        if f.running != running:
            f.running = running
            await self._broadcast(f"FUNCTION|{fid}|{'Running' if running else 'Stopped'}")

    # ------------------------------------------------------------ handshake
    def _process_request(self, connection: ServerConnection, request):
        if request.path != "/qlcplusWS":
            return connection.respond(HTTPStatus.NOT_FOUND, "404 Not found")
        if self.credentials:
            want = "Basic " + base64.b64encode(":".join(self.credentials).encode()).decode()
            if request.headers.get("Authorization") != want:
                resp = connection.respond(HTTPStatus.UNAUTHORIZED, "401 Unauthorized")
                resp.headers["WWW-Authenticate"] = 'Basic realm="QLC+ web access"'
                return resp
        return None

    async def _handler(self, ws: ServerConnection) -> None:
        self._clients.add(ws)
        try:
            async for msg in ws:
                if isinstance(msg, str):
                    self.received.append(msg)
                    await self._handle(ws, msg)
        except ConnectionClosed:
            pass
        finally:
            self._clients.discard(ws)

    async def _broadcast(self, msg: str) -> None:
        for ws in list(self._clients):
            with contextlib.suppress(ConnectionClosed):
                await ws.send(msg)

    # ------------------------------------------------------------ protocol
    async def _handle(self, ws: ServerConnection, data: str) -> None:
        cmd = data.split("|")
        if self.mute:
            return
        if cmd[0] == "QLC+API":
            if len(cmd) < 2:
                return
            api, reply = cmd[1], f"QLC+API|{cmd[1]}|"
            if api == "getFunctionsNumber":
                reply += str(len(self.functions))
            elif api == "getFunctionsList":
                reply += "".join(f"{i}|{f.name}|" for i, f in self.functions.items())
                reply = reply[:-1]                     # QLC+ truncates the last char, even when empty
            elif api in ("getFunctionType", "getFunctionStatus"):
                if len(cmd) < 3:
                    return                             # QLC+ sends no reply
                f = self.functions.get(int(cmd[2] or 0))
                if f is None:
                    reply += "Undefined"
                elif api == "getFunctionType":
                    reply += f.type
                else:
                    reply += "Running" if f.running else "Stopped"
            elif api == "setFunctionStatus":
                if len(cmd) < 4:
                    return
                fid, on = int(cmd[2]), int(cmd[3]) != 0
                if fid in self.functions:
                    await self.external_set_function(fid, on)
                return                                 # never replies
            elif api == "getWidgetsList":
                reply += "".join(f"{i}|{w.caption}|" for i, w in self.widgets.items())
                reply = reply[:-1]
            elif api in ("getWidgetType", "getWidgetStatus"):
                if len(cmd) < 3:
                    return
                wid = int(cmd[2] or 0)
                w = self.widgets.get(wid)
                prefix = "" if self.flavor == "4.13" else f"{wid}|"
                if api == "getWidgetType":
                    reply += prefix + (w.type if w else "Unknown")
                elif w is not None:                    # unknown widget -> empty payload
                    reply += prefix + str(w.value)
            elif api == "isProjectLoaded":
                reply += "false"
            # unknown API name: QLC+ still replies with an empty payload
            await ws.send(reply)
        elif cmd[0] == "GM_VALUE" and len(cmd) >= 2:
            self.grand_master = max(0, min(255, int(cmd[1])))
            if self.vc_push_enabled:
                await self._broadcast(f"GM_VALUE|{self.grand_master}|{round(self.grand_master / 2.55):02d}%")
        elif cmd[0] in ("POLL", "QLC+CMD", "CH"):
            return
        elif len(cmd) >= 2 and cmd[0].isdigit():
            w = self.widgets.get(int(cmd[0]))
            if w is None or not cmd[1].lstrip("-").isdigit():
                return
            v = int(cmd[1]) & 0xFF                     # QLC+ casts to uchar
            if w.type == "Slider":
                w.value = v
                if self.vc_push_enabled:
                    await self._broadcast(f"{cmd[0]}|SLIDER|{v}|{round(v / 2.55)}%")
            elif w.type == "Button" and v and w.function is not None:   # toggle on press
                f = self.functions[w.function]
                await self.external_set_function(w.function, not f.running)
                w.value = 255 if f.running else 0
                if self.vc_push_enabled:
                    await self._broadcast(f"{cmd[0]}|BUTTON|{w.value}")


async def _main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9999)
    args = ap.parse_args()
    mock = MockQlcPlus(
        functions={0: MockFunction("Full Gym"), 1: MockFunction("Half Court"),
                   2: MockFunction("Stage Wash"), 3: MockFunction("Color Chase", "Chaser")},
        widgets={10: MockWidget("Master", "Slider", 255)},
        vc_push_enabled=True,
    )
    port = await mock.start("0.0.0.0", args.port)
    print(f"mock QLC+ on ws://0.0.0.0:{port}/qlcplusWS")
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(_main())
