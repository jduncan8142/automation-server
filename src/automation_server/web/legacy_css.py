"""``light-dark()`` fallback for browsers without it (issue #12).

Every colour in the stylesheets is a ``light-dark(<light>, <dark>)`` pair resolved by
``color-scheme``. Safari only supports ``light-dark()`` from 17.5, so on iPadOS 16 every colour is
lost. Each stylesheet that uses it therefore ends with a generated block, guarded by
``@supports not (color: light-dark(#000, #fff))``, that repeats each such declaration with plain
values:

1. the light side, under the declaration's own selector;
2. the dark side for ``<html data-theme="dark">``;
3. the dark side for ``data-theme="system"`` (or none) under ``prefers-color-scheme: dark``;
4. the forced-scheme subtrees ``.scheme-light`` / ``.scheme-dark`` (the style guide), last so
   they win inside any page theme.

Context selectors are wrapped in ``:where()`` so a variant keeps its source rule's specificity,
and a ``.scheme-*`` variant also matches when the class is on the element itself (the style guide
puts ``.surface-kiosk`` and ``.scheme-dark`` on one element). Browsers that support ``light-dark()`` skip the
whole block.

The block sits between :data:`BEGIN` and :data:`END` at the end of each file. Regenerate with
``uv run python -m automation_server.web.legacy_css --write``; ``tests/web/test_legacy_css.py``
fails while a block is stale.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

__all__ = ["BEGIN", "END", "STYLESHEETS", "Declaration", "fallback_block", "regenerate", "with_fallback"]

CSS_DIR: Final = Path(__file__).resolve().parent.parent / "static" / "css"
STYLESHEETS: Final = ("tokens.css", "components.css", "panel.css", "admin.css")
"""Stylesheets that use ``light-dark()`` and so carry a fallback block."""
BEGIN: Final = "/* ---- BEGIN generated light-dark() fallback (web/legacy_css.py; do not edit) ---- */"
END: Final = "/* ---- END generated light-dark() fallback ---- */"
SUPPORTS: Final = "@supports not (color: light-dark(#000, #fff))"
DARK_THEME: Final = ':root[data-theme="dark"]'
SYSTEM_THEMES: Final = (':root[data-theme="system"]', ":root:not([data-theme])")
FUNCTION: Final = "light-dark("
_COMMENT: Final = re.compile(r"/\*.*?\*/", re.S)


@dataclass(frozen=True, slots=True)
class Declaration:
    """One declaration that uses ``light-dark()``, with the selector list of its rule."""

    selectors: tuple[str, ...]
    prop: str
    value: str


def _strip_block(css: str) -> str:
    start = css.find(BEGIN)
    return css if start < 0 else css[:start].rstrip() + "\n"


def _split_top(text: str, sep: str) -> list[str]:
    """Split on ``sep`` outside parentheses, brackets and quotes."""
    parts, depth, quote, buf = [], 0, "", []
    for ch in text:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def declarations(css: str) -> list[Declaration]:
    """Every ``light-dark()`` declaration in ``css`` (top-level rules only; at-rules are refused)."""
    text = _COMMENT.sub("", _strip_block(css))
    found: list[Declaration] = []
    depth, prelude, start = 0, "", 0
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                prelude = text[start:i].strip()
                start = i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                body = text[start:i]
                if FUNCTION in body:
                    if prelude.startswith("@") or "{" in body:
                        raise ValueError(f"light-dark() inside an at-rule is not supported: {prelude!r}")
                    selectors = tuple(" ".join(s.split()) for s in _split_top(prelude, ","))
                    for decl in _split_top(body, ";"):
                        prop, _, value = decl.partition(":")
                        if FUNCTION in value:
                            found.append(Declaration(selectors, prop.strip(), " ".join(value.split())))
                start = i + 1
    return found


def resolve(value: str, side: int) -> str:
    """``value`` with every ``light-dark(a, b)`` replaced by ``a`` (side 0) or ``b`` (side 1)."""
    out, i = [], 0
    while (j := value.find(FUNCTION, i)) >= 0:
        k, depth = j + len(FUNCTION), 1
        while depth:
            depth += {"(": 1, ")": -1}.get(value[k], 0)
            k += 1
        args = _split_top(value[j + len(FUNCTION) : k - 1], ",")
        if len(args) != 2:
            raise ValueError(f"light-dark() needs two arguments: {value!r}")
        out += [value[i:j], resolve(args[side].strip(), side)]
        i = k
    out.append(value[i:])
    return "".join(out)


def _in_context(selector: str, context: str) -> list[str]:
    """``selector`` inside ``context``; a class context may also sit on the element itself."""
    if selector == ":root" or selector.startswith((":root ", ":root:", ":root[")):
        return [context + selector[len(":root") :]]
    variants = [f":where({context}) {selector}"]
    if not context.startswith(":root") and "::" not in selector:
        variants.append(f"{selector}:where({context})")
    return variants


def _rule(selectors: Iterable[str], decls: Sequence[tuple[str, str]], indent: str) -> str:
    body = "".join(f"{indent}  {prop}: {value};\n" for prop, value in decls)
    return f"{indent}{', '.join(selectors)} {{\n{body}{indent}}}\n"


def _rules(found: Sequence[Declaration], side: int, contexts: Sequence[str], indent: str) -> str:
    grouped: dict[tuple[str, ...], list[tuple[str, str]]] = {}
    for decl in found:
        grouped.setdefault(decl.selectors, []).append((decl.prop, resolve(decl.value, side)))
    out = []
    for selectors, decls in grouped.items():
        targets = (
            list(selectors)
            if not contexts
            else [v for ctx in contexts for s in selectors for v in _in_context(s, ctx)]
        )
        out.append(_rule(targets, decls, indent))
    return "".join(out)


def fallback_block(css: str) -> str:
    """The generated block for ``css`` (empty when it has no ``light-dark()``)."""
    found = declarations(css)
    if not found:
        return ""
    parts = [
        _rules(found, 0, (), "  "),
        _rules(found, 1, (DARK_THEME,), "  "),
        "  @media (prefers-color-scheme: dark) {\n",
        _rules(found, 1, SYSTEM_THEMES, "    "),
        "  }\n",
        _rules(found, 0, (".scheme-light",), "  "),
        _rules(found, 1, (".scheme-dark",), "  "),
    ]
    return f"{BEGIN}\n{SUPPORTS} {{\n{''.join(parts)}}}\n{END}\n"


def with_fallback(css: str) -> str:
    """``css`` with its fallback block replaced by a freshly generated one."""
    source = _strip_block(css)
    block = fallback_block(source)
    return source if not block else f"{source}\n{block}"


def regenerate(css_dir: Path = CSS_DIR, *, write: bool = False) -> list[str]:
    """Names of the stylesheets whose block is stale; rewritten in place when ``write``."""
    stale = []
    for name in STYLESHEETS:
        path = css_dir / name
        current = path.read_text(encoding="utf-8")
        fresh = with_fallback(current)
        if fresh != current:
            stale.append(name)
            if write:
                path.write_text(fresh, encoding="utf-8", newline="\n")
    return stale


def main(argv: Sequence[str] | None = None) -> int:
    """``--write`` regenerates the blocks; without it, exits 1 if any is stale."""
    args = sys.argv[1:] if argv is None else list(argv)
    stale = regenerate(write="--write" in args)
    for name in stale:
        print(f"{'regenerated' if '--write' in args else 'stale'}: static/css/{name}")
    return 1 if stale and "--write" not in args else 0


if __name__ == "__main__":
    raise SystemExit(main())
