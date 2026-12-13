"""QLC+ OSC input simulator (architecture §5.5).

Records every datagram (to assert pulse shape and timing), models Toggle buttons in Solo Frames
(each frame is a set of paths: a press toggles that button, and turning one on releases the others
in its frame), tracks slider values for every other path, and can send feedback floats to a
configured target.

Input values follow QLC+ 4.14.4's OSC plugin (QLC+ research §3): a float ``f`` becomes the byte
``(char)(255·f)`` (truncated; out-of-range values wrap), an int below 256 is taken as-is, and a
message without a numeric argument is dropped. A Toggle button acts on a **press**: QLC+'s
``VCButton::slotInputValueChanged`` calls ``pressFunction()`` for *every* input value above 0
(``vcbutton.cpp#L546-L576``), so two ``1.0`` without a ``0.0`` in between toggle twice; the trailing
``0.0`` of a pulse does nothing. ``edge_triggered=True`` models a controller/profile that only passes
changes instead (UNVERIFIED which one a given input chain behaves like on hardware).

Feedback goes out from the simulator's own socket, as QLC+ sends it from the lighting PC: ``1.0`` /
``0.0`` for buttons that changed state, the slider value for sliders.

Standalone (:func:`serve`) it records nothing but counters and prints each datagram with control
characters escaped; it is a development tool and warns when bound to a non-loopback address.
"""

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import Callable, Iterable
from typing import Any

from automation_server.clock import Clock, SystemClock
from automation_server.drivers.common.osc import OscValue, decode, encode
from automation_server.drivers.qlcplus.hashing import qlc_ui_channel

__all__ = ["QlcOscSimulator", "serve"]


def qlc_input_value(arg: OscValue) -> int | None:
    """The byte QLC+ 4.14.4 makes of an OSC argument, or ``None`` when it is not numeric."""
    if isinstance(arg, bool) or arg is None:
        return None
    if isinstance(arg, float):
        return int(255.0 * arg) & 0xFF  # (char) cast: truncates, and out-of-range values wrap
    if isinstance(arg, int):
        return arg if 0 <= arg < 256 else int(arg / 0xFFFFFF) & 0xFF
    return None


class _Receiver(asyncio.DatagramProtocol):
    def __init__(self, sim: QlcOscSimulator) -> None:
        self._sim = sim

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self._sim._on_datagram(data, addr)


