"""ASGI middleware for request hardening (architecture §4.1, §9.7).

Order in ``create_app`` (last added = outermost):
``SessionMiddleware`` → ``OriginCheckMiddleware`` → ``AdminNetworkMiddleware`` → ``BodyLimitMiddleware``
→ ``SecurityHeadersMiddleware`` → ``TrustedHostMiddleware``. So a request meets TrustedHost first (400
for a foreign ``Host``), an oversized body is refused before anything reads it, and every response —
refusals included — leaves through the security headers.

- :class:`BodyLimitMiddleware`: caps request bodies per path (:func:`body_limit_for`) **before** any
  route, beforeware or form parser reads them. FastHTML parses every request body up front
  (``fasthtml.core._wrap_req`` → ``parse_form``, GETs included), and neither uvicorn nor Starlette has a
  limit, so without this one unauthenticated request could fill the process's memory. A declared
  ``Content-Length`` over the limit answers ``413`` without calling the app; a ``GET``/``HEAD`` may not
  carry a body at all; a chunked body is counted as it streams and refused once it passes the limit.

- :class:`OriginCheckMiddleware`: CSRF for unsafe HTTP methods and CSWSH for WebSocket handshakes,
  using :func:`automation_server.auth.csrf.origin_allowed`. Refuses with 403 (HTTP) or rejects the
  handshake (WS: an HTTP 403 denial response where the server supports it, else a close before accept,
  which uvicorn turns into HTTP 403 — a socket is never accepted). It sits **outside**
  ``SessionMiddleware``, so ``scope["session"]`` does not exist yet: a cookie-authenticated mutation is
  detected from the raw ``Cookie`` header (``as_session``/``as_panel``/``as_elev`` and their
  ``__Host-`` forms). Such a mutation with no ``Origin`` must carry ``HX-Request`` or
  ``Content-Type: application/json`` (architecture §9.7). ``trusted_origins`` match case-insensitively
  (scheme and host lower-cased, default ports dropped), as browsers send them.
- :class:`AdminNetworkMiddleware`: when ``security.admin_cidrs`` is non-empty, ``/login``, ``/setup``,
  ``/admin/*``, ``/api/*`` and ``/ws/admin`` answer 403 to clients outside those networks (the peer
  address uvicorn reports; ``X-Forwarded-For`` only matters when uvicorn's proxy support is configured).
- :class:`SecurityHeadersMiddleware`: CSP (:data:`DEFAULT_CSP`), ``X-Content-Type-Options: nosniff``,
  ``Referrer-Policy:`` :data:`REFERRER_POLICY` on every HTTP response (a route may send its own CSP,
  e.g. the dev-only API docs); ``Cache-Control: no-store`` on authenticated HTML/JSON
  (:data:`NO_STORE_PREFIXES`); ``Strict-Transport-Security: max-age=31536000`` when ``hsts`` is True
  (``create_app`` passes ``server.https``).

**Why ``same-origin`` and not ``no-referrer``.** Under ``no-referrer`` the Fetch standard makes a
browser send ``Origin: null`` on every non-CORS POST — every native ``<form method=post>`` — and on a
plain-HTTP LAN host (the default deployment) browsers send no ``Sec-Fetch-Site`` either, so the origin
check could not tell the server's own login/setup/pair/logout forms from a cross-site one and refused
them with 403. ``same-origin`` keeps the real ``Origin`` on same-origin form posts and still sends no
``Referer`` to any other site. ``Origin: null`` itself is never accepted (sandboxed iframes and
``data:`` pages send it cross-site).

Path prefixes match whole segments (``/admin`` covers ``/admin`` and ``/admin/users``, not
``/administer``), case-insensitively. A path is restricted when its raw form, its form with ``//``
collapsed, **or** its form with ``.``/``..`` segments resolved matches: the router dispatches the raw
path (nothing strips dot segments), so ``/admin/..`` must count as below ``/admin`` while
``/panel/../admin`` must count as ``/admin``.
"""

from __future__ import annotations

import ipaddress
import logging
import posixpath
import re
from collections.abc import Callable, Iterable
from typing import Final

from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from automation_server.auth.csrf import normalize_origin, origin_allowed
from automation_server.auth.panels import ip_in_networks

