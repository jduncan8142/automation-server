"""``create_app(settings)``: the outer FastAPI app (architecture §4.1-4.2). Also the uvicorn factory.

Wiring rules:

1. FastAPI owns the lifespan, the middleware, ``/api``, the JSON WebSockets and static files.
2. WebSocket routes and the ``/api`` 404 catch-all are registered **before** the FastHTML mount.
3. The FastHTML app is mounted at ``/`` **last**; anything registered after it is unreachable.
4. Built-in API docs are off: they load Swagger from a CDN and use inline scripts. The OpenAPI document
   is served admin-only at ``/api/openapi.json``.
5. Middleware: the last one added is the outermost.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from automation_server import __version__
from automation_server.api import API_404_METHODS, api_404, api_router, docs_router
from automation_server.auth import SESSION_COOKIE, cookie_name
from automation_server.auth.secrets import SecretStore
from automation_server.clock import Clock
from automation_server.db.engine import secure_directory
from automation_server.lifespan import make_lifespan
from automation_server.live import live_router
from automation_server.services import services
from automation_server.settings import BRAND_ASSET_SUFFIXES, Settings
from automation_server.web.app import create_web
from automation_server.web.beforeware import favicon_href
from automation_server.web.brand import brand_css, manifest
from automation_server.web.middleware import (
    AdminNetworkMiddleware,
    BodyLimitMiddleware,
    OriginCheckMiddleware,
    SecurityHeadersMiddleware,
)

__all__ = ["BrandFiles", "create_app", "healthz"]


class BrandFiles(StaticFiles):
    """``/brand`` static files restricted to image and font types (no READMEs, notes or stray files)."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        if Path(path).suffix.lower() not in BRAND_ASSET_SUFFIXES:
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


async def healthz(request: Request) -> dict[str, Any]:
    """Unauthenticated liveness probe (the kiosk launcher waits on it); answers GET and HEAD."""
    return {"ok": True, "build": services(request).build}


async def favicon_redirect(request: Request) -> Response:
    """``GET /favicon.ico`` (asked for by pages without ``<link rel="icon">``, such as error pages):
    a redirect to the brand favicon or the generic one."""
    return RedirectResponse(favicon_href(request)[0], status_code=302)


def create_app(settings: Settings | None = None, *, clock: Clock | None = None) -> FastAPI:
    """Build the app. ``clock`` (e.g. a ``FakeClock`` in tests) is used by every service."""
    settings = settings or Settings()
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    secure_directory(settings.data_dir)  # it holds the DB, backups and secrets
    secrets = SecretStore(settings.secrets_dir)
    secrets.ensure()  # sync: the session middleware needs the key now; refuses insecure secrets

    app = FastAPI(
        title=settings.brand.product_name,
        version=__version__,
        lifespan=make_lifespan(settings, secrets, clock=clock),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # --- JSON API, then the admin-gated OpenAPI document, then the JSON 404 catch-all
    app.include_router(api_router)
    app.include_router(docs_router)
    app.add_api_route(
        "/api/{rest:path}", api_404, methods=API_404_METHODS, include_in_schema=False, response_model=None
    )

    # --- WebSockets (must precede the mount)
    app.include_router(live_router)

    # --- small FastAPI endpoints and static assets
    app.add_api_route("/healthz", healthz, methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route("/brand/theme.css", brand_css, methods=["GET"], include_in_schema=False)
    app.add_api_route("/manifest.webmanifest", manifest, methods=["GET"], include_in_schema=False)
    app.add_api_route("/favicon.ico", favicon_redirect, methods=["GET", "HEAD"], include_in_schema=False)
    app.mount("/static", StaticFiles(packages=[("automation_server", "static")]), name="static")
    app.mount("/brand", BrandFiles(directory=settings.brand_dir, check_dir=False), name="brand")

    # --- middleware (last added = outermost)
    https = settings.server.https
    app.add_middleware(
        SessionMiddleware,
        secret_key=secrets.session_key,
        session_cookie=cookie_name(SESSION_COOKIE, https=https),
        max_age=settings.security.session_absolute_hours * 3600,
        same_site="lax",
        https_only=https,
    )
    app.add_middleware(OriginCheckMiddleware, trusted_origins=settings.server.trusted_origins)
    app.add_middleware(AdminNetworkMiddleware, admin_cidrs=settings.security.admin_cidrs)
    app.add_middleware(BodyLimitMiddleware)  # before anything (FastHTML included) buffers a body
    app.add_middleware(SecurityHeadersMiddleware, hsts=https)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.server.allowed_hosts)

    # --- the FastHTML UI: MUST be the last route
    app.mount("/", create_web(settings, secret_key=secrets.session_key), name="web")
    return app
