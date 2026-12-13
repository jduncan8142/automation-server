"""QLC+ 4.14.4 WebSocket API wire format: building requests, parsing frames, resolving names.

Pure functions, no I/O (QLC+ research §2.4-2.7, §2.10). The rules this module enforces:

- **Text frames, fields split on ``|``, no escaping, no request ids.** Replies are
  ``QLC+API|<cmd>|<payload…>``; pushes are ``FUNCTION|<id>|Running|Stopped`` (always wired) and
  ``GM_VALUE|<value>|<display>`` (only after the VC page was fetched on 4.x, always on 5.x).
- **Integers only.** QLC+ parses every number with ``QString::toInt()``, so ``"1.0"`` reads as 0
  (``setFunctionStatus|<id>|1.0`` would *stop* the function and ``GM_VALUE|80.5`` blacks the rig out).
  Every builder here accepts plain non-negative ``int`` only (``bool`` and ``float`` are rejected).
- **An allowlist of commands.** Only :data:`READ_COMMANDS` may be requested, plus
  ``setFunctionStatus`` and ``GM_VALUE`` through their own builders. ``QLC+SYS`` (reboot/halt),
  ``QLC+IO`` (I/O patching), ``QLC+CMD`` (Design/Operate toggle), ``loadProject``,
  ``getWidgetSubIdList`` (null-pointer crash on 4.14.4) and ``isProjectLoaded`` (destructive read on
  4.x) can never be built.
- **Names are never guessed.** QLC+ does not escape ``|`` inside names, so the list is checked three
  ways: an odd field count, an id field that is not a decimal integer, and (the case the first two
  miss, e.g. ``Front|7|Back``) an entry count that differs from ``getFunctionsNumber``. Any of them
  makes the whole list unreadable. Names match **exactly** (QLC+ names are case-sensitive); a near
  match (other case or surrounding spaces) is only offered as a hint in the error. Duplicate and
  missing names are reported, not resolved.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

__all__ = [
    "API_PREFIX",
    "FORBIDDEN",
    "READ_COMMANDS",
    "ApiReply",
    "FunctionPush",
    "GmPush",
    "QlcProtocolError",
    "Resolution",
    "api_request",
    "gm_command",
    "level_to_gm",
    "name_key",
    "parse_count",
    "parse_frame",
    "parse_function_list",
    "parse_function_status",
    "resolve_function",
    "set_function_status",
]

API_PREFIX: Final = "QLC+API"
READ_COMMANDS: Final = frozenset(
    {"getFunctionsNumber", "getFunctionsList", "getFunctionStatus", "getFunctionType"}
)
"""``QLC+API`` requests the driver may send; each gets exactly one reply under the same name."""
FORBIDDEN: Final = frozenset(
    {"QLC+SYS", "QLC+IO", "QLC+CMD", "QLC+AUTH", "loadProject", "getWidgetSubIdList", "isProjectLoaded"}
)
"""Never sent (architecture §5.1 "No dangerous commands"); listed for tests and reviewers."""

GM_MAX: Final = 255
_DIGITS = re.compile(r"^\d{1,9}$")
_FUNCTION_NAME = re.compile(r"^function:(?P<name>.+)$", re.DOTALL)
_FUNCTION_ID = re.compile(r"^function#(?P<id>\d{1,6})$")


class QlcProtocolError(ValueError):
    """A reply that cannot be parsed safely (for example a function name containing ``|``)."""


# --------------------------------------------------------------------------- building
def _plain_int(value: object) -> int:
    if type(value) is not int or value < 0:
        raise TypeError(f"QLC+ numbers must be plain non-negative ints (toInt() reads 1.0 as 0): {value!r}")
    return value


def api_request(command: str, *args: int) -> str:
    """``QLC+API|<command>|<args…>`` for a command in :data:`READ_COMMANDS`."""
    if command not in READ_COMMANDS:
        raise ValueError(f"QLC+ API command {command!r} is not allowed")
    return "|".join([API_PREFIX, command, *(str(_plain_int(a)) for a in args)])


def set_function_status(function_id: int, running: bool) -> str:
    """``QLC+API|setFunctionStatus|<id>|<0|1>``. QLC+ never replies to it."""
    if not isinstance(running, bool):
        raise TypeError("running must be a bool")
    return f"{API_PREFIX}|setFunctionStatus|{_plain_int(function_id)}|{int(running)}"


def gm_command(value: int) -> str:
    """``GM_VALUE|<0..255>``. QLC+ never replies; 4.x casts to ``uchar`` (256 wraps to 0), so clamp."""
    value = _plain_int(value)
    if value > GM_MAX:
        raise ValueError(f"Grand Master value {value} is above {GM_MAX}")
    return f"GM_VALUE|{value}"


def level_to_gm(level: float) -> int:
    """Normalized 0..1 level → Grand Master 0..255: ``round(level·255)``, clamped (QLC+ research §5.1).

    ``round`` and not ``int``: ``int(1.0 * 255)`` is fine but ``int(100 * 2.55)`` is 254."""
    if not math.isfinite(level):
        raise ValueError(f"level must be finite, got {level!r}")
    return max(0, min(GM_MAX, round(level * GM_MAX)))


# --------------------------------------------------------------------------- parsing
@dataclass(frozen=True, slots=True)
class ApiReply:
    command: str
    payload: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FunctionPush:
    function_id: int
    running: bool


@dataclass(frozen=True, slots=True)
class GmPush:
    value: int


Frame = ApiReply | FunctionPush | GmPush


def parse_frame(text: str) -> Frame | None:
    """Classify one text frame from QLC+. Returns ``None`` for anything not used (widget pushes,
    ``ALERT``, malformed frames); never raises."""
    parts = text.split("|")
    head = parts[0]
    if head == API_PREFIX and len(parts) >= 2:
        return ApiReply(parts[1], tuple(parts[2:]))
    if head == "FUNCTION" and len(parts) >= 3 and _DIGITS.match(parts[1]):
        if parts[2] in ("Running", "Stopped"):
            return FunctionPush(int(parts[1]), parts[2] == "Running")
        return None
    if head == "GM_VALUE" and len(parts) >= 2 and _DIGITS.match(parts[1]):
        value = int(parts[1])
        return GmPush(value) if value <= GM_MAX else None
    return None


def parse_count(payload: Sequence[str]) -> int:
    """The payload of ``getFunctionsNumber``."""
    if len(payload) < 1 or not _DIGITS.match(payload[0]):
        raise QlcProtocolError(f"unexpected getFunctionsNumber payload {list(payload)!r}")
    return int(payload[0])


def parse_function_status(payload: Sequence[str]) -> bool | None:
    """``Running`` → True, ``Stopped`` → False, ``Undefined`` (no such id) → None."""
    status = payload[0] if payload else ""
    if status == "Running":
        return True
    if status == "Stopped":
        return False
    if status == "Undefined":
        return None
    raise QlcProtocolError(f"unexpected getFunctionStatus payload {list(payload)!r}")


def parse_function_list(payload: Sequence[str], *, expected: int | None = None) -> dict[int, str]:
    """The flat ``id|name|id|name…`` payload of ``getFunctionsList`` → ``{id: name}``.

    An empty project yields no payload at all (QLC+ truncates the trailing ``|``). Raises
    :class:`QlcProtocolError` when the list is ambiguous: an odd field count, an id field that is not
    a decimal integer, or a repeated id all mean that some name contains ``|``. ``expected`` is the
    ``getFunctionsNumber`` count: every extra ``|`` adds a field, so a name such as ``Front|7|Back``
    (which keeps the count even and puts digits where an id belongs) always parses into *more*
    entries than QLC+ has functions, and a count mismatch is rejected too.
    """
    out = _parse_pairs(payload)
    if expected is not None and len(out) != expected:
        raise QlcProtocolError(
            f"a QLC+ function name contains '|' (the function list parses into {len(out)} entries, "
            f"but QLC+ reports {expected} functions)"
        )
    return out


def _parse_pairs(payload: Sequence[str]) -> dict[int, str]:
    if not payload or list(payload) == [""]:
        return {}
    if len(payload) % 2:
        raise QlcProtocolError("a QLC+ function name contains '|' (odd field count in the function list)")
    out: dict[int, str] = {}
    for i in range(0, len(payload), 2):
        raw_id, name = payload[i], payload[i + 1]
        if not _DIGITS.match(raw_id):
            raise QlcProtocolError("a QLC+ function name contains '|' (non-numeric id in the function list)")
        function_id = int(raw_id)
        if function_id in out:
            raise QlcProtocolError(f"QLC+ function id {function_id} appears twice in the function list")
        out[function_id] = name
    return out


# --------------------------------------------------------------------------- addresses
@dataclass(frozen=True, slots=True)
class Resolution:
    """The outcome of resolving a ``function:<name>`` / ``function#<id>`` address."""

    function_id: int | None
    error: str | None = None


