"""``/admin/brand``: read-only preview of the brand pack (permission ``config.edit``; architecture §10.3).

Branding lives in ``config.toml`` (``[brand]``) and ``<data_dir>/brand/`` only (implementation plan:
OD 10), so this page shows and checks it, and says how to change it:

- names, support text and font; light and dark logos and the favicon (a configured file that is
  missing is flagged);
- the accent colours, the derived accent text colours, and every weak colour pair from
  ``web.brand.contrast_warnings`` (WCAG 4.5:1 for text, 3:1 for graphics) with a sample of each;
- the generated ``/brand/theme.css`` tokens;
- a sample kiosk tile, buttons, slider and mute button in light **and** dark (``.scheme-light`` /
  ``.scheme-dark`` force each side; the page itself is already styled by the brand's ``theme.css``);
- how to edit ``config.toml`` and ``brand/`` and restart.

Swatches of arbitrary colours (the contrast pairs) carry ``data-fg`` / ``data-bg`` hex values that
CSS ``attr()`` or ``admin-system.js`` applies; nothing renders a ``style=`` attribute.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

import tomli_w
from fasthtml.common import Code, Div, Img, Li, Ol, P, Pre, Span, Strong
from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request

from automation_server.auth.permissions import Permission
from automation_server.auth.sessions import UserSession
from automation_server.core.model import DisplayLaw
from automation_server.services import services
from automation_server.settings import BrandSettings
from automation_server.web.brand import (
    MIN_CONTRAST,
    MIN_UI_CONTRAST,
    BrandValueError,
    ContrastWarning,
    accent_contrast,
    accent_ink,
    contrast_ratio,
    contrast_warnings,
    theme_css,
)
from automation_server.web.components.assets import brand_url
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card, StatusPill
from automation_server.web.components.slider import MuteButton, Readout, Slider
from automation_server.web.pages.admin._system.common import guard, shell
from automation_server.web.pages.admin._system.ui import Callout, KeyValues

__all__ = ["router"]

router = UIRouter()

PAGE: Final = "/admin/brand"
_GENERIC_MARK: Final = "sliders-vertical"


def _missing(data_dir: Path, path: str | None) -> bool:
    return bool(path) and not (data_dir / str(path)).is_file()


def _key(name: str) -> Any:
    return Code(f"brand.{name}", cls="sys-key")


def _label(text: str, name: str) -> Any:
    return Div(Span(text), _key(name), cls="sys-kv-label")


def pretty_css(css: str) -> str:
    """The generated (minified) theme CSS with one declaration per line, for reading."""
    out = []
    for line in css.strip().splitlines():
        head, brace, body = line.partition("{")
        if not brace:
            out.append(line)
            continue
        decls = [d.strip() for d in body.rstrip("}").split(";") if d.strip()]
        out.append(head.strip() + " {\n" + "".join(f"  {d};\n" for d in decls) + "}")
    return "\n".join(out)


def IdentityCard(brand: BrandSettings) -> Any:
    def value(text: str | None, empty: str = "Not set") -> Any:
        return Span(text) if text else Span(empty, cls="faint")

    fonts = ", ".join(brand.font_files) if brand.font_files else None
    return Card(
        KeyValues(
            (
                (_label("Product name", "product_name"), value(brand.product_name)),
                (_label("Short name", "short_name"), value(brand.short_name)),
                (_label("Organisation", "org_name"), value(brand.org_name)),
                (_label("Support text", "support_text"), value(brand.support_text)),
                (_label("Font", "font_family"), value(brand.font_family, "System font stack")),
                (_label("Font files", "font_files"), value(fonts, "None")),
            ),
            cls="sys-kv-wide",
        ),
        title="Identity",
        sub="Names shown in titles, headers and the kiosk footer",
        cls="sys-card",
    )


def _logo_tile(
    label: str,
    scheme: str,
    path: str | None,
    *,
    fallback_note: str | None,
    missing: bool,
    header: bool = True,
) -> Any:
    image: Any
    if missing:  # never a broken-image glyph: the file the setting names is not there
        image = Span(Icon("circle-dashed"), Span("Missing"), cls="sys-mark-missing")
    elif path and header:  # in the kiosk header's own logo box: the size and shape kiosks show
        image = Span(Img(src=brand_url(path), alt=f"{label} logo"), cls="kiosk-logo")
    elif path:
        image = Img(src=brand_url(path), alt=f"{label} logo")
    else:
        image = Span(Icon(_GENERIC_MARK), cls="sys-mark")
    note: Any
    if missing:
        note = Span(Icon("alert-triangle"), "File not found", cls="sys-tile-note is-warn")
    elif fallback_note:
        note = Span(fallback_note, cls="sys-tile-note")
    elif not path:
        note = Span("Generic mark", cls="sys-tile-note")
    else:
        note = Span(Code(path), cls="sys-tile-note")
    return Div(
        Div(image, cls=f"sys-logo-stage {scheme}"),
        Div(Strong(label), note, cls="sys-logo-meta"),
        cls="sys-logo",
    )


def LogosCard(brand: BrandSettings, data_dir: Path) -> Any:
    light = brand.logo or brand.logo_dark
    dark = brand.logo_dark or brand.logo
    return Card(
        Div(
            _logo_tile(
                "Light theme",
                "scheme-light",
                light,
                fallback_note="Uses the dark logo" if light and not brand.logo else None,
                missing=_missing(data_dir, light),
            ),
            _logo_tile(
                "Dark theme",
                "scheme-dark",
                dark,
                fallback_note="Uses the light logo" if dark and not brand.logo_dark else None,
                missing=_missing(data_dir, dark),
            ),
            _logo_tile(
                "Favicon",
                "scheme-system",
                brand.favicon,
                fallback_note=None,
                missing=_missing(data_dir, brand.favicon),
                header=False,
            ),
            cls="sys-logos",
        ),
        P(
            "Header logos are sized by height: 32 px in the admin and sign-in headers, 44 px on kiosks "
            "(shown here at kiosk size). A square mark or a wordmark up to 4:1 fits; wider logos scale "
            "down. The product name always appears beside the logo.",
            cls="hint sys-logo-hint",
        ),
        title="Logos",
        sub="brand.logo, brand.logo_dark, brand.favicon",
        cls="sys-card",
    )


def _pair(fg: str, bg: str, text: str = "Aa") -> Any:
    return Span(text, cls="sys-pair", data_fg=fg, data_bg=bg, aria_hidden="true")


def _warning_row(w: ContrastWarning) -> Any:
    return Li(
        _pair(w.foreground, w.background),
        Div(
            Strong(w.what),
            Span(
                f"{w.ratio:.2f}:1, needs {w.minimum:g}:1 · {w.foreground} on {w.background}", cls="sys-meta"
            ),
        ),
        StatusPill("Low", tone="warn", icon="alert-triangle"),
    )


def _contrast_pill(warnings: list[ContrastWarning]) -> Any:
    if warnings:
        count = len(warnings)
        return StatusPill(
            f"{count} contrast warning{'s' if count != 1 else ''}", tone="warn", icon="alert-triangle"
        )
    return StatusPill("Contrast OK", tone="ok", icon="check-circle")


def AccentCard(brand: BrandSettings, warnings: list[ContrastWarning]) -> Any:
    accent = brand.accent
    dark = brand.accent_dark or brand.accent

    def swatch(label: str, hex_value: str, token: str, *, is_dark: bool) -> Any:
        on = accent_contrast(hex_value)
        ink = accent_ink(hex_value, dark=is_dark)
        return Div(
            Div(Span("Aa", cls="sys-swatch-text"), cls=f"sys-swatch {token}"),
            Div(
                Strong(label),
                Span(Code(hex_value), " · text ", Code(on), cls="sys-meta"),
                Span(
                    f"{contrast_ratio(on, hex_value):.1f}:1 text on accent · accent text ",
                    Code(ink),
                    cls="sys-meta",
                ),
            ),
            cls="sys-swatch-row",
        )

    checks = (
        Callout(
            f"Every brand colour pair meets WCAG contrast ({MIN_CONTRAST:g}:1 for text, "
            f"{MIN_UI_CONTRAST:g}:1 for fills and focus rings).",
            tone="ok",
            title="Contrast passes",
        )
        if not warnings
        else Div(
            Callout(
                f"{len(warnings)} colour pair{'s' if len(warnings) != 1 else ''} below the WCAG minimum. "
                "Pick a darker or lighter accent (or a separate accent_dark for the dark theme).",
                tone="warn",
                title="Contrast warnings",
            ),
            Ol(*(_warning_row(w) for w in warnings), cls="sys-warnings", role="list"),
        )
    )
    return Card(
        Div(
            swatch("Light theme accent", accent, "is-light", is_dark=False),
            swatch(
                "Dark theme accent" + ("" if brand.accent_dark else " (same as light)"),
                dark,
                "is-dark",
                is_dark=True,
            ),
            cls="sys-swatches",
        ),
        checks,
        title="Accent and contrast",
        sub="brand.accent, brand.accent_dark",
        actions=_contrast_pill(warnings),
        id="accent-card",
        cls="sys-card",
    )


def TokensCard(css: str, font_problems: list[str]) -> Any:
    return Card(
        P(
            "Served as ",
            Code("/brand/theme.css"),
            ". Every other colour (soft fills, focus rings, text on accent) is derived from these.",
            cls="sys-meta",
        ),
        Pre(Code(pretty_css(css)), cls="sys-code"),
        *(Callout(problem, tone="warn") for problem in font_problems),
        title="Generated tokens",
        sub="Validated, never copied raw into CSS",
        cls="sys-card",
    )


def _sample(scheme: str, label: str) -> Any:
    readout_id = f"brand-ro-{scheme}"
    tile = Div(
        Span(Icon("sun"), cls="sys-tile-bubble"),
        Span(Icon("check"), cls="sys-tile-badge"),
        Div(Span("Full", cls="sys-tile-label"), Span("Active", cls="sys-tile-state"), cls="sys-tile-text"),
        cls="sys-tile is-active",
    )
    idle = Div(
        Span(Icon("sun-dim"), cls="sys-tile-bubble"),
        Div(
            Span("Half room", cls="sys-tile-label"),
            Span("Tap to apply", cls="sys-tile-state"),
            cls="sys-tile-text",
        ),
        cls="sys-tile",
    )
    return Div(
        P(Icon("sun" if scheme == "light" else "moon"), Span(label), cls="sys-pane-label"),
        Div(tile, idle, cls="sys-tiles"),
        Div(
            Div(
                Span("Volume", cls="sys-vol-label"),
                Readout(0.62, DisplayLaw.PERCENT, id=readout_id, size="md"),
                cls="sys-vol-head",
            ),
            Slider(
                label=f"Sample level ({label})",
                value=0.62,
                display=DisplayLaw.PERCENT,
                orientation="horizontal",
                size="touch",
                cap=0.8,
                readout_id=readout_id,
                id=f"brand-slider-{scheme}",
            ),
            cls="sys-vol",
        ),
        Div(
            Btn("Primary", variant="primary", icon="check"),
            Btn("Secondary"),
            MuteButton(muted=False, target=f"sample ({label})"),
            cls="sys-sample-actions",
        ),
        cls=f"sys-brand-pane surface-kiosk kiosk-backdrop scheme-{scheme}",
    )


def SampleCard() -> Any:
    return Card(
        Div(_sample("light", "Light"), _sample("dark", "Dark"), cls="sys-brand-samples", inert=True),
        title="Kiosk sample",
        sub="A scene tile, buttons, the volume slider and mute, in both themes",
        cls="sys-card",
    )


def _toml_snippet(brand: BrandSettings) -> str:
    data = brand.model_dump(mode="json", exclude_none=True, exclude_defaults=False)
    data = {k: v for k, v in data.items() if v not in ("", [])}
    return tomli_w.dumps({"brand": data}).strip()


def HowToCard(brand: BrandSettings, config_path: Path, brand_dir: Path) -> Any:
    return Card(
        Ol(
            Li(
                Strong("Edit the brand"),
                P("Change ", Code("[brand]"), " in ", Code(str(config_path)), ". The current values:"),
                Pre(Code(_toml_snippet(brand)), cls="sys-code"),
            ),
            Li(
                Strong("Add logo and font files"),
                P(
                    "Copy them into ",
                    Code(str(brand_dir)),
                    " and refer to them as ",
                    Code("brand/<file>"),
                    ". Logos: SVG, PNG or WebP; fonts: WOFF2 or WOFF.",
                ),
            ),
            Li(
                Strong("Restart the service"),
                P(Code("sudo systemctl restart automation-server"), " — kiosks reconnect by themselves."),
            ),
            cls="sys-steps",
        ),
        title="How to change it",
        sub="Branding is part of the instance, not the database",
        cls="sys-card",
    )


@router(PAGE, methods=["get"], name="admin_brand")
def brand_page(req: Request) -> Any:
    user = guard(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    settings = svc.settings
    brand = settings.brand
    font_problems: list[str] = []
    try:
        warnings = contrast_warnings(brand)
        css = theme_css(
            brand,
            asset_url=lambda path: brand_url(path, root=settings.data_dir),
            on_invalid_font=lambda message: font_problems.append(f"{message}; it is skipped."),
        )
    except BrandValueError as exc:  # only for settings that skipped validation
        warnings, css = [], f"/* {exc} */"
    missing = [
        p
        for p in (brand.logo, brand.logo_dark, brand.favicon, *brand.font_files)
        if p and _missing(settings.data_dir, p)
    ]
    summary = f"{brand.product_name}" + (f" · {brand.org_name}" if brand.org_name else "")
    return shell(
        req,
        user,
        "Brand",
        Callout(
            f"{len(missing)} configured file{'s are' if len(missing) != 1 else ' is'} missing from the brand "
            f"directory: {', '.join(missing)}.",
            tone="warn",
            title="Missing files",
        )
        if missing
        else "",
        Div(IdentityCard(brand), LogosCard(brand, settings.data_dir), cls="sys-grid-2"),
        Div(AccentCard(brand, warnings), TokensCard(css, font_problems), cls="sys-grid-2"),
        SampleCard(),
        HowToCard(brand, settings.config_path, settings.brand_dir),
        active="brand",
        summary=f"{summary} — a read-only preview of the brand pack in config.toml",
    )
