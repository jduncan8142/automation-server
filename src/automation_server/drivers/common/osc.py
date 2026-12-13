"""OSC 1.0 codec on top of python-osc, used only as an encoder/decoder (X32 research §8-9).

python-osc's type inference is a trap for consoles: ``True`` encodes as ``,T`` with no payload and
large ints silently become ``,h``. :func:`encode` therefore uses explicit type tags only:

==========  ======  ===============================================================
Python      tag     notes
==========  ======  ===============================================================
``float``   ``f``   finite, float32 range (faders and levels are always ``,f``)
``int``     ``i``   signed 32-bit; ``bool`` is **rejected** (send 0/1)
``str``     ``s``   ASCII
``bytes``   ``b``   blob
==========  ======  ===============================================================

:func:`decode` never raises: anything malformed returns ``None``. It accepts only the tags the
supported devices send (``i f s b T F N``; no 64-bit ``h``/``d``), walks the arguments itself before
python-osc parses them (a negative or overlong blob size, an unterminated string or trailing bytes →
``None``) and rejects non-finite floats, so a hostile datagram can never inject NaN/inf downstream.
It patches the X32 ``/node`` reply quirk (the console replies with address ``node``, without the
leading slash, which python-osc's dispatcher would drop) by rewriting the first 8 bytes, which keeps
alignment.

**Source filtering is the driver's job** (architecture §5.3-5.4): OSC has no authentication, so
drivers use a *connected* UDP socket (``remote_addr=(host, port)``, which the kernel filters) or, for
an unconnected listener, drop every datagram whose source IP is not the configured device's, and
type-check ``args[0]`` before mapping it.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

from pythonosc.osc_message import OscMessage as _PyOscMessage
from pythonosc.osc_message_builder import OscMessageBuilder

__all__ = ["OscArg", "OscEncodeError", "OscMessage", "OscValue", "decode", "encode"]

OscArg = int | float | str | bytes
"""What :func:`encode` accepts."""
OscValue = int | float | str | bytes | bool | None
"""What :func:`decode` may return (``T``/``F``/``N`` tags decode to ``True``/``False``/``None``)."""

INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1
FLOAT32_MAX = 3.4028234663852886e38
MAX_DATAGRAM = 65_507  # max UDP payload over IPv4

_NODE_RAW = b"node\x00\x00\x00\x00"
_NODE_FIX = b"/node\x00\x00\x00"  # same 8-byte length -> alignment preserved
_DECODABLE = (int, float, str, bytes, bool, type(None))
_ALLOWED_TAGS = frozenset("ifsbTFN")


class OscEncodeError(TypeError):
    """An address or argument cannot be encoded safely."""


@dataclass(frozen=True, slots=True)
class OscMessage:
    """A decoded OSC message."""

    address: str
    args: tuple[OscValue, ...] = ()

    @property
    def first(self) -> OscValue:
        """The first argument, or None when there are none."""
        return self.args[0] if self.args else None


def _check_address(address: str) -> None:
    if not isinstance(address, str) or not address.startswith("/"):
        raise OscEncodeError(f"OSC address must be a string starting with '/': {address!r}")
    if not address.isascii() or any(c.isspace() or c in "#\x00" for c in address):
        raise OscEncodeError(f"OSC address contains forbidden characters: {address!r}")


def encode(address: str, *args: OscArg) -> bytes:
    """Build an OSC datagram with explicit type tags (see module docstring)."""
    _check_address(address)
    builder = OscMessageBuilder(address=address)
    for arg in args:
        if isinstance(arg, bool):
            raise OscEncodeError("booleans are ambiguous on the wire: send int 0/1 instead")
        if isinstance(arg, int):
            if not INT32_MIN <= arg <= INT32_MAX:
                raise OscEncodeError(f"int {arg} does not fit in 32 bits")
            builder.add_arg(arg, "i")
        elif isinstance(arg, float):
            if not math.isfinite(arg) or abs(arg) > FLOAT32_MAX:
                raise OscEncodeError(f"float {arg!r} is not a finite float32")
            builder.add_arg(arg, "f")
        elif isinstance(arg, str):
            if not arg.isascii() or "\x00" in arg:
                raise OscEncodeError(f"OSC strings must be ASCII without NUL: {arg!r}")
            builder.add_arg(arg, "s")
        elif isinstance(arg, bytes | bytearray):
            builder.add_arg(bytes(arg), "b")
        else:
            raise OscEncodeError(f"unsupported OSC argument type {type(arg).__name__}: {arg!r}")
    return builder.build().dgram


def decode(data: bytes) -> OscMessage | None:
    """Parse one OSC message datagram. Returns ``None`` for bundles and anything malformed."""
    if not isinstance(data, bytes | bytearray | memoryview):
        return None
    raw = bytes(data)
    if not raw or len(raw) > MAX_DATAGRAM or len(raw) % 4 != 0:
        return None
    if raw.startswith(_NODE_RAW):
        raw = _NODE_FIX + raw[8:]
    if not raw.startswith(b"/"):
        return None  # bundles ("#bundle") and garbage
    if not _tags_ok(raw) or not _args_ok(raw):
        return None  # checked first: python-osc logs a warning per unknown tag (log flooding)
    try:
        message = _PyOscMessage(raw)
        address = message.address
        params = tuple(message.params)
    except Exception:
        # python-osc raises its own ParseError plus IndexError, struct.error, UnicodeDecodeError, …
        # on hostile input; a datagram from the network must never take a driver task down.
        return None
    if not isinstance(address, str) or not address.startswith("/"):
        return None
    if not all(isinstance(p, _DECODABLE) for p in params):
        return None  # MIDI tuples, timetags, arrays: not used by any supported device
    if any(isinstance(p, float) and not math.isfinite(p) for p in params):
        return None  # NaN/inf would drive a level to 0 or 1 or break JSON downstream
    return OscMessage(address, params)


def _padded(n: int) -> int:
    return (n // 4 + 1) * 4


def _args_ok(raw: bytes) -> bool:
    """Walk the arguments: every size is sane and the arguments end exactly at the datagram's end."""
    end = raw.find(b"\x00")
    offset = _padded(end)
    if offset >= len(raw):
        return True  # address only
    tag_end = raw.find(b"\x00", offset)
    tags = raw[offset + 1 : tag_end].decode("ascii")
    pos = _padded(tag_end - offset) + offset
    for tag in tags:
        if tag in "if":
            pos += 4
        elif tag == "s":
            nul = raw.find(b"\x00", pos)
            if nul < 0:
                return False
            pos += _padded(nul - pos)
        elif tag == "b":
            if pos + 4 > len(raw):
                return False
            (size,) = struct.unpack(">i", raw[pos : pos + 4])
            if size < 0:
                return False
            pos += 4 + (size + 3) // 4 * 4
        # T, F, N carry no payload
        if pos > len(raw):
            return False
    return pos == len(raw)


def _tags_ok(raw: bytes) -> bool:
    """True when the type-tag string is absent or uses only tags we can decode."""
    end = raw.find(b"\x00")
    if end <= 0:
        return False
    offset = (end // 4 + 1) * 4
    if offset >= len(raw):
        return offset == len(raw)  # address only: no arguments (the X32 tolerates this)
    if raw[offset : offset + 1] != b",":
        return False
    tag_end = raw.find(b"\x00", offset)
    if tag_end < 0:
        return False
    tags = raw[offset + 1 : tag_end]
    return tags.isascii() and all(chr(c) in _ALLOWED_TAGS for c in tags)
