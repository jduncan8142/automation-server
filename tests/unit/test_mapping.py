"""Binding mapping, the X32 fader law and readout formatting, checked against shared vectors."""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path
from typing import Any

import pytest

from automation_server.core.mapping import (
    apply_cap,
    clamp01,
    float32,
    format_db,
    format_level,
    format_percent,
    from_device,
    to_device,
    x32_db_to_float,
    x32_float_to_db,
    x32_quantize,
    x32_same_step,
    x32_step,
)
from automation_server.core.model import DisplayLaw

VECTORS: dict[str, Any] = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "x32_db_vectors.json").read_text(encoding="utf-8")
)


def _db(value: float | None) -> float:
    return -math.inf if value is None else value


@pytest.mark.parametrize("case", VECTORS["fader_float_to_db"], ids=lambda c: f"step{c['step']}")
def test_fader_float_to_db(case: dict[str, Any]) -> None:
    db = x32_float_to_db(case["float"])
    if case["db"] is None:
        assert db == -math.inf
    else:
        assert db == pytest.approx(case["db"], abs=1e-6)
    assert format_db(db) == case["display"]
    assert struct.pack(">f", case["float"]).hex() == case["float32_hex"]
    assert x32_step(case["float"]) == case["step"]


@pytest.mark.parametrize("case", VECTORS["db_to_fader"], ids=lambda c: str(c["db"]))
def test_db_to_fader(case: dict[str, Any]) -> None:
    f = x32_db_to_float(_db(case["db"]))
    assert x32_step(f) == case["step"]
    assert f == pytest.approx(case["float"], abs=1e-12)


@pytest.mark.parametrize("case", VECTORS["db_to_send"], ids=lambda c: str(c["db"]))
def test_db_to_send_level(case: dict[str, Any]) -> None:
    f = x32_db_to_float(_db(case["db"]), steps=161)
    assert x32_step(f, steps=161) == case["step"]


@pytest.mark.parametrize("case", VECTORS["display_db"], ids=lambda c: str(c["db"]))
def test_display_db(case: dict[str, Any]) -> None:
    assert format_db(_db(case["db"])) == case["text"]


@pytest.mark.parametrize("case", VECTORS["display_percent"], ids=lambda c: str(c["level"]))
def test_display_percent(case: dict[str, Any]) -> None:
    assert format_percent(case["level"]) == case["text"]


@pytest.mark.parametrize("case", VECTORS["float32_same_step"], ids=lambda c: f"step{c['step']}")
def test_float32_values_compare_by_step(case: dict[str, Any]) -> None:
    assert case["double"] != case["float32"]  # the trap: raw floats differ
    assert x32_same_step(case["double"], case["float32"])
    assert x32_step(case["float32"]) == case["step"]


def test_pgm_reference_points() -> None:
    refs = {r["note"].split(":")[0]: r for r in VECTORS["pgm_reference"]}
    assert format_db(x32_float_to_db(1 / 1023)) == "−89.5 dB"
    plus3 = x32_db_to_float(3.0)
    assert x32_step(plus3) == 844
    assert float32(plus3) == float32(844 / 1023)
    assert struct.pack(">f", plus3).hex() == "3f5334cd"
    assert format_db(x32_float_to_db(x32_db_to_float(-85.4))) == "−85.3 dB"
    assert x32_step(0.75) == 767 and format_db(x32_float_to_db(x32_quantize(0.75))) == "0.0 dB"
    assert x32_step(0.875) == 895 and format_db(x32_float_to_db(x32_quantize(0.875))) == "+5.0 dB"
    assert refs  # fixture is shaped as expected


def test_every_fader_step_round_trips() -> None:
    for k in range(1, 1024):
        f = k / 1023
        assert x32_step(x32_db_to_float(x32_float_to_db(f))) == k


def test_quantize_round_to_nearest_and_clamp() -> None:
    assert x32_quantize(0.5) == 512 / 1023  # 511.5 -> 512 (round half up), not the PDF's truncation
    assert x32_quantize(-1.0) == 0.0
    assert x32_quantize(2.0) == 1.0
    assert x32_db_to_float(99.0) == 1.0
    assert x32_db_to_float(-math.inf) == 0.0


def test_db_nan_is_rejected() -> None:
    with pytest.raises(ValueError):
        x32_db_to_float(math.nan)
    with pytest.raises(ValueError):
        format_db(math.nan)


def test_same_step_handles_none() -> None:
    assert x32_same_step(None, None)
    assert not x32_same_step(None, 0.5)


def test_binding_mapping_both_ways() -> None:
    assert to_device(0.5, 0.2, 0.6) == pytest.approx(0.4)
    assert from_device(0.4, 0.2, 0.6) == pytest.approx(0.5)
    assert to_device(1.5) == 1.0  # level clamped first
    assert from_device(0.9, 0.2, 0.6) == 1.0  # out-of-range feedback clamps
    assert to_device(0.25, 1.0, 0.0) == pytest.approx(0.75)  # inverted binding
    assert from_device(0.75, 1.0, 0.0) == pytest.approx(0.25)
    with pytest.raises(ValueError):
        from_device(0.5, 0.3, 0.3)


def test_clamp01() -> None:
    assert clamp01(math.nan) == 0.0
    assert clamp01(-0.1) == 0.0
    assert clamp01(1.1) == 1.0


def test_apply_cap_never_raises_above_cap() -> None:
    assert apply_cap(0.9, 0.75, current=0.5) == 0.75  # clamped to the cap
    assert apply_cap(0.9, 0.75, current=None) == 0.75  # unknown current = cap
    assert apply_cap(0.6, 0.75, current=0.5) == 0.6  # below the cap: untouched
    assert apply_cap(0.85, 0.75, current=0.875) == 0.85  # may lower an engineer's +5 dB
    assert apply_cap(0.95, 0.75, current=0.875) == 0.875  # but never above max(cap, current)


def test_format_level_by_law() -> None:
    assert format_level(0.62, DisplayLaw.PERCENT) == "62%"
    assert format_level(0.0, "x32_db") == "−∞ dB"
    assert format_level(1.0, DisplayLaw.X32_DB) == "+10.0 dB"
