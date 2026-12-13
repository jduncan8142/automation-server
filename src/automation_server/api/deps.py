"""FastAPI dependencies for ``/api`` routes (architecture §4.4, §9.4).

- :func:`require_permission` — the per-route permission gate. It delegates to
  ``auth.guards.require_api_user``, so every surface answers alike: ``401`` without a live session,
  ``403`` without the permission, both JSON with ``Cache-Control: no-store``.
- :func:`require_json` — mutations must send ``Content-Type: application/json`` (a non-safelisted
  type, so a cross-site form or ``fetch`` without a CORS preflight cannot reach them; there is no CORS).
  Anything else is ``415``.
- :func:`json_model` — strict JSON request bodies: ``NaN``/``Infinity`` are refused at parse time and
  validation errors never echo the input back (FastAPI's default 422 would try to serialize a ``NaN``
  input and fail with a 500).
- Sync on purpose: FastAPI runs sync dependencies in its threadpool, so the session lookup (DB) never
  blocks the event loop.
"""

from __future__ import annotations

import email.message
import json
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, NoReturn

from fastapi import Depends, HTTPException, Request, status
from pydantic import BaseModel, ValidationError

from automation_server.auth import guards
from automation_server.auth.permissions import Permission
from automation_server.auth.sessions import UserSession
from automation_server.services import Services, services

__all__ = [
    "JsonBody",
    "ServicesDep",
    "current_user",
    "get_services",
    "is_json_content_type",
    "json_model",
    "require_admin",
    "require_json",
    "require_permission",
]


def get_services(request: Request) -> Services:
    return services(request)


ServicesDep = Annotated[Services, Depends(get_services)]


def current_user(request: Request) -> UserSession | None:
    """The logged-in user of this request, or None (``auth.guards.current_user``)."""
    return guards.current_user(request)


def require_permission(permission: Permission) -> Callable[..., UserSession]:
    """Dependency factory: the user when they hold ``permission`` (else 401 / 403, ``no-store``)."""

    def dependency(request: Request) -> UserSession:
        return guards.require_api_user(request, permission)

    dependency.__name__ = f"require_{permission.value.replace('.', '_')}"
    return dependency


require_admin = require_permission(Permission.CONFIG_EDIT)
"""Admin gate (``GET /api/openapi.json``)."""


def is_json_content_type(value: str | None) -> bool:
    """True for ``application/json`` and ``application/*+json`` (parameters such as charset allowed)."""
    if not value:
        return False
    message = email.message.Message()
    message["content-type"] = value
    if message.get_content_maintype() != "application":
        return False
    subtype = message.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


def require_json(request: Request) -> None:
    """415 unless the request declares a JSON body (architecture §4.4: mutations need it)."""
    if not is_json_content_type(request.headers.get("content-type")):
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "Content-Type must be application/json",
            headers=dict(guards.NO_STORE),
        )


JsonBody = Depends(require_json)
"""``dependencies=[JsonBody]`` on every mutating route."""


def _no_constants(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


def _unprocessable(errors: list[dict[str, Any]]) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, errors, headers=dict(guards.NO_STORE))


def json_model[M: BaseModel](model: type[M]) -> Callable[[Request], Awaitable[M]]:
    """Dependency factory: the request body parsed as strict JSON and validated as ``model``."""

    async def dependency(request: Request) -> M:
        raw = await request.body()
        try:
            data = json.loads(raw or b"null", parse_constant=_no_constants)
        except (ValueError, RecursionError):
            raise _unprocessable([{"loc": ["body"], "msg": "Invalid JSON", "type": "json_invalid"}]) from None
        try:
            return model.model_validate(data)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_input=False, include_context=False)
            raise _unprocessable(
                [{"loc": ["body", *e["loc"]], "msg": e["msg"], "type": e["type"]} for e in errors]
            ) from None

    dependency.__name__ = f"json_{model.__name__}"
    return dependency