class QlcOscSimulator:
    """An in-process UDP QLC+ OSC input. ``port=0`` picks an ephemeral port.

    ``solo_frame`` is a shorthand for a single frame; ``solo_frames`` takes any number of them.
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        solo_frame: Iterable[str] = (),
        solo_frames: Iterable[Iterable[str]] = (),
        feedback_to: tuple[str, int] | None = None,
        clock: Clock | None = None,
        echo: bool = False,
        edge_triggered: bool = False,
        record: bool = True,
        on_button: Callable[[str, bool], None] | None = None,
        on_level: Callable[[str, int], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        frames = [tuple(frame) for frame in solo_frames]
        if solo_frame := tuple(solo_frame):
            frames.insert(0, solo_frame)
        self.frames: list[tuple[str, ...]] = frames
        """Solo Frames, each a tuple of Toggle button paths."""
        self._frame_of: dict[str, int] = {path: i for i, frame in enumerate(frames) for path in frame}
        self.feedback_to = feedback_to
        """Where feedback goes (the universe's feedback IP and 9000 + (universe − 1)); None = off."""
        self.clock: Clock = clock or SystemClock()
        self.echo = echo
        """Print every datagram (standalone use)."""
        self.edge_triggered = edge_triggered
        """Toggle only when the input goes from 0 to non-zero (default: on every value above 0)."""
        self.record = record
        """Keep every datagram in :attr:`received` / :attr:`datagrams` / :attr:`feedback_sent`."""
        self.on_button = on_button
        """Called with ``(path, on)`` for every button a press turned on or off (a released Solo Frame
        sibling included); not for :meth:`set_button`. The linked ``simulate qlcplus`` uses it to start
        and stop the button's function."""
        self.on_level = on_level
        """Called with ``(path, byte)`` for every slider input (the byte QLC+ makes of the value)."""
        self.received: list[tuple[float, str, tuple[Any, ...]]] = []
        """``(monotonic_ts, address, args)`` for every datagram."""
        self.datagrams: list[bytes] = []
        """Raw datagrams, for type-tag assertions."""
        self._active: dict[int, str] = {}
        self.levels: dict[str, float] = {}
        self.toggles = 0
        """Number of button toggles (presses on a solo-frame button)."""
        self.malformed = 0
        self.datagram_count = 0
        self.feedback_sent: list[tuple[str, float]] = []
        self._inputs: dict[str, int] = {}
        self._transport: asyncio.DatagramTransport | None = None

    @property
    def address(self) -> tuple[str, int]:
        return (self.host, self.port)

    @property
    def active(self) -> str | None:
        """The toggled-on path of the first (or only) Solo Frame, if any."""
        return self._active.get(0)

    @property
    def active_paths(self) -> set[str]:
        """The toggled-on path of every Solo Frame."""
        return set(self._active.values())

    async def start(self) -> tuple[str, int]:
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _Receiver(self), local_addr=(self.host, self.port)
        )
        self.port = int(self._transport.get_extra_info("sockname")[1])
        return self.host, self.port

    async def stop(self) -> None:
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()

    def pulses(self, address: str) -> list[tuple[float, float]]:
        """``(ts, value)`` of every float sent to ``address``."""
        return [(ts, args[0]) for ts, path, args in self.received if path == address and args]

    # ------------------------------------------------------------------ "desk" side
    def external_press(self, path: str) -> None:
        """Someone pressed a solo-frame button in the Virtual Console (sends feedback)."""
        self._toggle(path)

    def set_button(self, path: str, on: bool) -> None:
        """Turn a solo-frame button on or off without a press: its function was started or stopped by
        other means (the web API, the desk), and QLC+ shows the button's state from its function.
        Sends feedback for what changed; never calls :attr:`on_button`."""
        frame = self._frame_of.get(path)
        if frame is None:
            raise KeyError(f"{path!r} is not in a Solo Frame")
        active = self._active.get(frame)
        if on and active != path:
            self._active[frame] = path
            if active is not None:
                self._feedback(active, 0.0)
            self._feedback(path, 1.0)
        elif not on and active == path:
            del self._active[frame]
            self._feedback(path, 0.0)

    def send_feedback(self, path: str, value: float) -> None:
        """Send one feedback float to :attr:`feedback_to`."""
        if self._transport is None or self.feedback_to is None:
            raise RuntimeError("simulator not started or feedback_to not set")
        self._transport.sendto(encode(path, float(value)), self.feedback_to)
        if self.record:
            self.feedback_sent.append((path, float(value)))

    # ------------------------------------------------------------------ input
    def _on_datagram(self, data: bytes, addr: Any) -> None:
        message = decode(data)
        if message is None:
            self.malformed += 1
            return
        self.datagram_count += 1
        if self.record:
            self.datagrams.append(bytes(data))
            self.received.append((self.clock.monotonic(), message.address, message.args))
        if self.echo:
            channel = qlc_ui_channel(message.address)
            print(f"{message.address!r} {list(message.args)!r} (QLC+ input channel {channel})", flush=True)
        value = qlc_input_value(message.first)
        if value is None:
            return  # QLC+ drops messages without a numeric argument
        previous = self._inputs.get(message.address, 0)
        if self.record or message.address in self._frame_of:  # bounded when not recording
            self._inputs[message.address] = value
        if message.address in self._frame_of:
            if value > 0 and (previous == 0 or not self.edge_triggered):
                self._toggle(message.address)
            return
        first = message.first
        if self.record:
            self.levels[message.address] = float(first) if isinstance(first, float) else value / 255
        self._feedback(message.address, value / 255)
        if self.on_level is not None:
            self.on_level(message.address, value)

    def _toggle(self, path: str) -> None:
        self.toggles += 1
        frame = self._frame_of.get(path)
        if frame is None:
            raise KeyError(f"{path!r} is not in a Solo Frame")
        if self._active.get(frame) == path:
            del self._active[frame]  # re-pressing a Toggle button turns the look off
            self._feedback(path, 0.0)
            self._button_changed(path, False)
            return
        released = self._active.get(frame)
        self._active[frame] = path
        if released is not None:
            self._feedback(released, 0.0)
            self._button_changed(released, False)
        self._feedback(path, 1.0)
        self._button_changed(path, True)

    def _button_changed(self, path: str, on: bool) -> None:
        if self.on_button is not None:
            self.on_button(path, on)

    def _feedback(self, path: str, value: float) -> None:
        if self._transport is not None and self.feedback_to is not None:
            self.send_feedback(path, value)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def serve(host: str = "127.0.0.1", port: int = 7700, **options: Any) -> None:
    """Run a :class:`QlcOscSimulator` until cancelled (``automation-server simulate qlcplus-osc``).

    Prints every datagram with the QLC+ input channel its path maps to. Options are the
    :class:`QlcOscSimulator` keywords (``solo_frames``, ``feedback_to``, …)."""
    options.setdefault("echo", True)
    options.setdefault("record", False)
    sim = QlcOscSimulator(host=host, port=port, **options)
    await sim.start()
    print(f"QLC+ OSC input simulator on udp://{sim.host}:{sim.port}; Ctrl+C to stop", flush=True)
    if not _is_loopback(host):
        print(f"warning: listening on {host}, reachable from the network", flush=True)
    try:
        await asyncio.Future()
    finally:
        await sim.stop()
