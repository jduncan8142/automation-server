"""Brand pack: generated ``/brand/theme.css`` and ``/manifest.webmanifest`` (architecture §10.3).

``theme.css`` sets only the brand inputs that ``static/css/tokens.css`` derives everything else from:
``--brand-accent``, ``--brand-accent-dark``, their text-on-accent colours and ``--brand-font``, plus
``@font-face`` rules for self-hosted ``brand.font_files``.

Values come from validated :class:`~automation_server.settings.BrandSettings` and are validated
**again** here before they reach CSS (defence in depth: a settings object built with
``model_construct`` or a future loader must not be able to inject CSS):

- colours must match ``^#[0-9a-fA-F]{6}$``;
- the font family must match the settings' character allowlist (letters, digits, space, ``_``, ``-``);
- font files must be ``brand/...`` paths of ``.woff2``/``.woff`` files with safe characters only
  (the only font types ``/brand`` serves, ``settings.BRAND_ASSET_SUFFIXES``).

``GET /brand/theme.css`` never fails a page over a font: an invalid ``font_files`` entry (the
settings accept any ``brand/`` path, e.g. a ``.ttf`` that ``/brand`` would not serve) is skipped with
one logged warning, and the colour variables are still served. A value that fails the colour or
family checks (only possible for an object that skipped pydantic validation) serves an empty theme,
so tokens.css defaults apply.

**Font faces.** ``font_files`` may hold one variable font or a family of static weights. Files are
grouped into one ``@font-face`` per (weight, style); each group lists its formats woff2 first. The
part of the file name after the last ``-`` or ``_`` names the face: an optional weight word
(:data:`FONT_WEIGHTS`: ``Thin`` ... ``Regular`` ... ``Bold`` ... ``Black``) followed by an optional
``Italic``/``Oblique``, e.g. ``BrandSans-Bold.woff2``, ``BrandSans-SemiBoldItalic.woff2``,
``BrandSans-Italic.woff2`` (regular italic). Any other name (``Inter.woff2``,
``InterVariable-Italic.woff2``, ``BrandSans-VF.woff2``) is a variable font covering weights 100-900.

``--brand-accent-contrast`` (black or white text on accent fills) is chosen by WCAG contrast;
:func:`contrast_warnings` lists weak combinations for the admin Brand page, using the colours the
CSS actually renders (accent-coloured text is drawn with ``--accent-ink``, the accent mixed in OKLab
towards black in light mode and white in dark mode).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath
from typing import Final, NamedTuple

from starlette.requests import Request
from starlette.responses import Response

from automation_server.services import services
from automation_server.settings import ASSET_PATH_RE, FONT_NAME_RE, HEX_COLOR_RE, BrandSettings
from automation_server.web.components.assets import brand_url

__all__ = [
    "FONT_WEIGHTS",
    "MANIFEST_BACKGROUND",
    "MIN_CONTRAST",
    "MIN_UI_CONTRAST",
    "SYSTEM_FONT_STACK",
    "BrandValueError",
    "ContrastWarning",
    "FontFace",
    "accent_contrast",
    "accent_ink",
    "brand_css",
    "contrast_ratio",
    "contrast_warnings",
    "etag_for",
    "font_faces",
    "manifest",
    "manifest_data",
    "mix_oklab",
    "theme_css",
]

log = logging.getLogger(__name__)

SYSTEM_FONT_STACK: Final = (
    'ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", '
    '"Helvetica Neue", Arial, sans-serif'
)
MIN_CONTRAST: Final = 4.5
"""WCAG AA for text."""
MIN_UI_CONTRAST: Final = 3.0
"""WCAG 1.4.11 for graphics and UI components (accent fills, focus rings)."""
MANIFEST_BACKGROUND: Final = "#0b0d12"
LIGHT_BACKGROUND: Final = "#eceef2"
LIGHT_SURFACE: Final = "#ffffff"
DARK_BACKGROUND: Final = "#0b0d12"
FONT_FORMATS: Final[Mapping[str, str]] = {".woff2": "woff2", ".woff": "woff"}
"""The font types ``/brand`` serves; preference order inside an ``@font-face`` ``src`` list."""
FONT_WEIGHTS: Final[Mapping[str, int]] = {
    "thin": 100,
    "hairline": 100,
    "extralight": 200,
    "ultralight": 200,
    "light": 300,
    "regular": 400,
    "normal": 400,
    "book": 400,
    "roman": 400,
    "medium": 500,
    "semibold": 600,
    "demibold": 600,
    "bold": 700,
    "extrabold": 800,
    "ultrabold": 800,
    "black": 900,
    "heavy": 900,
}
"""Weight words recognised at the end of a font file name (case-insensitive)."""
VARIABLE_WEIGHTS: Final = "100 900"
_VARIABLE_RE: Final = re.compile(r"variable|(?:^|[-_])vf(?:$|[-_])")
# --accent-ink in tokens.css (Console values; the kiosk's 84% is darker, so 86% is the worst case):
# light-dark(color-mix(in oklab, accent 86%, #000), color-mix(in oklab, accent 60%, #fff))
INK_LIGHT_SHARE: Final = 0.86
INK_DARK_SHARE: Final = 0.60
ICON_TYPES: Final[Mapping[str, str]] = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


class BrandValueError(ValueError):
    """A brand value that must not reach generated CSS."""


class ContrastWarning(NamedTuple):
    """A colour pair below its ``minimum`` contrast (shown on the admin Brand page)."""

    what: str
    foreground: str
    background: str
    ratio: float
    minimum: float = MIN_CONTRAST


class FontFace(NamedTuple):
    """One generated ``@font-face``: ``weight`` (``"700"`` or ``"100 900"``), ``style``, sources."""

    weight: str
    style: str
    sources: tuple[tuple[str, str], ...]
    """``(url, format)`` pairs, woff2 first."""


# --------------------------------------------------------------------------- validation
def _hex(value: str, field: str) -> str:
    if not isinstance(value, str) or not HEX_COLOR_RE.fullmatch(value):
        raise BrandValueError(f"brand.{field} must be a #rrggbb colour")
    return value.lower()


def _font_name(value: str) -> str:
    if not isinstance(value, str) or not FONT_NAME_RE.fullmatch(value):
        raise BrandValueError("brand.font_family may contain only letters, digits, spaces, '_' and '-'")
    return value


def _font_file(value: str) -> tuple[str, str]:
    """``(url, format)`` for a font file under ``brand/``."""
    if not isinstance(value, str) or not ASSET_PATH_RE.fullmatch(value) or value.endswith("/"):
        raise BrandValueError(f"brand.font_files entry {value!r} must be a file under brand/")
    fmt = FONT_FORMATS.get(PurePosixPath(value).suffix.lower())
    if fmt is None:
        raise BrandValueError(f"brand.font_files entry {value!r} must be a .woff2 or .woff file")
    return f"/{value}", fmt


def _face_of(path: str) -> tuple[str, str]:
    """``(weight, style)`` from a font file name (see the module docstring)."""
    stem = PurePosixPath(path).stem.lower()
    cut = max(stem.rfind("-"), stem.rfind("_"))
    suffix = stem[cut + 1 :] if cut >= 0 else ""
    style = "normal"
    for word in ("italic", "oblique"):
        if suffix.endswith(word):
            suffix, style = suffix.removesuffix(word), "italic"
            break
    if cut >= 0 and not _VARIABLE_RE.search(stem):
        if suffix in FONT_WEIGHTS:
            return str(FONT_WEIGHTS[suffix]), style
        if suffix == "" and style == "italic":
            return "400", style
    return VARIABLE_WEIGHTS, style


def font_faces(
    brand: BrandSettings,
    *,
    asset_url: Callable[[str], str] | None = None,
    on_invalid: Callable[[str], None] | None = None,
) -> list[FontFace]:
    """The ``@font-face`` groups for ``brand.font_files`` (empty without a ``font_family``).

    Every entry is validated (even without a family): an invalid one raises
    :class:`BrandValueError`, or is skipped and reported to ``on_invalid`` when given.
    ``asset_url`` maps a ``brand/...`` path to its URL (default ``/<path>``).
    """
    order = list(FONT_FORMATS.values())
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for path in brand.font_files:
        try:
            url, fmt = _font_file(path)
        except BrandValueError as exc:
            if on_invalid is None:
                raise
            on_invalid(str(exc))
            continue
        if asset_url is not None:
            url = asset_url(path)
        groups.setdefault(_face_of(path), []).append((url, fmt))
    if not brand.font_family:
        return []
    return [
        FontFace(weight, style, tuple(sorted(sources, key=lambda s: order.index(s[1]))))
        for (weight, style), sources in groups.items()
    ]


# --------------------------------------------------------------------------- contrast
def _luminance(hex_color: str) -> float:
    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_ratio(a: str, b: str) -> float:
    """WCAG 2.x contrast ratio between two ``#rrggbb`` colours (1..21)."""
    la, lb = sorted((_luminance(_hex(a, "colour")), _luminance(_hex(b, "colour"))), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _to_srgb(c: float) -> float:
    c = min(1.0, max(0.0, c))
    return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def _oklab(hex_color: str) -> tuple[float, float, float]:
    r, g, b = (_to_linear(int(hex_color[i : i + 2], 16) / 255) for i in (1, 3, 5))
    l_ = math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m_ = math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s_ = math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    )


