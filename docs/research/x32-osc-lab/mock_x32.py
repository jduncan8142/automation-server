"""Tiny asyncio X32 mock for tests (NOT a full emulator).

Behaviours modelled on the Maillot protocol doc + his X32.c emulator:
  * UDP, replies to the sender's IP:port (doc p.6)
  * /info /xinfo /status replies (doc p.10-12)
  * GET (no args) -> reply to sender; SET -> store, NO echo to sender,
    echo to *other* /xremote clients only if the value changed (X32.c Xsend()/funct_params())
  * /xremote: max 4 clients, expires after `xremote_ttl` s (doc p.9; X32.c MAX_CLIENTS=4)
  * /node ,s <path> -> reply address 'node' (no leading slash) (doc p.8, X32.c:5360)
  * level floats snapped to k/1023 (doc p.13 'rounded to the nearest known value')
  * optional random packet loss in both directions
Type-tag mismatches (e.g. ',i' to a float param) are ignored here: conservative
choice, real-console behaviour is UNVERIFIED.
"""
from __future__ import annotations

import asyncio
import math
import random
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from x32lib import decode, encode, quantize  # noqa: E402


def default_params() -> dict[str, tuple[str, object]]:
    p: dict[str, tuple[str, object]] = {}

    def strip(prefix: str, name: str):
        p[f"{prefix}/mix/fader"] = ("f", 0.75)
        p[f"{prefix}/mix/on"] = ("i", 1)
        p[f"{prefix}/config/name"] = ("s", name)

    for n in range(1, 33):
        strip(f"/ch/{n:02d}", f"CH{n:02d}")
    for n in range(1, 9):
        strip(f"/auxin/{n:02d}", f"AUX{n}")
        strip(f"/fxrtn/{n:02d}", f"FXR{n}")
        p[f"/dca/{n}/fader"] = ("f", 0.75)
        p[f"/dca/{n}/on"] = ("i", 1)
        p[f"/dca/{n}/config/name"] = ("s", f"DCA{n}")
    for n in range(1, 17):
        strip(f"/bus/{n:02d}", f"BUS{n:02d}")
    for n in range(1, 7):
        strip(f"/mtx/{n:02d}", f"MTX{n}")
        p[f"/config/mute/{n}"] = ("i", 0)
    strip("/main/st", "LR")
    strip("/main/m", "M/C")
    p["/-show/prepos/current"] = ("i", 0)
    return p


class MockX32(asyncio.DatagramProtocol):
    def __init__(self, xremote_ttl: float = 10.0, drop: float = 0.0, name: str = "Mock X32"):
        self.params = default_params()
        self.xremote_ttl = xremote_ttl
        self.drop = drop
        self.name = name
        self.clients: dict[tuple[str, int], float] = {}  # addr -> expiry (monotonic)
        self.rx_count: dict[str, int] = {}
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport):
        self.transport = transport

    def _tx(self, data: bytes, addr):
        if self.drop and random.random() < self.drop:
            return
        self.transport.sendto(data, addr)

    def datagram_received(self, data: bytes, addr):
        if self.drop and random.random() < self.drop:
            return
        try:
            address, args = decode(data)
        except Exception:
            return
        self.rx_count[address] = self.rx_count.get(address, 0) + 1
        ip = addr[0]
        if address == "/info":
            self._tx(encode("/info", "V2.05", "osc-server", "X32", "4.06"), addr)
        elif address == "/xinfo":
            self._tx(encode("/xinfo", ip, self.name, "X32", "4.06"), addr)
        elif address == "/status":
            self._tx(encode("/status", "active", ip, "osc-server"), addr)
        elif address == "/xremote":
            now = time.monotonic()
            self.clients = {a: e for a, e in self.clients.items() if e > now}
            if addr in self.clients or len(self.clients) < 4:
                self.clients[addr] = now + self.xremote_ttl
        elif address == "/unsubscribe":
            self.clients.pop(addr, None)
        elif address == "/node" and args:
            path = "/" + str(args[0]).lstrip("/")
            vals = [self._fmt(k) for k in self.params if k.startswith(path + "/")]
            line = f"{path} {' '.join(vals)}\n"
            raw = encode("/node", line)
            self._tx(b"node\x00\x00\x00\x00" + raw[8:], addr)  # real X32: no leading '/'
        elif address == "/-action/goscene" and args:
            self._set("/-show/prepos/current", ("i", int(args[0])), addr)
        elif address in self.params:
            tag, cur = self.params[address]
            if not args:  # GET
                self._tx(encode(address, cur), addr)
            else:         # SET
                v = args[0]
                if tag == "f" and isinstance(v, float):
                    self._set(address, ("f", quantize(min(max(v, 0.0), 1.0))), addr)
                elif tag == "i" and isinstance(v, int):
                    self._set(address, ("i", v), addr)
                elif tag == "s" and isinstance(v, str):
                    self._set(address, ("s", v[:12]), addr)
                # else: type mismatch ignored (see module docstring)

    def _fmt(self, k: str) -> str:
        tag, v = self.params[k]
        return f"{v:.4f}" if tag == "f" else str(v)

    def _set(self, address: str, tv: tuple[str, object], sender):
        if self.params.get(address) == tv:
            return
        self.params[address] = tv
        data = encode(address, tv[1])
        now = time.monotonic()
        for a, exp in list(self.clients.items()):
            if a != sender and exp > now:
                self._tx(data, a)


async def serve(host: str = "127.0.0.1", port: int = 10023, **kw):
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(
        lambda: MockX32(**kw), local_addr=(host, port)
    )
    return transport, proto


if __name__ == "__main__":
    async def main():
        _, proto = await serve(port=int(sys.argv[1]) if len(sys.argv) > 1 else 10023)
        print("mock X32 listening", flush=True)
        await asyncio.Event().wait()

    asyncio.run(main())
