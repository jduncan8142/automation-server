"""SVG sprite icons: ``<svg class="icon"><use href="/static/icons/sprite.svg?v=…#name"></svg>``.

The sprite (``static/icons/sprite.svg``, Lucide path data, ISC — see ``static/icons/LICENSE``) holds
one ``<symbol>`` per name in :data:`ICON_NAMES`. Symbols carry geometry only; stroke width, caps and
colour come from the ``.icon`` CSS class, so ``currentColor`` and size follow the surrounding text.

Names that are not in the sprite (e.g. an icon typed into the admin for a scene) render
:data:`FALLBACK_ICON` instead of an empty box.
"""

from __future__ import annotations

import re
from typing import Any, Final, Literal

from fasthtml.svg import Svg, Use

from automation_server.web.components.assets import STATIC_DIR, static_url

__all__ = ["FALLBACK_ICON", "ICON_NAMES", "SPRITE_URL", "Icon", "icon_href"]

SPRITE_URL: Final = "/static/icons/sprite.svg"
FALLBACK_ICON: Final = "circle-dashed"
_SYMBOL_RE: Final = re.compile(r'<symbol id="([a-z0-9][a-z0-9-]*)"')


def _load_names() -> frozenset[str]:
    try:
        text = (STATIC_DIR / "icons" / "sprite.svg").read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    return frozenset(_SYMBOL_RE.findall(text))


ICON_NAMES: Final[frozenset[str]] = _load_names()
"""Every symbol id in the sprite."""

IconSize = Literal["sm", "md", "lg", "xl"]


def icon_href(name: str) -> str:
    """The ``<use href>`` for a sprite symbol (unknown names map to :data:`FALLBACK_ICON`)."""
    symbol = name if name in ICON_NAMES else FALLBACK_ICON
    return f"{static_url(SPRITE_URL)}#{symbol}"


def Icon(name: str, *, label: str | None = None, cls: str = "icon", size: IconSize | None = None) -> Any:
    """An icon from the sprite; decorative (``aria-hidden``) unless ``label`` is given.

    ``cls`` replaces the default class list (keep ``icon`` in it); ``size`` adds ``icon-<size>``.
    """
    classes = f"{cls} icon-{size}" if size else cls
    a11y: dict[str, str] = {"role": "img", "aria_label": label} if label else {"aria_hidden": "true"}
    return Svg(Use(href=icon_href(name)), cls=classes, viewBox="0 0 24 24", focusable="false", **a11y)
