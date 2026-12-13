"""FastHTML Beforeware: per-request theme resolution and the page stylesheet (architecture §10.2).

- Kiosk paths (``/panel/{slug}`` and ``/panel/{slug}/advanced``) render the panel's stored theme and
  ignore the app cookie entirely. **Source of truth:** ``services.controls.site.panel(slug).theme`` —
  the in-memory site, which ``ControlService.set_panel_theme`` (the only writer, used by
  ``POST /panel/{slug}/theme`` and Admin → Panels) updates together with ``panels.theme`` in the DB.
  Unknown panels fall back to dark. The panel setting ``effects = "reduced"`` (slow single-board
  computers) also renders ``data-effects="reduced"``, which turns off translucency.
- Every other page uses the ``as_theme_app`` cookie (``light``/``dark``/``system``), default
  ``system``; any other value is ignored (never echoed into the page).
- Writes ``data-theme`` and ``data-theme-key`` (``panel``/``app``) onto ``<html>`` through the
  per-request ``htmlkw`` copy and inserts ``<meta name="color-scheme" content="dark|light|light dark">``
  first in ``hdrs`` — before every stylesheet — so no inline pre-paint script is needed (CSP stays
  ``script-src 'self'``). Kiosk pages also get ``translate="no"``.
- Appends the page stylesheet (``layout.page_stylesheets``, content-hashed) **after** the shared
  ones, so page CSS wins the cascade (handler-returned ``<link>`` tags would land before the shared
  CSS).
- Adds ``<link rel="icon">``: the brand favicon (``brand.favicon``) when one is configured, else the
  generic ``static/icons/favicon.svg`` (so browsers never fall back to a missing ``/favicon.ico``).
- Records the resolved theme on the request: handlers read it with :func:`resolved_theme` to render
  the theme toggle with the right button pressed.

Beforeware never runs on WebSocket routes; sync ``before`` functions run in a threadpool. Page
authorization is not done here: handlers call ``auth.guards`` first.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Final

from fasthtml.common import Beforeware, Link, Meta
from starlette.requests import HTTPConnection, Request

from automation_server.auth import THEME_APP_COOKIE
from automation_server.core.model import Panel, Theme
from automation_server.services import ServicesUnavailable, services
from automation_server.settings import Settings
from automation_server.web.brand import ICON_TYPES
from automation_server.web.components.assets import brand_url, static_url
from automation_server.web.components.layout import page_stylesheets

__all__ = [
    "EFFECTS_SETTING",
    "GENERIC_FAVICON",
    "KIOSK_PATH_RE",
    "THEME_SCOPE_KEY",
    "app_theme",
    "build_beforeware",
    "color_scheme_content",
    "favicon_href",
    "favicon_link",
    "kiosk_theme",
    "panel_effects",
    "resolved_theme",
    "theme_before",
]

KIOSK_PATH_RE: Final = re.compile(r"^/panel/(?P<slug>[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)(?:/advanced)?$")
SKIP: Final = [r"/static/.*", r"/brand/.*", r"/favicon\.ico"]
EFFECTS_SETTING: Final = "effects"
"""``Panel.settings`` key: ``"reduced"`` disables translucency on that panel; anything else = full."""
GENERIC_FAVICON: Final = "/static/icons/favicon.svg"
"""The favicon when the brand configures none (the generic mark)."""
THEME_SCOPE_KEY: Final = "automation_server.theme"
"""``request.scope`` key holding the resolved :class:`Theme` for this request."""


def color_scheme_content(mode: Theme) -> str:
    return {Theme.DARK: "dark", Theme.LIGHT: "light", Theme.SYSTEM: "light dark"}[mode]


def _panel(req: HTTPConnection, slug: str) -> Panel | None:
    try:
        return services(req).controls.site.panel(slug)
    except ServicesUnavailable:
        return None


def favicon_href(req: HTTPConnection) -> tuple[str, str]:
    """``(url, media type)`` of the brand favicon, or of the generic one."""
    try:
        settings = services(req).settings
        favicon, root = settings.brand.favicon, settings.data_dir
    except (ServicesUnavailable, AttributeError):  # no services yet (or a stand-in without settings)
        favicon, root = None, None
    kind = ICON_TYPES.get(PurePosixPath(favicon).suffix.lower()) if favicon else None
    if favicon and kind:
        return brand_url(favicon, root=root), kind
    return static_url(GENERIC_FAVICON), "image/svg+xml"


def favicon_link(req: HTTPConnection) -> Link:
    """``<link rel="icon">`` for :func:`favicon_href`."""
    href, kind = favicon_href(req)
    return Link(rel="icon", href=href, type=kind)


def kiosk_theme(req: HTTPConnection, slug: str) -> Theme:
    """The panel's stored theme from the in-memory site (dark when unknown)."""
    panel = _panel(req, slug)
    return panel.theme if panel is not None else Theme.DARK


def panel_effects(panel: Panel | None) -> str | None:
    """``"reduced"`` when the panel asks for reduced effects, else None."""
    if panel is None:
        return None
    return "reduced" if panel.settings.get(EFFECTS_SETTING) == "reduced" else None


def app_theme(req: HTTPConnection) -> Theme:
    """The ``as_theme_app`` cookie as a :class:`Theme`; missing or unknown values mean ``system``."""
    raw = req.cookies.get(THEME_APP_COOKIE)
    try:
        return Theme(raw) if raw is not None else Theme.SYSTEM
    except ValueError:
        return Theme.SYSTEM


def resolved_theme(req: HTTPConnection) -> Theme:
    """The theme this request renders with (set by :func:`theme_before`; recomputed if absent)."""
    mode = req.scope.get(THEME_SCOPE_KEY)
    if isinstance(mode, Theme):
        return mode
    match = KIOSK_PATH_RE.fullmatch(req.url.path)
    return kiosk_theme(req, match["slug"]) if match else app_theme(req)


def theme_before(req: Request, htmlkw, hdrs) -> None:
    """Set the page theme and page stylesheet for this request.

    ``htmlkw`` and ``hdrs`` must stay **unannotated**: FastHTML injects its special parameters by name
    only when they carry no annotation.
    """
    path = req.url.path
    match = KIOSK_PATH_RE.fullmatch(path)
    if match:
        panel = _panel(req, match["slug"])
        mode, key = (panel.theme if panel is not None else Theme.DARK), "panel"
        effects = panel_effects(panel)
        if effects:
            htmlkw["data-effects"] = effects
        htmlkw["translate"] = "no"
    else:
        mode, key = app_theme(req), "app"
    req.scope[THEME_SCOPE_KEY] = mode
    htmlkw["data-theme"] = mode.value
    htmlkw["data-theme-key"] = key
    hdrs.insert(0, Meta(name="color-scheme", content=color_scheme_content(mode)))
    hdrs.append(favicon_link(req))
    hdrs.extend(Link(rel="stylesheet", href=static_url(href)) for href in page_stylesheets(path))


def build_beforeware(settings: Settings) -> list[Beforeware]:
    """The Beforeware list for :func:`automation_server.web.app.create_web`.

    (Brand asset URLs get the data directory per request from ``assets.BrandRootMiddleware``.)
    """
    return [Beforeware(theme_before, skip=SKIP)]
