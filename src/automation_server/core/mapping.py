"""Value mapping and display laws (architecture §6.2-6.3, X32 research §6.3).

- **Binding mapping:** ``device = min + level · (max − min)`` and its inverse for feedback.
- **X32 fader law:** four linear segments with breakpoints at −10, −30 and −60 dB; 0.75 ≈ 0 dB and
  1.0 = +10 dB. Faders have 1024 steps (``k/1023``), sends and other "level" parameters 161.
  Quantization is round-to-nearest (``floor(f·n + 0.5)``), not the PDF's ``int(f·1023.5)``.
- **float32 awareness:** values coming back from the console are float32, while our quantized values
  are doubles. Compare *step indices* (:func:`x32_same_step`), never raw floats.
- **Display:** readouts use the same law on server and client (``tests/fixtures/x32_db_vectors.json``
  holds the shared vectors, ``static/js/slider.js`` mirrors the formatters) and the real minus sign
  U+2212 (``−6.0 dB``, ``−∞ dB``; docs/design/README.md "Shared tokens").
"""

from __future__ import annotations

import math
import struct

from automation_server.core.model import DisplayLaw

__all__ = [
    "MINUS",
    "MINUS_INFINITY_DISPLAY",
    "X32_FADER_STEPS",
    "apply_cap",
    "clamp01",
    "float32",
    "format_db",
    "format_level",
    "format_percent",
    "from_device",
    "to_device",
    "x32_db_to_float",
    "x32_float_to_db",
    "x32_quantize",
    "x32_same_step",
    "x32_step",
]

X32_FADER_STEPS = 1024  # /…/mix/fader, /dca/N/fader
X32_MIN_DB = -90.0
X32_MAX_DB = 10.0

MINUS = "\u2212"  # U+2212 MINUS SIGN: every readout uses it, never ASCII "-"
MINUS_INFINITY_DISPLAY = f"{MINUS}\u221e dB"  # "−∞ dB" (U+2212 MINUS SIGN, U+221E INFINITY)


def clamp01(value: float) -> float:
    """Clamp to 0..1; NaN becomes 0."""
    if math.isnan(value):
        return 0.0
    return min(1.0, max(0.0, value))


# --------------------------------------------------------------------------- binding mapping
def to_device(level: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """Normalized control level (0..1) → device value for a binding with ``min=lo``, ``max=hi``."""
    return lo + clamp01(level) * (hi - lo)


def from_device(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """Device value → normalized control level, clamped to 0..1 (inverse of :func:`to_device`)."""
    if hi == lo:
        raise ValueError("binding min and max must differ")
    return clamp01((value - lo) / (hi - lo))


def apply_cap(value: float, cap: float, current: float | None) -> float:
    """ "Never raise above the cap" (integrator resolution of critic R1).

    For a capped actor ``applied = min(value, max(cap, current))``, where ``current`` is the control's
    current known level (``None`` = unknown → treated as ``cap``). A capped touch can lower a level set
    above the cap by someone else, but can never raise it above ``max(cap, current)``.
    """
    ceiling = cap if current is None else max(cap, clamp01(current))
    return min(clamp01(value), ceiling)


# --------------------------------------------------------------------------- X32 law
def float32(value: float) -> float:
    """Round a double through IEEE-754 single precision, as the console stores it."""
    return struct.unpack(">f", struct.pack(">f", value))[0]


def x32_step(value: float, steps: int = X32_FADER_STEPS) -> int:
    """Step index ``k`` (0..steps-1) nearest to ``value`` (float32-tolerant)."""
    n = steps - 1
    return math.floor(clamp01(value) * n + 0.5)


def x32_quantize(value: float, steps: int = X32_FADER_STEPS) -> float:
    """Snap to the console's grid ``k/(steps-1)`` with round-to-nearest."""
    return x32_step(value, steps) / (steps - 1)


def x32_same_step(a: float | None, b: float | None, steps: int = X32_FADER_STEPS) -> bool:
    """True when two fader values land on the same step (safe for float32 vs double)."""
    if a is None or b is None:
        return a is b
    return x32_step(a, steps) == x32_step(b, steps)


def x32_float_to_db(value: float) -> float:
    """Fader float (0..1) → dB in [−inf, +10]. ``0.0`` is ``-inf``."""
    f = clamp01(value)
    if f <= 0.0:
        return -math.inf
    if f >= 0.5:
        return f * 40.0 - 30.0
    if f >= 0.25:
        return f * 80.0 - 50.0
    if f >= 0.0625:
        return f * 160.0 - 70.0
    return f * 480.0 - 90.0


def x32_db_to_float(db: float, steps: int = X32_FADER_STEPS) -> float:
    """dB → fader float, quantized to the console grid (round-to-nearest). ``-inf``/≤ −90 dB → 0.0."""
    if math.isnan(db):
        raise ValueError("dB value is NaN")
    if db <= X32_MIN_DB:
        return 0.0
    db = min(db, X32_MAX_DB)
    if db < -60.0:
        f = (db + 90.0) / 480.0
    elif db < -30.0:
        f = (db + 70.0) / 160.0
    elif db < -10.0:
        f = (db + 50.0) / 80.0
    else:
        f = (db + 30.0) / 40.0
    return x32_quantize(f, steps)


# --------------------------------------------------------------------------- display
def format_db(db: float) -> str:
    """``−6.0 dB``, ``0.0 dB``, ``+10.0 dB``; ``-inf`` → ``−∞ dB``. Never prints ``−0.0``.

    Positive values carry an explicit ``+``; negative values use the real minus sign U+2212
    (:data:`MINUS`), as every readout does.
    """
    if math.isnan(db):
        raise ValueError("dB value is NaN")
    if db == -math.inf:
        return MINUS_INFINITY_DISPLAY
    # Round half away from zero on |dB|·10 with plain double arithmetic, so the JS client can
    # reproduce it exactly: sign(d) * floor(|d|*10 + 0.5) / 10.
    tenths = math.floor(abs(db) * 10.0 + 0.5)
    if tenths == 0:
        return "0.0 dB"
    sign = MINUS if db < 0 else "+"
    return f"{sign}{tenths // 10}.{tenths % 10} dB"


def format_percent(level: float) -> str:
    """``0.62`` → ``62%`` (rounded half away from zero, clamped to 0..100)."""
    return f"{math.floor(clamp01(level) * 100 + 0.5)}%"


def format_level(level: float, law: DisplayLaw | str) -> str:
    """Readout for a normalized level under a control's display law."""
    law = DisplayLaw(law)
    if law is DisplayLaw.X32_DB:
        return format_db(x32_float_to_db(level))
    return format_percent(level)