def _from_oklab(lab: tuple[float, float, float]) -> str:
    big_l, a, b = lab
    lms = (
        (big_l + 0.3963377774 * a + 0.2158037573 * b) ** 3,
        (big_l - 0.1055613458 * a - 0.0638541728 * b) ** 3,
        (big_l - 0.0894841775 * a - 1.2914855480 * b) ** 3,
    )
    l, m, s = lms  # noqa: E741 - the LMS cone names
    rgb = (
        4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
        -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
        -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s,
    )
    return "#" + "".join(f"{round(_to_srgb(c) * 255):02x}" for c in rgb)


def mix_oklab(a: str, b: str, share_a: float) -> str:
    """CSS ``color-mix(in oklab, a <share_a>, b)`` for opaque ``#rrggbb`` colours (clipped to sRGB)."""
    la, lb = _oklab(_hex(a, "colour")), _oklab(_hex(b, "colour"))
    return _from_oklab(tuple(x * share_a + y * (1 - share_a) for x, y in zip(la, lb, strict=True)))  # type: ignore[arg-type]


def accent_ink(accent: str, *, dark: bool) -> str:
    """``--accent-ink``: the colour accent-coloured text (links, readouts, pills) is drawn in."""
    return (
        mix_oklab(accent, "#ffffff", INK_DARK_SHARE)
        if dark
        else mix_oklab(accent, "#000000", INK_LIGHT_SHARE)
    )