__all__ = [
    "ADMIN_PATH_PREFIXES",
    "BODY_LIMIT_DEFAULT",
    "BODY_LIMIT_SEED",
    "BODY_LIMIT_SMALL",
    "DEFAULT_CSP",
    "HSTS_VALUE",
    "NO_STORE_PREFIXES",
    "REFERRER_POLICY",
    "AdminNetworkMiddleware",
    "BodyLimitMiddleware",
    "OriginCheckMiddleware",
    "SecurityHeadersMiddleware",
    "body_limit_for",
    "matches_prefix",
    "reject_websocket",
]

log = logging.getLogger(__name__)

HSTS_VALUE: Final = "max-age=31536000"

REFERRER_POLICY: Final = "same-origin"
"""Not ``no-referrer``: that turns ``Origin`` into ``null`` on same-origin form posts (module docstring)."""

DEFAULT_CSP: Final = (
    "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)

ADMIN_PATH_PREFIXES: Final = ("/login", "/setup", "/admin", "/api", "/ws/admin")
"""Paths restricted by ``security.admin_cidrs`` (prefix match on whole path segments)."""

NO_STORE_PREFIXES: Final = ("/admin", "/api", "/login", "/logout", "/setup")

BODY_LIMIT_SMALL: Final = 16 * 1024
"""Bytes a sign-in, setup, pairing or kiosk form may carry (a few short fields)."""
BODY_LIMIT_SEED: Final = 2 * 1024 * 1024 + 64 * 1024
"""The seed import form: a 1 MB file and/or the same TOML pasted (``MAX_SEED_BYTES`` each), multipart."""
BODY_LIMIT_DEFAULT: Final = 256 * 1024
"""Every other body (admin forms, the JSON API)."""
SMALL_BODY_PREFIXES: Final = ("/login", "/logout", "/setup", "/pair", "/panel", "/kiosk")
SEED_BODY_PREFIXES: Final = ("/admin/system/seed",)

_DENIAL_EXTENSION: Final = "websocket.http.response"
_SLASHES: Final = re.compile(r"/{2,}")


# --------------------------------------------------------------------------- helpers
def _path_forms(path: str) -> set[str]:
    """The raw path, ``//`` collapsed, and dot segments resolved — all lower-case."""
    raw = path.lower()
    collapsed = _SLASHES.sub("/", "/" + raw.lstrip("/"))
    return {raw, collapsed, posixpath.normpath(collapsed)}


def matches_prefix(path: str, prefixes: Iterable[str]) -> bool:
    """True when any form of ``path`` (module docstring) is one of ``prefixes`` or below one (whole
    segments, case-insensitive)."""
    forms = _path_forms(path)
    for prefix in prefixes:
        base = prefix.rstrip("/").lower() or "/"
        if any(form == base or form.startswith(base + "/") for form in forms):
            return True
    return False


def _headers(scope: Scope) -> dict[str, str]:
    """Lower-case header names → values; repeated headers are joined (``Cookie`` with ``; ``)."""
    out: dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers", ()):
        name = raw_name.decode("latin-1").lower()
        value = raw_value.decode("latin-1")
        if name in out:
            out[name] = f"{out[name]}{'; ' if name == 'cookie' else ', '}{value}"
        else:
            out[name] = value
    return out


async def reject_websocket(scope: Scope, receive: Receive, send: Send, *, reason: str) -> None:
    """Refuse a WebSocket handshake without ever accepting it.

    Uses the ASGI HTTP denial response (403) when the server supports it; otherwise closes before
    accept (uvicorn answers HTTP 403; Starlette's TestClient raises ``WebSocketDisconnect(1008)``)."""
    message = await receive()  # the handshake's websocket.connect
    if message.get("type") != "websocket.connect":
        return
    if _DENIAL_EXTENSION in (scope.get("extensions") or {}):
        body = reason.encode("utf-8")
        await send(
            {
                "type": "websocket.http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "websocket.http.response.body", "body": body, "more_body": False})
        return
    await send({"type": "websocket.close", "code": 1008, "reason": reason[:120]})


async def _forbidden(scope: Scope, receive: Receive, send: Send, reason: str) -> None:
    if scope["type"] == "websocket":
        await reject_websocket(scope, receive, send, reason=reason)
        return
    await PlainTextResponse(reason, status_code=403)(scope, receive, send)


# --------------------------------------------------------------------------- CSRF / CSWSH
class OriginCheckMiddleware:
    def __init__(self, app: ASGIApp, *, trusted_origins: Iterable[str] = ()) -> None:
        self.app = app
        self.trusted_origins = frozenset(normalize_origin(o) for o in trusted_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        websocket = kind == "websocket"
        method = "GET" if websocket else str(scope.get("method", "GET"))
        headers = _headers(scope)
        if not origin_allowed(method, headers, websocket=websocket, trusted_origins=self.trusted_origins):
            log.info(
                "refused cross-origin %s %s (origin=%r, sec-fetch-site=%r)",
                "websocket" if websocket else method,
                scope.get("path", ""),
                headers.get("origin"),
                headers.get("sec-fetch-site"),
            )
            await _forbidden(scope, receive, send, "Cross-origin request refused")
            return
        await self.app(scope, receive, send)


# --------------------------------------------------------------------------- admin networks
class AdminNetworkMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        admin_cidrs: Iterable[str] = (),
        path_prefixes: Iterable[str] = ADMIN_PATH_PREFIXES,
    ) -> None:
        self.app = app
        self.admin_cidrs = tuple(admin_cidrs)
        self.path_prefixes = tuple(path_prefixes)
        self.networks = tuple(ipaddress.ip_network(c.strip(), strict=False) for c in self.admin_cidrs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            self.networks
            and scope["type"] in ("http", "websocket")
            and matches_prefix(scope.get("path", ""), self.path_prefixes)
        ):
            client = scope.get("client")
            host = client[0] if client else None
            if not ip_in_networks(host, self.networks):
                log.info("refused %s from %r outside security.admin_cidrs", scope.get("path", ""), host)
                await _forbidden(scope, receive, send, "Forbidden")
                return
        await self.app(scope, receive, send)


# --------------------------------------------------------------------------- body size
def body_limit_for(method: str, path: str) -> int:
    """The largest request body accepted for ``method path`` (0 for ``GET``/``HEAD``)."""
    if method in ("GET", "HEAD"):
        return 0
    if matches_prefix(path, SMALL_BODY_PREFIXES):
        return BODY_LIMIT_SMALL
    if matches_prefix(path, SEED_BODY_PREFIXES):
        return BODY_LIMIT_SEED
    return BODY_LIMIT_DEFAULT


class _BodyTooLarge(Exception):
    """Raised from the wrapped ``receive`` once a streamed body passes its limit."""


class BodyLimitMiddleware:
    """Refuse request bodies over :func:`body_limit_for` with ``413`` (module docstring).

    The streamed case cannot stop the app mid-handler, so the wrapped ``receive`` raises; whatever the
    app (or a nested error middleware) then tries to send is replaced with the ``413``."""

    def __init__(self, app: ASGIApp, *, limit_for: Callable[[str, str], int] = body_limit_for) -> None:
        self.app = app
        self.limit_for = limit_for

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        limit = self.limit_for(method, path)
        declared: str | None = None
        for raw_name, raw_value in scope.get("headers", ()):
            if raw_name.lower() == b"content-length":
                declared = raw_value.decode("latin-1").strip()
        if declared is not None and (not declared.isdigit() or int(declared) > limit):
            log.info("refused %s %s: body of %s bytes (limit %d)", method, path, declared, limit)
            await _too_large(scope, receive, send)
            return

        received = 0
        exceeded = False
        started = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if exceeded and not started:
                return  # the app's answer to the aborted read (a 500 or 400) is replaced below
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded:
            log.info("refused %s %s: streamed body over %d bytes", method, path, limit)
            if not started:
                await _too_large(scope, receive, send)


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    response = PlainTextResponse("Request body too large", status_code=413, headers={"Connection": "close"})
    await response(scope, receive, send)


# --------------------------------------------------------------------------- response headers
class SecurityHeadersMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        csp: str = DEFAULT_CSP,
        no_store_prefixes: Iterable[str] = NO_STORE_PREFIXES,
        hsts: bool = False,
    ) -> None:
        self.app = app
        self.csp = csp
        self.no_store_prefixes = tuple(no_store_prefixes)
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        no_store = matches_prefix(scope.get("path", ""), self.no_store_prefixes)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "content-security-policy" not in headers:
                    headers["Content-Security-Policy"] = self.csp
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = REFERRER_POLICY
                if no_store:
                    headers["Cache-Control"] = "no-store"
                if self.hsts:
                    headers["Strict-Transport-Security"] = HSTS_VALUE
            await send(message)

        await self.app(scope, receive, send_with_headers)
