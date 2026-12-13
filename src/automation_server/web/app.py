"""``create_web(settings)``: the FastHTML app mounted at ``/`` (architecture §4.1-4.2).

- ``FastHTML(sess_cls=None, default_hdrs=False, canonical=False, secret_key=...)``: the outer FastAPI app
  owns the single ``SessionMiddleware``; no CDN headers; no ``https://`` canonical link on a LAN; an
  explicit key so FastHTML never writes ``./.sesskey``. Never ``fast_app()`` (its static route allows
  path traversal).
- Every page module exposes ``router`` (``fasthtml.core.APIRouter``) with explicit paths and ``name=``;
  :data:`PAGE_MODULES` lists the public pages and ``web.pages.admin.ROUTERS`` (owned by F2) the admin
  pages; :func:`create_web` registers both (:func:`all_routers`).
- The mounted app's own lifespan never runs; services come from ``conn.state.services``.
- ``BrandRootMiddleware`` gives every request this instance's data directory for content-hashed
  brand asset URLs (``components.assets.brand_url``); it is per request, not process-wide.
"""

from __future__ import annotations

import logging
from types import ModuleType
from typing import Any, Final

from fasthtml.common import H1, Main, P
from fasthtml.core import APIRouter as UIRouter
from fasthtml.core import FastHTML
from starlette.middleware import Middleware
from starlette.requests import Request

from automation_server.auth.secrets import SecretStore
from automation_server.services import services
from automation_server.settings import Settings
from automation_server.web.beforeware import build_beforeware, resolved_theme, theme_before
from automation_server.web.components.assets import BrandRootMiddleware
from automation_server.web.components.layout import base_headers, error_page, head_start
from automation_server.web.pages import admin, advanced, home, kiosk, login, pair, panel, setup, styleguide

__all__ = ["PAGE_MODULES", "all_routers", "create_web"]

log = logging.getLogger(__name__)

PAGE_MODULES: Final[tuple[ModuleType, ...]] = (home, login, setup, kiosk, pair, panel, advanced, styleguide)
"""Public (non-admin) page modules. Admin pages are listed in ``web.pages.admin.ROUTERS``."""


def all_routers() -> tuple[UIRouter, ...]:
    return tuple(m.router for m in PAGE_MODULES) + admin.ROUTERS


def _not_found(req: Request, exc: Exception) -> Any:
    """Every unknown address: the app shell in the visitor's chosen theme with a way back.

    FastHTML exception handlers skip the beforeware, so the theme is applied here (``_wrap_ex`` gives
    the request its own copies of ``htmlkw`` and ``hdrs``)."""
    try:
        theme_before(req, req.htmlkw, req.hdrs)  # type: ignore[attr-defined]
        brand = services(req).settings.brand
    except Exception:  # never let a 404 become a 500 (e.g. before the lifespan ran)
        log.debug("404 page without the app shell", exc_info=True)
        return *head_start("Not found"), Main(H1("Not found"), P("There is nothing at this address."))
    return error_page(
        "Page not found",
        "There is nothing at this address. It may have moved, or the link may be out of date.",
        brand=brand,
        theme=resolved_theme(req),
    )


def create_web(settings: Settings, *, secret_key: str | None = None) -> FastHTML:
    """Build the FastHTML app and register the router of every page module."""
    key = secret_key or SecretStore(settings.secrets_dir).session_key
    web = FastHTML(
        title=settings.brand.product_name,
        middleware=[Middleware(BrandRootMiddleware, data_dir=settings.data_dir)],
        hdrs=base_headers(),
        before=build_beforeware(settings),
        sess_cls=None,
        default_hdrs=False,
        canonical=False,
        secret_key=key,
        htmlkw={"lang": "en"},
        exception_handlers={404: _not_found},
    )
    for router in all_routers():
        router.to_app(web)
    return web
