"""The shared slider component and its companions (readout, mute button).

:func:`Slider` renders the markup contract ``static/js/slider.js`` enhances (see that file for the
behaviour): a ``role="slider"`` element with ``data-slider`` and data attributes for value, display
law, cap, step and orientation, plus the track, fill, hatched lock zone above the cap, marks and
thumb. Everything per-element (positions) travels as ``data-*`` numbers that CSS reads through
``attr()`` where supported and slider.js copies into custom properties, never as ``style=``.

- **Vertical** (kiosk faders, ``size="touch"``): a 100 px capsule with a scale on the left
  (dB or percent ticks; the cap tick reads "0 dB" with a lock glyph).
- **Horizontal** (admin live controls, ``size="compact"``; ``size="touch"`` for portrait kiosks):
  a thin track with cap and unity marks and no scale labels.

Readouts (:func:`Readout`) use ``core.mapping.format_level``, the same law slider.js mirrors, shown
with a real minus sign (``core.mapping`` already formats ``−6.0 dB``; :func:`display_text` still upgrades
an ASCII ``-`` from any other source).
``data-value``, ``aria-valuenow`` and ``data-cap`` carry the exact level (shortest round-trip
decimal), so slider.js re-renders the same readout and reaches an on-grid cap exactly.
Caps follow "never raise above the cap" (implementation-plan R1): pass the *effective* cap for the
viewer (``min(placement.max_level, hard_max)`` for a panel, ``hard_max`` for an admin).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from fasthtml.common import Button, Div, Output, Span

from automation_server.core.mapping import (
    X32_FADER_STEPS,
    clamp01,
    format_level,
    x32_db_to_float,
    x32_float_to_db,
)
from automation_server.core.model import DisplayLaw
from automation_server.web.components.icons import Icon

__all__ = [
    "DEFAULT_DB_TICKS",
    "DEFAULT_PERCENT_TICKS",
    "UNITY_LEVEL",
    "Mark",
    "MuteButton",
    "Readout",
    "Slider",
    "display_level",
    "display_text",
    "slider_marks",
    "split_readout",
]

Orientation = Literal["vertical", "horizontal"]
SliderSize = Literal["touch", "compact"]

DEFAULT_DB_TICKS: Final[tuple[float, ...]] = (10.0, 0.0, -10.0, -20.0, -30.0, -60.0)
DEFAULT_PERCENT_TICKS: Final[tuple[float, ...]] = (100.0, 75.0, 50.0, 25.0, 0.0)
UNITY_LEVEL: Final = x32_db_to_float(0.0)
"""0 dB on the X32 fader grid (767/1023 ≈ 0.7498)."""
SAME_MARK: Final = 0.002
"""Marks closer than this (in 0..1) are drawn once (a 0 dB cap replaces the 0 dB tick)."""
MINUS: Final = "−"  # typographic minus for scale labels


@dataclass(frozen=True, slots=True)
class Mark:
    """A position on the slider: a scale tick (``label``) or a track line (``label is None``)."""

    at: float
    label: str | None = None
    kind: Literal["", "cap", "unity"] = ""


def _num(value: float) -> str:
    """Compact decimal for positions (marks): ``0.7498``, ``1``, ``0``."""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _exact(value: float) -> str:
    """The exact level for ``data-value``/``data-cap``/``aria-valuenow`` (``repr``: round-trips in JS)."""
    text = repr(float(value) + 0.0)  # + 0.0 turns -0.0 into 0.0
    return text.removesuffix(".0")


def _signed(value: float) -> str:
    rounded = round(value, 1)
    text = f"{abs(rounded):.1f}".removesuffix(".0")
    if rounded > 0:
        return f"+{text}"
    if rounded < 0:
        return f"{MINUS}{text}"
    return "0"


def _law(display: DisplayLaw | str) -> DisplayLaw:
    return DisplayLaw(display)


def _cap(cap: float | None) -> float | None:
    if cap is None or math.isnan(cap) or cap >= 1.0:
        return None
    return clamp01(cap)


GRID_TOLERANCE: Final = 0.06
"""Grid steps of slack when rounding a cap down to the fader grid (mirrors slider.js)."""


def _cap_level(cap: float, law: DisplayLaw) -> float:
    """The highest reachable level under ``cap``: on the X32 grid, rounded down to a step."""
    if law is not DisplayLaw.X32_DB:
        return cap
    grid = X32_FADER_STEPS - 1
    return clamp01(math.floor(cap * grid + GRID_TOLERANCE) / grid)


def cap_label(cap: float, display: DisplayLaw | str) -> str:
    """The cap as people read it: ``0 dB``, ``+5 dB``, ``75%``."""
    if _law(display) is DisplayLaw.X32_DB:
        db = x32_float_to_db(cap)
        return f"{MINUS}∞ dB" if db == -math.inf else f"{_signed(db)} dB"
    return f"{math.floor(clamp01(cap) * 100 + 0.5)}%"


def slider_marks(
    display: DisplayLaw | str, cap: float | None, ticks: Sequence[float] | None = None
) -> tuple[list[Mark], list[Mark]]:
    """``(scale ticks, track lines)`` for a slider.

    ``ticks`` are in display units (dB for ``x32_db``, percent for ``percent``); the default scale
    is +10, 0, −10, −20, −30, −60 dB or 100…0 %. The cap gets its own labelled tick and a line;
    0 dB is emphasised as unity unless the cap sits there.
    """
    law = _law(display)
    capped = _cap(cap)
    values = (
        tuple(ticks)
        if ticks is not None
        else (DEFAULT_DB_TICKS if law is DisplayLaw.X32_DB else DEFAULT_PERCENT_TICKS)
    )
    scale: list[Mark] = []
    for value in values:
        if law is DisplayLaw.X32_DB:
            at, label = x32_db_to_float(value), _signed(value)
            kind: Literal["", "unity"] = "unity" if value == 0 else ""
        else:
            at, label, kind = clamp01(value / 100.0), f"{_signed(value).lstrip('+')}%", ""
        if capped is not None and abs(at - capped) < SAME_MARK:
            continue  # the cap tick below replaces it
        scale.append(Mark(at, label, kind))
    lines: list[Mark] = []
    if capped is not None:
        scale.append(Mark(capped, cap_label(capped, law), "cap"))
        lines.append(Mark(capped, None, "cap"))
    if law is DisplayLaw.X32_DB and (capped is None or abs(capped - UNITY_LEVEL) >= SAME_MARK):
        lines.append(Mark(UNITY_LEVEL, None, "unity"))
    scale.sort(key=lambda m: m.at, reverse=True)
    return scale, lines


def display_text(text: str) -> str:
    """Typographic readout: a leading ASCII ``-`` becomes ``−`` (U+2212), as slider.js displayText()."""
    return f"{MINUS}{text[1:]}" if text.startswith("-") else text


def display_level(level: float, display: DisplayLaw | str) -> str:
    """``format_level`` as shown on screen and spoken (``−6.0 dB``, ``62%``)."""
    return display_text(format_level(level, _law(display)))


def split_readout(text: str) -> tuple[str, str]:
    """``"−6.0 dB"`` → ``("−6.0", "dB")``, ``"62%"`` → ``("62", "%")`` (mirrors slider.js)."""
    if text.endswith("%"):
        return text[:-1], "%"
    number, _, unit = text.rpartition(" ")
    return (number, unit) if number else (text, "")


def Readout(
    value: float | None,
    display: DisplayLaw | str = DisplayLaw.PERCENT,
    *,
    id: str | None = None,
    for_id: str | None = None,
    size: Literal["hero", "lg", "md", "sm"] = "md",
    muted: bool = False,
    decorative: bool = True,
    cls: str = "",
) -> Any:
    """A level readout (``−6.0 dB`` / ``62%``) that slider.js keeps in sync via ``data-readout``.

    ``decorative`` hides it from screen readers when a slider already announces the same value.
    """
    text = "—" if value is None else display_level(value, display)
    number, unit = split_readout(text)
    classes = " ".join(c for c in ("readout", f"readout-{size}", "is-muted" if muted else "", cls) if c)
    return Output(
        Span(number, cls="readout-value"),
        Span(unit, cls="readout-unit"),
        id=id,
        fr=for_id,
        cls=classes,
        aria_hidden="true" if decorative else None,
    )


def Slider(
    *,
    label: str,
    value: float | None,
    display: DisplayLaw | str = DisplayLaw.PERCENT,
    orientation: Orientation = "vertical",
    cap: float | None = None,
    step: float = 0.01,
    page_step: float | None = None,
    control: str | None = None,
    readout_id: str | None = None,
    ticks: Sequence[float] | None = None,
    show_scale: bool | None = None,
    size: SliderSize | None = None,
    muted: bool = False,
    disabled: bool = False,
    id: str | None = None,
    cls: str = "",
    **attrs: Any,
) -> Any:
    """A custom ``role="slider"`` element (see module docstring).

    ``value`` is 0..1 (``None`` = unknown yet: slider.js ignores pointer and key input until the
    first server value arrives, so nobody sends a blind level), ``cap`` the effective cap
    (``None``/``1`` = none),
    ``step`` the arrow-key step (``ControlParams.step``), ``readout_id`` the id of a
    :func:`Readout` to keep in sync, ``control`` the control id echoed in slider events.
    """
    law = _law(display)
    vertical = orientation == "vertical"
    shown_size: SliderSize = size or ("touch" if vertical else "compact")
    capped = _cap(cap)
    scale_marks, line_marks = slider_marks(law, capped, ticks)
    unknown = value is None
    level = 0.0 if value is None else clamp01(value)
    text = "No value yet" if unknown else display_level(level, law)

    children: list[Any] = []
    if vertical and (show_scale if show_scale is not None else True):
        children.append(
            Div(
                *(
                    Span(
                        m.label,
                        Icon("lock") if m.kind == "cap" else "",
                        cls=f"slider-tick is-{m.kind}" if m.kind else "slider-tick",
                        data_at=_num(m.at),
                    )
                    for m in scale_marks
                ),
                cls="slider-scale",
                aria_hidden="true",
            )
        )
    clip = Div(
        Div(Icon("lock"), cls="slider-lock", aria_hidden="true") if capped is not None else "",
        Div(cls="slider-fill"),
        cls="slider-clip",
    )
    lines = [Span(cls=f"slider-line is-{m.kind}", data_at=_num(m.at)) for m in line_marks]
    children.append(Div(clip, *lines, Div(cls="slider-thumb", aria_hidden="true"), cls="slider-track"))

    classes = " ".join(
        c
        for c in (
            "slider",
            "slider-v" if vertical else "slider-h",
            "slider-touch" if (not vertical and shown_size == "touch") else "",
            "is-muted" if muted else "",
            "is-unknown" if unknown else "",
            "is-above-cap" if capped is not None and level > _cap_level(capped, law) + 1e-9 else "",
            cls,
        )
        if c
    )
    return Div(
        *children,
        id=id,
        cls=classes,
        role="slider",
        tabindex="-1" if disabled else "0",
        aria_label=label,
        aria_orientation=orientation,
        aria_valuemin="0",
        aria_valuemax="1",
        aria_valuenow="0" if unknown else _exact(level),
        aria_valuetext=f"Muted, {text}" if muted else text,
        aria_disabled="true" if disabled else None,
        data_slider=True,
        data_value="" if unknown else _exact(level),
        data_display=law.value,
        data_orientation=orientation,
        data_step=_num(step),
        data_page_step=_num(page_step) if page_step else None,
        data_grid=str(X32_FADER_STEPS - 1) if law is DisplayLaw.X32_DB else None,
        data_cap=_exact(capped) if capped is not None else None,
        data_control=control,
        data_readout=readout_id,
        **attrs,
    )


def MuteButton(
    *,
    muted: bool,
    target: str | None = None,
    control: str | None = None,
    size: SliderSize = "touch",
    disabled: bool = False,
    **attrs: Any,
) -> Any:
    """The paired mute toggle: "Mute" / "MUTED" with a (crossed) speaker, ``aria-pressed`` state.

    Panels always send absolute values: the click handler (panel.js / admin.js) sends ``set`` with the
    opposite of ``aria-pressed``. ``target`` names what is muted for screen readers ("Volume"): it is
    appended as visually hidden text, so the accessible name always starts with the visible word
    ("MUTED Volume", WCAG 2.5.3 Label in Name). Scripts that flip the state update ``.mute-label``.
    """
    return Button(
        Icon("volume-x" if muted else "volume-2"),
        Span("MUTED" if muted else "Mute", cls="mute-label"),
        Span(f" {target}", cls="sr-only") if target else "",
        type="button",
        cls=" ".join(
            c
            for c in ("mute-btn", "mute-btn-sm" if size == "compact" else "", "is-muted" if muted else "")
            if c
        ),
        aria_pressed="true" if muted else "false",
        data_mute=True,
        data_control=control,
        disabled=disabled,
        **attrs,
    )
