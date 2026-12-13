"""X32/M32 UDP simulator (architecture §5.5, from ``docs/research/x32-osc-lab/mock_x32.py``).

A small protocol-level fake, **not** a full console emulator. It models what the ``x32.osc`` driver
depends on (X32 research §2-§7):

- replies go to the sender's IP:port, from the simulator's one socket;
- ``/info``, ``/xinfo`` and ``/status`` replies;
- GET (no arguments) of faders (``,f`` on the 1024-step grid), on/mute switches (``,i``) and
  ``…/config/name`` strings (``,s``, at most 12 characters);
- SET stores the value and pushes it to the **other** live ``/xremote`` subscribers only when it
  changed; there is **no echo to the sender**;
- ``/xremote``: four slots (``xremote_slots``) tracked by IP:port, each valid for ``xremote_ttl_s``
  (10 s); a fifth client is silently ignored until a slot expires;
- ``/node ,s <path>`` replies with the slash-less ``node`` address the real console uses;
- ``/load ,si scene|snippet N`` replies ``/load ,si <type> 1`` (loaded) or ``0`` (empty slot or an
  unsupported type) and applies that slot's parameter values. Whether a recall pushes the changes to
  subscribers is UNVERIFIED on hardware, so by default it does **not** (``push_on_load``);
- configurable random packet loss in both directions (``loss``, seeded with ``rng``), plus targeted
  fault injection: replies (never pushes) for the addresses in ``drop_replies_for`` are not sent.

Names are printable ASCII only (the OSC string type is ASCII); a SET with any other text is ignored.

Type-tag mismatches on SET (for example ``,i`` sent to a fader) are ignored, which is the conservative
choice; real-console behaviour is UNVERIFIED (X32 research §6.4). Time comes from a
:class:`~automation_server.clock.Clock`, so tests can expire ``/xremote`` slots with a ``FakeClock``.

Run standalone with ``automation-server simulate x32 --port 10023``.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Iterable, Mapping
from typing import Any, Final

from automation_server.clock import Clock, SystemClock
from automation_server.core.mapping import clamp01, x32_quantize, x32_same_step
from automation_server.drivers.common.osc import OscArg, OscMessage, decode, encode

__all__ = ["X32Simulator", "default_state", "serve"]

log = logging.getLogger(__name__)

SLOTS_PER_TABLE: Final = 100
"""Scenes and snippets are numbered 0-99."""
NAME_MAX: Final = 12
"""The console truncates names to 12 characters."""
LOAD_TYPES: Final = ("scene", "snippet")
_NODE_RAW: Final = b"node\x00\x00\x00\x00"
_SceneTable = Mapping[int, Mapping[str, Any]]


def default_state() -> dict[str, Any]:
    """A fresh console: every strip at 0 dB (step 767) and on, mute groups off, names empty."""
    state: dict[str, Any] = {}
    zero_db = x32_quantize(0.75)

    def strip(prefix: str) -> None:
        state[f"{prefix}/mix/fader"] = zero_db
        state[f"{prefix}/mix/on"] = 1
        state[f"{prefix}/config/name"] = ""

    for n in range(1, 33):
        strip(f"/ch/{n:02d}")
    for n in range(1, 9):
        strip(f"/auxin/{n:02d}")
        strip(f"/fxrtn/{n:02d}")
        state[f"/dca/{n}/fader"] = zero_db
        state[f"/dca/{n}/on"] = 1
        state[f"/dca/{n}/config/name"] = ""
    for n in range(1, 17):
        strip(f"/bus/{n:02d}")
    for n in range(1, 7):
        strip(f"/mtx/{n:02d}")
        state[f"/config/mute/{n}"] = 0
    strip("/main/st")
    strip("/main/m")
    state["/-show/prepos/current"] = 0
    return state


class _SimProtocol(asyncio.DatagramProtocol):
    def __init__(self, owner: X32Simulator) -> None:
        self._owner = owner

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        self._owner._on_datagram(data, (str(addr[0]), int(addr[1])))

    def error_received(self, exc: Exception) -> None:  # ICMP from a client that went away
        log.debug("x32 simulator: socket error %r", exc)


class X32Simulator:
    """An in-process UDP X32. ``port=0`` picks an ephemeral port (see :attr:`address` after start).

    ``scenes`` / ``snippets``: ``None`` (default) makes every slot 0-99 loadable without changing
    anything; a mapping makes exactly those slots loadable, each applying its ``{address: value}``.
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        loss: float = 0.0,
        xremote_slots: int = 4,
        xremote_ttl_s: float = 10.0,
        rng: random.Random | None = None,
        clock: Clock | None = None,
        name: str = "X32-SIM",
        model: str = "X32",
        firmware: str = "4.06",
        scenes: _SceneTable | None = None,
        snippets: _SceneTable | None = None,
        push_on_load: bool = False,
        record: bool = True,
        drop_replies_for: Iterable[str] = (),
    ) -> None:
        if not 0.0 <= loss < 1.0:
            raise ValueError("loss must be in [0, 1)")
        if xremote_slots < 0 or xremote_ttl_s <= 0:
            raise ValueError("xremote_slots must be >= 0 and xremote_ttl_s > 0")
        self.host = host
        self.port = port
        self.loss = loss
        self.xremote_slots = xremote_slots
        self.xremote_ttl_s = xremote_ttl_s
        self.rng = rng or random.Random()
        self.clock: Clock = clock or SystemClock()
        self.name = name
        self.model = model
        self.firmware = firmware
        self.scenes = scenes
        self.snippets = snippets
        self.push_on_load = push_on_load
        self.record = record
        self.drop_replies_for: set[str] = set(drop_replies_for)
        """Fault injection: replies to these addresses (``/xinfo``, ``/load``, a GET's address, …) are
        silently dropped; pushes to subscribers are not affected. Tests change it at will."""
        self.state: dict[str, Any] = default_state()
        """Console parameters by OSC address (tests read and write this directly; a direct write is a
        silent change that is *not* pushed to subscribers)."""
        self.received: list[tuple[str, tuple[Any, ...]]] = []
        """Every decoded datagram that survived the simulated loss, for assertions (when ``record``)."""
        self.clients: dict[tuple[str, int], float] = {}
        """``/xremote`` subscribers: ``(ip, port)`` → monotonic expiry."""
        self._transport: asyncio.DatagramTransport | None = None

    # ------------------------------------------------------------------ lifecycle
    @property
    def address(self) -> tuple[str, int]:
        return (self.host, self.port)

    @property
    def running(self) -> bool:
        return self._transport is not None

    async def start(self) -> tuple[str, int]:
        """Bind and serve. After a :meth:`stop`, starting again reuses the same port (a console reboot)."""
        if self._transport is not None:
            return self.address
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _SimProtocol(self), local_addr=(self.host, self.port)
        )
        self._transport = transport
        sockname = transport.get_extra_info("sockname")
        self.host, self.port = str(sockname[0]), int(sockname[1])
        self.clients.clear()  # a rebooted console has no subscribers
        return self.address

    async def stop(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
            await asyncio.sleep(0)  # let the transport's close callback release the socket
        self.clients.clear()

    # ------------------------------------------------------------------ test helpers
    def set_external(self, address: str, value: Any) -> None:
        """Change a parameter as if from the desk and push it to every live ``/xremote`` subscriber.

        Raises ``KeyError`` for an unknown address. Like the console, nothing is pushed when the value
        does not change.
        """
        if address not in self.state:
            raise KeyError(address)
        new = _coerce_external(self.state[address], value)
        if new is None:
            raise TypeError(f"{value!r} does not fit {address} ({type(self.state[address]).__name__})")
        self._store(address, new, exclude=None)

    def subscribers(self) -> list[tuple[str, int]]:
        """``/xremote`` clients whose slot has not expired."""
        now = self.clock.monotonic()
        return [addr for addr, expiry in self.clients.items() if expiry > now]

    def send_raw(self, data: bytes, addr: tuple[str, int]) -> None:
        """Send arbitrary bytes from the console's socket (garbage/robustness tests); no loss applied."""
        if self._transport is not None:
            self._transport.sendto(data, addr)

    def count(self, address: str, *, with_args: bool | None = None) -> int:
        """How many recorded datagrams had ``address`` (optionally only GETs or only SETs)."""
        return sum(
            1 for a, args in self.received if a == address and (with_args is None or bool(args) is with_args)
        )

    # ------------------------------------------------------------------ protocol
    def _lost(self) -> bool:
        return self.loss > 0.0 and self.rng.random() < self.loss

    def _tx(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._transport is None or self._lost():
            return
        self._transport.sendto(data, addr)

    def _reply(self, addr: tuple[str, int], address: str, *args: OscArg) -> None:
        if address in self.drop_replies_for:
            return
        self._tx(encode(address, *args), addr)

    def _on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._lost():
            return
        message = decode(data)
        if message is None:
            return  # the console ignores what it cannot parse
        if self.record:
            self.received.append((message.address, message.args))
        try:
            self._dispatch(message, addr)
        except Exception:  # a simulator bug must not stop the socket
            log.exception("x32 simulator: failed to handle %s", message.address)

    def _dispatch(self, message: OscMessage, addr: tuple[str, int]) -> None:
        address, args = message.address, message.args
        match address:
            case "/info":
                self._reply(addr, "/info", "V2.05", "osc-server", self.model, self.firmware)
            case "/xinfo":
                self._reply(addr, "/xinfo", self.host, self.name, self.model, self.firmware)
            case "/status":
                self._reply(addr, "/status", "active", self.host, "osc-server")
            case "/xremote":
                self._subscribe(addr)
            case "/unsubscribe":
                self.clients.pop(addr, None)
            case "/node":
                if args and isinstance(args[0], str):
                    self._node(addr, args[0])
            case "/load":
                if len(args) == 2 and isinstance(args[0], str) and type(args[1]) is int:
                    ok = self._load(args[0], args[1])
                    self._reply(addr, "/load", args[0], 1 if ok else 0)
            case "/-action/goscene" | "/-action/gosnippet":
                if len(args) == 1 and type(args[0]) is int:  # no status reply (UNVERIFIED on hardware)
                    self._load("scene" if address.endswith("goscene") else "snippet", args[0])
            case _ if address in self.state:
                if not args:
                    self._reply(addr, address, self.state[address])
                elif len(args) == 1:
                    new = _coerce_set(self.state[address], args[0])
                    if new is not None:  # type mismatch: ignored (see module docstring)
                        self._store(address, new, exclude=addr)
            case _:
                pass  # unknown address: the console stays silent

    def _subscribe(self, addr: tuple[str, int]) -> None:
        now = self.clock.monotonic()
        self.clients = {a: expiry for a, expiry in self.clients.items() if expiry > now}
        if addr in self.clients or len(self.clients) < self.xremote_slots:
            self.clients[addr] = now + self.xremote_ttl_s
        # else: a fifth client is ignored (X32.c MAX_CLIENTS; real console UNVERIFIED)

    def _store(self, address: str, value: Any, *, exclude: tuple[str, int] | None) -> bool:
        current = self.state[address]
        if _same(current, value):
            return False  # unchanged: nothing is pushed (X32.c funct_params)
        data = encode(address, value)  # before the state changes: a value that cannot go out is refused
        self.state[address] = value
        for client in self.subscribers():
            if client != exclude:
                self._tx(data, client)
        return True

    def _load(self, kind: str, number: int) -> bool:
        if kind not in LOAD_TYPES or not 0 <= number < SLOTS_PER_TABLE:
            return False
        table = self.scenes if kind == "scene" else self.snippets
        if table is not None and number not in table:
            return False  # empty slot
        changes = {} if table is None else table[number]
        for address, value in changes.items():
            new = _coerce_external(self.state[address], value)
            if new is None:
                continue
            if self.push_on_load:
                self._store(address, new, exclude=None)
            else:
                self.state[address] = new
        if kind == "scene":
            if self.push_on_load:
                self._store("/-show/prepos/current", number, exclude=None)
            else:
                self.state["/-show/prepos/current"] = number
        return True

    def _node(self, addr: tuple[str, int], path: str) -> None:
        path = "/" + path.strip().lstrip("/")
        values = [_node_text(self.state[k]) for k in self.state if k.startswith(path + "/")]
        line = f"{path} {' '.join(values)}\n"
        raw = encode("/node", line)
        self._tx(_NODE_RAW + raw[8:], addr)  # the real console replies without the leading '/'


# ---------------------------------------------------------------------- value helpers
def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return x32_same_step(a, b)
    return type(a) is type(b) and a == b


def _coerce_set(current: Any, value: Any) -> Any:
    """A client SET: the type tag must match the parameter (strict, like a careful console)."""
    if isinstance(current, float):
        return x32_quantize(clamp01(value)) if type(value) is float else None
    if isinstance(current, int):
        return value if type(value) is int else None
    if isinstance(current, str):
        return value[:NAME_MAX] if _is_name(value) else None
    return None


def _coerce_external(current: Any, value: Any) -> Any:
    """A desk/test change: lenient about Python types (ints for faders, bools for switches)."""
    if isinstance(current, float):
        return x32_quantize(clamp01(float(value))) if isinstance(value, int | float) else None
    if isinstance(current, int):
        return int(value) if isinstance(value, int | bool) else None
    if isinstance(current, str):
        return value[:NAME_MAX] if _is_name(value) else None
    return None


def _is_name(value: Any) -> bool:
    """Printable ASCII only: anything else cannot be sent back as an OSC string."""
    return isinstance(value, str) and value.isascii() and value.isprintable()


def _node_text(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4f}"
    if isinstance(value, str):
        return f'"{value}"'
    return str(value)


async def serve(host: str = "127.0.0.1", port: int = 10023, **options: Any) -> None:
    """Run an :class:`X32Simulator` until cancelled (``automation-server simulate x32``).

    ``options`` are passed to :class:`X32Simulator` (for example ``loss=0.1``). Recording of received
    datagrams is off unless ``record=True`` is passed, so a long-running simulator does not grow.
    """
    options.setdefault("record", False)
    simulator = X32Simulator(host=host, port=port, **options)
    bound_host, bound_port = await simulator.start()
    print(f"X32 simulator listening on udp://{bound_host}:{bound_port} (Ctrl+C to stop)", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await simulator.stop()