def accent_contrast(accent: str) -> str:
    """Text colour for accent fills: ``#ffffff`` when white meets WCAG AA (4.5:1) on ``accent``,
    otherwise whichever of ``#000000``/``#ffffff`` has the higher contrast ratio.

    Preferring white while it passes keeps the familiar look on mid-tone accents (blue, red, green),
    where black and white score almost the same; pale accents (yellow, amber) still get black.
    """
    on_white = contrast_ratio(accent, "#ffffff")
    if on_white >= MIN_CONTRAST:
        return "#ffffff"
    return "#000000" if contrast_ratio(accent, "#000000") > on_white else "#ffffff"


def contrast_warnings(brand: BrandSettings) -> list[ContrastWarning]:
    """Weak brand colour pairs, checked with the colours the CSS renders.

    Text (4.5:1): text on accent fills; accent-coloured text (``--accent-ink``) on the light
    background, light cards and the dark background. Graphics (3:1, WCAG 1.4.11): accent fills
    (slider fill, switch, focus ring base) on the light and dark backgrounds.
    """
    accent = _hex(brand.accent, "accent")
    dark = _hex(brand.accent_dark or brand.accent, "accent_dark")
    ink_light, ink_dark = accent_ink(accent, dark=False), accent_ink(dark, dark=True)
    checks = [
        ("Text on accent (light theme)", accent_contrast(accent), accent, MIN_CONTRAST),
        ("Text on accent (dark theme)", accent_contrast(dark), dark, MIN_CONTRAST),
        ("Accent text on light background", ink_light, LIGHT_BACKGROUND, MIN_CONTRAST),
        ("Accent text on light cards", ink_light, LIGHT_SURFACE, MIN_CONTRAST),
        ("Accent text on dark background", ink_dark, DARK_BACKGROUND, MIN_CONTRAST),
        ("Accent fills on light background", accent, LIGHT_BACKGROUND, MIN_UI_CONTRAST),
        ("Accent fills on dark background", dark, DARK_BACKGROUND, MIN_UI_CONTRAST),
    ]
    warnings = []
    for what, fg, bg, minimum in checks:
        ratio = contrast_ratio(fg, bg)
        if ratio < minimum:
            warnings.append(ContrastWarning(what, fg, bg, round(ratio, 2), minimum))
    return warnings


