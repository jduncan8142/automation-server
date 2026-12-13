"""Minimal asyncio X32/M32 OSC client sketch (python-osc used only as a codec).

Verified against mock_x32.py in this directory (see test_x32.py).
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from typing import Any

from pythonosc.osc_message import OscMessage, ParseError
from pythonosc.osc_message_builder import OscMessageBuilder

log = logging.getLogger("x32")

X32_PORT = 10023  # X-Air (XR12/16/18, X18) uses 10024

# ---------------------------------------------------------------------------
# Value conversion (Maillot, "Unofficial X32/M32 OSC Remote Protocol" v4.09-02,
# Appendix "Converting X32 fader data to decibels and vice-versa", doc p.131)
# ---------------------------------------------------------------------------
FADER_STEPS = 1024  # /…/mix/fader, /dca/N/fader: "level [0.0…1.0(+10dB), 1024]"
LEVEL_STEPS = 161   # sends, mlevel, solo/talk levels: "level [-90…+10, 161]"


def float_to_db(f: float) -> float:
    """OSC float [0..1] -> dB [-inf, +10]. 0.0 is -inf (doc shows '-oo')."""
    if f <= 0.0:
        return -math.inf
    if f >= 0.5:
        return f * 40.0 - 30.0
    if f >= 0.25:
        return f * 80.0 - 50.0
    if f >= 0.0625:
        return f * 160.0 - 70.0
    return f * 480.0 - 90.0


def db_to_float(db: float, steps: int = FADER_STEPS) -> float:
    """dB -> OSC float, quantised to the console's 'known values' (k/(steps-1)).

    Rounds to nearest step (doc p.13: off-grid floats are 'rounded to the nearest
    known value'; doc p.80: '-85.4' is kept as '-85.3').
    """
    if db == -math.inf or db <= -90.0:
        return 0.0
    db = min(db, 10.0)
    if db < -60.0:
        f = (db + 90.0) / 480.0
    elif db < -30.0:
        f = (db + 70.0) / 160.0
    elif db < -10.0:
        f = (db + 50.0) / 80.0
    else:
        f = (db + 30.0) / 40.0
    return quantize(f, steps)


def quantize(f: float, steps: int = FADER_STEPS) -> float:
    n = steps - 1
    return math.floor(min(max(f, 0.0), 1.0) * n + 0.5) / n


# ---------------------------------------------------------------------------
# Codec helpers
# ---------------------------------------------------------------------------
def encode(address: str, *args: Any) -> bytes:
    """Build an OSC datagram with *explicit* type tags.

    python-osc infers bool -> ',T'/',F' (no payload) and int -> ',i', both wrong
    for X32 floats/enums; so be strict: int->i, float->f, str->s, bytes->b.
    """
    b = OscMessageBuilder(address=address)
    for a in args:
        if isinstance(a, bool):
            raise TypeError("X32 enums/booleans are ints: send 0/1, not True/False")
        if isinstance(a, int):
            b.add_arg(a, "i")
        elif isinstance(a, float):
            b.add_arg(a, "f")
        elif isinstance(a, str):
            b.add_arg(a, "s")
        elif isinstance(a, bytes):
            b.add_arg(a, "b")
        else:
            raise TypeError(f"unsupported OSC arg {a!r}")
    return b.build().dgram


_NODE_RAW = b"node\x00\x00\x00\x00"
_NODE_FIX = b"/node\x00\x00\x00"  # same 8-byte length -> alignment preserved


def decode(data: bytes) -> tuple[str, list[Any]]:
    """Parse an X32 datagram. /node replies use address 'node' (no leading '/'),
    which python-osc rejects (dgram_is_message() requires b'/'), so patch it."""
    if data.startswith(_NODE_RAW):
        data = _NODE_FIX + data[8:]
    msg = OscMessage(data)
    return msg.address, list(msg.params)


# ---------------------------------------------------------------------------
# Rate limiter for slider drags: latest value wins, leading + trailing edge
# ---------------------------------------------------------------------------
class Coalescer:
    def __init__(self, send: Callable[[str, Any], None], interval: float = 1 / 30):
        self._send = send
        self._interval = interval
        self._pending: dict[str, Any] = {}
        self._last_sent: dict[str, float] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}

    def submit(self, key: str, value: Any) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()
        if key in self._timers:              # a flush is already scheduled
            self._pending[key] = value
            return
        due = self._last_sent.get(key, -math.inf) + self._interval
        if now >= due:                       # leading edge: send immediately
            self._last_sent[key] = now
            self._send(key, value)
        else:                                # trailing edge: send latest later
            self._pending[key] = value
            self._timers[key] = loop.call_at(due, self._flush, key)

    def _flush(self, key: str) -> None:
        self._timers.pop(key, None)
        if key in self._pending:
            self._last_sent[key] = asyncio.get_running_loop().time()
            self._send(key, self._pending.pop(key))


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class _Proto(asyncio.DatagramProtocol):
    def __init__(self, owner: "X32Client"):
        self.owner = owner

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.owner._on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        # Connected UDP socket: ICMP port-unreachable surfaces here as
        # ConnectionRefusedError (host up, nothing on 10023).
        log.debug("udp error: %r", exc)


class X32Client:
    """One UDP socket for everything: sends from an ephemeral port, the console
    replies to that same IP:port (doc p.6), so replies and /xremote pushes all
    arrive on this socket."""

    def __init__(
        self,
        host: str,
        port: int = X32_PORT,
        *,
        keepalive: float = 2.0,      # /xremote + /xinfo period (< 10 s expiry)
        offline_after: float = 6.0,  # no datagram for this long -> offline
        query_timeout: float = 0.3,
        query_retries: int = 3,
        fader_hz: float = 30.0,
    ):
        self.host, self.port = host, port
        self.keepalive, self.offline_after = keepalive, offline_after
        self.query_timeout, self.query_retries = query_timeout, query_retries
        self.state: dict[str, Any] = {}
        self.online = False
        self.info: list[Any] | None = None
        self.on_change: list[Callable[[str, Any], None]] = []
        self.on_online: list[Callable[[bool], Any]] = []
        self._transport: asyncio.DatagramTransport | None = None
        self._waiters: dict[str, asyncio.Future] = {}
        self._last_rx = -math.inf
        self._task: asyncio.Task | None = None
        self._coalescer = Coalescer(self._send_set, 1.0 / fader_hz)

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _Proto(self), remote_addr=(self.host, self.port)
        )
        self._task = asyncio.create_task(self._keepalive_loop())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        if self._transport:
            self._transport.close()

    # -- I/O ----------------------------------------------------------------
    def send(self, address: str, *args: Any) -> None:
        if self._transport is not None:
            self._transport.sendto(encode(address, *args))

    def _on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        self._last_rx = asyncio.get_running_loop().time()
        if not self.online:
            self._set_online(True)
        try:
            address, args = decode(data)
        except ParseError:
            log.warning("unparseable datagram from %s: %r", addr, data[:64])
            return
        key = address
        if address == "/node" and args:            # 'node' reply: key by node path
            key = "node:" + str(args[0]).split(" ", 1)[0]
        if address in ("/info", "/xinfo", "/status"):
            self.info = args if address == "/xinfo" else self.info
        elif args and address != "/node":
            value = args[0] if len(args) == 1 else args
            if self.state.get(address) != value:
                self.state[address] = value
                for cb in self.on_change:
                    cb(address, value)
        fut = self._waiters.pop(key, None)
        if fut and not fut.done():
            fut.set_result(args)

    async def query(self, address: str, *args: Any, key: str | None = None) -> list[Any]:
        """GET with timeout + retries (UDP is lossy). Coalesces concurrent GETs."""
        key = key or address
        for _ in range(self.query_retries):
            fut = self._waiters.get(key)
            if fut is None or fut.done():
                fut = asyncio.get_running_loop().create_future()
                self._waiters[key] = fut
            self.send(address, *args)
            try:
                return await asyncio.wait_for(asyncio.shield(fut), self.query_timeout)
            except asyncio.TimeoutError:
                continue
        self._waiters.pop(key, None)
        raise TimeoutError(f"no reply for {address}")

    async def node(self, path: str) -> str:
        """/node ,s <path> -> one text line, e.g. '/ch/01/config "Vox" 1 YE 1'."""
        path = path.lstrip("/")
        args = await self.query("/node", path, key="node:/" + path)
        return str(args[0]).rstrip("\n")

    # -- writes -------------------------------------------------------------
    def _send_set(self, address: str, value: Any) -> None:
        self.send(address, value)

    def set(self, address: str, value: Any) -> None:
        """Immediate SET. The console does NOT echo a SET back to its sender
        (only to *other* /xremote clients), so update the cache locally."""
        self.state[address] = value
        self._send_set(address, value)

    def set_fader(self, address: str, f: float, throttled: bool = True) -> None:
        f = quantize(float(f))                     # always ',f', on-grid
        self.state[address] = f
        if throttled:
            self._coalescer.submit(address, f)
        else:
            self._send_set(address, f)

    def set_on(self, address: str, on: bool) -> None:  # mix/on: 1 = ON (unmuted)
        self.set(address, 1 if on else 0)

    def scene(self, n: int) -> None:
        self.send("/-action/goscene", int(n))

    # -- liveness -----------------------------------------------------------
    def _set_online(self, value: bool) -> None:
        self.online = value
        log.info("X32 %s", "online" if value else "OFFLINE")
        for cb in self.on_online:
            res = cb(value)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)

    async def _keepalive_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            self.send("/xremote")   # no reply; renews 10 s push subscription
            self.send("/xinfo")     # always replies -> liveness probe
            await asyncio.sleep(self.keepalive)
            if self.online and loop.time() - self._last_rx > self.offline_after:
                self._set_online(False)
