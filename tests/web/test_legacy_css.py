"""The generated ``light-dark()`` fallback blocks (issue #12, ``web/legacy_css.py``)."""

from __future__ import annotations

import re

import pytest

from automation_server.web import legacy_css
from automation_server.web.legacy_css import (
    BEGIN,
    CSS_DIR,
    END,
    STYLESHEETS,
    declarations,
    resolve,
    with_fallback,
)


def test_every_fallback_block_is_up_to_date() -> None:
    stale = legacy_css.regenerate()
    assert not stale, f"run: uv run python -m automation_server.web.legacy_css --write  (stale: {stale})"


def test_every_stylesheet_that_uses_light_dark_carries_a_block() -> None:
    for path in sorted(CSS_DIR.glob("*.css")):
        text = path.read_text(encoding="utf-8")
        source = text.split(BEGIN)[0]
        if "light-dark(" in re.sub(r"/\*.*?\*/", "", source, flags=re.S):
            assert path.name in STYLESHEETS, path.name
            assert BEGIN in text and text.rstrip().endswith(END), path.name


def test_block_has_no_light_dark_left() -> None:
    for name in STYLESHEETS:
        block = (CSS_DIR / name).read_text(encoding="utf-8").split(BEGIN)[1].split(END)[0]
        assert "light-dark(" not in block.split("{", 1)[1], name  # only the @supports test uses it


def test_resolve_picks_one_side_with_nested_functions() -> None:
    value = "inset 0 1px 3px light-dark(rgb(15 23 42 / .08), rgb(0 0 0 / .4)), 0 0 0 1px var(--border)"
    assert resolve(value, 0) == "inset 0 1px 3px rgb(15 23 42 / .08), 0 0 0 1px var(--border)"
    assert resolve(value, 1) == "inset 0 1px 3px rgb(0 0 0 / .4), 0 0 0 1px var(--border)"
    mixed = (
        "light-dark(color-mix(in oklab, var(--accent) 86%, #000), "
        "color-mix(in oklab, var(--accent) 60%, #fff))"
    )
    assert resolve(mixed, 1) == "color-mix(in oklab, var(--accent) 60%, #fff)"


def test_every_token_pair_matches_its_source() -> None:
    """Each fallback value is exactly one side of the source pair, for every theme context."""
    css = (CSS_DIR / "tokens.css").read_text(encoding="utf-8")
    found = {d.prop: d.value for d in declarations(css) if d.selectors == (":root",)}
    block = css.split(BEGIN)[1]
    light = re.search(r"\n  :root \{\n(.*?)\n  \}", block, re.S)
    dark = re.search(r'\n  :root\[data-theme="dark"\] \{\n(.*?)\n  \}', block, re.S)
    assert light and dark
    for chunk, side in ((light.group(1), 0), (dark.group(1), 1)):
        got = dict(line.strip().rstrip(";").split(": ", 1) for line in chunk.splitlines())
        assert got == {prop: resolve(value, side) for prop, value in found.items()}


def test_variants_keep_specificity_and_cover_every_context() -> None:
    out = with_fallback(".pill { color: light-dark(#111, #eee); }\n")
    assert ".pill {\n    color: #111;" in out
    assert ':where(:root[data-theme="dark"]) .pill {\n    color: #eee;' in out
    assert ':where(:root[data-theme="system"]) .pill, :where(:root:not([data-theme])) .pill' in out
    assert ":where(.scheme-dark) .pill, .pill:where(.scheme-dark) {\n    color: #eee;" in out
    assert out.index(".scheme-light") < out.index(".scheme-dark")  # forced dark wins last
    assert with_fallback(out) == out  # idempotent


def test_light_dark_inside_an_at_rule_is_refused() -> None:
    with pytest.raises(ValueError, match="at-rule"):
        with_fallback("@media (min-width: 1px) { .a { color: light-dark(#000, #fff); } }")