MAX_HINTS: Final = 3


def name_key(name: str) -> str:
    """How *near* matches compare (for hints only): surrounding whitespace trimmed, case folded."""
    return name.strip().casefold()


def resolve_function(address: str, catalog: Mapping[int, str] | None) -> Resolution:
    """Resolve a function address against the current catalog (``None`` = the list is unreadable).

    Names match exactly, as QLC+ stores them (``Wash`` and ``WASH`` are two different functions).
    More than one exact match is an error, never a guess; when nothing matches exactly, functions
    whose names differ only in case or surrounding spaces are named in the error as a hint.
    ``function#<id>`` is explicit, so it resolves even while the list is unreadable, but an id that a
    readable list does not contain is an error.
    """
    if match := _FUNCTION_ID.match(address):
        function_id = int(match["id"])
        if catalog is not None and function_id not in catalog:
            return Resolution(None, f"QLC+ has no function with id {function_id}")
        return Resolution(function_id)
    match = _FUNCTION_NAME.match(address)
    if match is None:
        return Resolution(None, f"{address!r} is not a QLC+ function address")
    name = match["name"]
    if catalog is None:
        return Resolution(None, "the QLC+ function list is unreadable (a function name contains '|')")
    ids = sorted(fid for fid, candidate in catalog.items() if candidate == name)
    if len(ids) == 1:
        return Resolution(ids[0])
    if len(ids) > 1:
        listed = ", ".join(str(i) for i in ids)
        return Resolution(
            None, f"QLC+ has {len(ids)} functions named {name!r} (ids {listed}); make the name unique"
        )
    key = name_key(name)
    near = sorted({candidate for candidate in catalog.values() if name_key(candidate) == key})
    hint = f" (did you mean {' or '.join(repr(n) for n in near[:MAX_HINTS])}?)" if near else ""
    return Resolution(None, f"QLC+ has no function named {name!r}{hint}")
