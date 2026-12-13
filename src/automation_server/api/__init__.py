"""The JSON API: ``api_router`` (prefix ``/api/v1``), the admin-gated OpenAPI document and a JSON 404.

Wiring order in ``create_app`` (architecture §4.1): ``api_router``, then ``docs_router``
(``GET /api/openapi.json``), then the ``/api/{rest:path}`` catch-all (:func:`api_404`) — all before
the FastHTML mount, which would otherwise answer unknown ``/api`` paths with a text 404.
There is no Swagger UI in production (FastAPI's built-in docs load assets from a CDN).
"""

from __future__ import annotations

from typing import Final, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse

from automation_server.api.deps import require_admin
from automation_server.api.routes import ROUTERS

__all__ = ["API_404_METHODS", "api_404", "api_router", "docs_router"]

API_404_METHODS: Final = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
"""Every method, so no ``/api/*`` request ever falls through to the HTML UI (a CORS preflight to the
API gets a JSON 404: there is no CORS)."""

api_router = APIRouter(prefix="/api/v1")
for _router in ROUTERS:
    api_router.include_router(_router)

docs_router = APIRouter()


@docs_router.get(
    "/api/openapi.json", name="api_openapi", include_in_schema=False, dependencies=[Depends(require_admin)]
)
def openapi_document(request: Request) -> JSONResponse:
    """The OpenAPI schema of the outer FastAPI app (admin session only)."""
    return JSONResponse(request.app.openapi())


def api_404(rest: str) -> NoReturn:
    """JSON 404 for unknown ``/api/...`` paths (registered as a catch-all route)."""
    raise HTTPException(status.HTTP_404_NOT_FOUND, f"No API route /api/{rest}")