# --------------------------------------------------------------------------- generated CSS
def theme_css(
    brand: BrandSettings,
    *,
    asset_url: Callable[[str], str] | None = None,
    on_invalid_font: Callable[[str], None] | None = None,
) -> str:
    """The generated brand stylesheet (custom properties consumed by ``tokens.css``).

    Raises :class:`BrandValueError` for any value that fails validation, except invalid
    ``font_files`` entries when ``on_invalid_font`` is given (they are reported and skipped).
    ``asset_url`` maps font paths to (content-hashed) URLs.
    """
    accent = _hex(brand.accent, "accent")
    dark = _hex(brand.accent_dark or brand.accent, "accent_dark")
    family = _font_name(brand.font_family) if brand.font_family else None
    lines = []
    for face in font_faces(brand, asset_url=asset_url, on_invalid=on_invalid_font):
        sources = ", ".join(f'url("{url}") format("{fmt}")' for url, fmt in face.sources)
        lines.append(
            f'@font-face{{font-family:"{family}";src:{sources};'
            f"font-weight:{face.weight};font-style:{face.style};font-display:swap;}}"
        )
    font = f'"{family}", {SYSTEM_FONT_STACK}' if family else SYSTEM_FONT_STACK
    lines.append(
        ":root{"
        f"--brand-accent:{accent};"
        f"--brand-accent-dark:{dark};"
        f"--brand-accent-contrast:{accent_contrast(accent)};"
        f"--brand-accent-dark-contrast:{accent_contrast(dark)};"
        f"--brand-font:{font};"
        "}"
    )
    return "\n".join(lines) + "\n"


def etag_for(body: str | bytes) -> str:
    """A strong ETag for a generated body."""
    data = body.encode("utf-8") if isinstance(body, str) else body
    return '"' + hashlib.sha256(data).hexdigest()[:16] + '"'


def _not_modified(request: Request, etag: str) -> bool:
    header = request.headers.get("if-none-match")
    if not header:
        return False
    tags = {tag.strip().removeprefix("W/") for tag in header.split(",")}
    return etag in tags or "*" in tags


def _cached(request: Request, body: str, media_type: str) -> Response:
    etag = etag_for(body)
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if _not_modified(request, etag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type=media_type, headers=headers)


_warned: set[str] = set()
FALLBACK_CSS: Final = "/* brand settings rejected (see the server log): default theme */\n"


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        log.warning("brand: %s", message)


async def brand_css(request: Request) -> Response:
    """``GET /brand/theme.css`` with an ETag and ``Cache-Control: no-cache``.

    Bad font entries are skipped (one warning each); a rejected colour/family serves
    :data:`FALLBACK_CSS`. Font URLs carry a content hash.
    """
    settings = services(request).settings
    try:
        body = theme_css(
            settings.brand,
            asset_url=lambda path: brand_url(path, root=settings.data_dir),
            on_invalid_font=lambda message: _warn_once(f"{message}; skipped"),
        )
    except BrandValueError as exc:
        _warn_once(str(exc))
        body = FALLBACK_CSS
    return _cached(request, body, "text/css")


# --------------------------------------------------------------------------- manifest
def manifest_data(
    brand: BrandSettings, *, asset_url: Callable[[str], str] | None = None
) -> dict[str, object]:
    """The web app manifest for this brand (``asset_url`` maps the favicon path to its URL)."""
    icons: list[dict[str, str]] = []
    if brand.favicon and ASSET_PATH_RE.fullmatch(brand.favicon):
        kind = ICON_TYPES.get(PurePosixPath(brand.favicon).suffix.lower())
        if kind:
            src = asset_url(brand.favicon) if asset_url else f"/{brand.favicon}"
            icons.append({"src": src, "sizes": "any", "type": kind})
    return {
        "id": "/",
        "name": brand.product_name,
        "short_name": brand.short_name,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": _hex(brand.accent, "accent"),
        "background_color": MANIFEST_BACKGROUND,
        "icons": icons,
    }


async def manifest(request: Request) -> Response:
    """``GET /manifest.webmanifest`` with an ETag and ``Cache-Control: no-cache``."""
    settings = services(request).settings
    data = manifest_data(settings.brand, asset_url=lambda path: brand_url(path, root=settings.data_dir))
    body = json.dumps(data, separators=(",", ":"))
    return _cached(request, body, "application/manifest+json")
