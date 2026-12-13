"""Origin / Sec-Fetch-Site CSRF and CSWSH checks (architecture §9.7).

Valsorda's / Go 1.25 ``CrossOriginProtection`` algorithm, made stricter as the architecture asks:

1. Safe methods (GET, HEAD, OPTIONS) pass (WebSocket handshakes do not count as safe).
2. ``Origin`` in ``trusted_origins`` passes (compared after :func:`normalize_origin`: scheme and host
   are case-insensitive and a default port is the same as none).
3. With ``Sec-Fetch-Site``: only ``same-origin`` and ``none`` pass.
4. No ``Origin`` (and no ``Sec-Fetch-Site``): the request is not from a browser page, so it passes —
   **except** a cookie-authenticated mutation (it carries ``as_session``/``as_panel``/``as_elev`` or
   their ``__Host-`` forms), which must carry ``HX-Request`` or ``Content-Type: application/json``
   (OWASP: a missing ``Origin`` is not proof of same-origin). Neither can be sent cross-site without a
   CORS preflight, which this server never grants.
5. Otherwise pass only if Origin's ``host:port`` equals ``Host`` (``Origin: null`` never does).

**WebSocket handshakes** (cross-site WebSocket hijacking) follow the same steps: a browser always sends
``Origin`` on a handshake, so a foreign or ``null`` Origin is refused, while a handshake without one
comes from a non-browser client (no ambient cookies to abuse) and passes. On plain-HTTP LANs browsers
omit ``Sec-Fetch-Site`` and the Origin == Host comparison does the work; ``TrustedHostMiddleware``
(outermost) is what stops DNS rebinding, where Origin and Host are both the attacker's name.

The ASGI wrapper lives in :mod:`automation_server.web.middleware`.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Final
from urllib.parse import urlsplit

from starlette.requests import cookie_parser

from automation_server.auth import ELEVATION_COOKIE, PANEL_COOKIE, SESSION_COOKIE, cookie_name

__all__ = [
    "ALLOWED_FETCH_SITES",
    "CREDENTIAL_COOKIES",
    "SAFE_METHODS",
    "has_credential_cookie",
    "normalize_origin",
    "origin_allowed",
]

SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})
ALLOWED_FETCH_SITES: Final = frozenset({"same-origin", "none"})

CREDENTIAL_COOKIES: Final = frozenset(
    cookie_name(base, https=https)
    for base in (SESSION_COOKIE, PANEL_COOKIE, ELEVATION_COOKIE)
    for https in (False, True)
)
"""Cookies that authenticate a request (the theme cookie is not one)."""


_DEFAULT_PORTS: Final = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def normalize_origin(origin: str) -> str:
    """``scheme://host[:port]`` lower-cased, without a trailing slash or a default port.

    ``http://Admin.Example:80/`` → ``http://admin.example``. Anything unparsable is only trimmed and
    lower-cased (it then matches nothing a browser sends)."""
    text = origin.strip().rstrip("/")
    try:
        parts = urlsplit(text)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return text.lower()
    scheme = parts.scheme.lower()
    if not scheme or not host:
        return text.lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def has_credential_cookie(cookie_header: str | None, names: Collection[str] = CREDENTIAL_COOKIES) -> bool:
    """True when the raw ``Cookie`` header carries any credential cookie (non-empty value)."""
    if not cookie_header:
        return False
    cookies = cookie_parser(cookie_header)
    return any(cookies.get(name) for name in names)


def _non_browser_signal(headers: Mapping[str, str]) -> bool:
    """A header a cross-site page cannot send without a CORS preflight."""
    if headers.get("hx-request", "").strip():
        return True
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type == "application/json"


def _same_host(origin: str, host: str) -> bool:
    try:
        netloc = urlsplit(origin.strip()).netloc
    except ValueError:
        return False
    return bool(netloc) and netloc.lower() == host.strip().lower()


def _trusted(origin: str, trusted_origins: Collection[str]) -> bool:
    return origin in trusted_origins or any(normalize_origin(t) == origin for t in trusted_origins)


def origin_allowed(
    method: str,
    headers: Mapping[str, str],
    *,
    websocket: bool = False,
    trusted_origins: Collection[str] = (),
) -> bool:
    """Decide whether a request may proceed. ``headers`` keys are lower-case (see the module docstring);
    ``trusted_origins`` match after :func:`normalize_origin` (pass them pre-normalized to save work)."""
    if not websocket and method.upper() in SAFE_METHODS:
        return True
    origin = headers.get("origin")
    if origin is not None and trusted_origins and _trusted(normalize_origin(origin), trusted_origins):
        return True
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site.strip().lower() in ALLOWED_FETCH_SITES
    if origin is None:
        if websocket or not has_credential_cookie(headers.get("cookie")):
            return True
        return _non_browser_signal(headers)
    return _same_host(origin, headers.get("host", ""))
