"""Shared request guards for FastHTML pages, FastAPI routes and WebSocket handlers.
One place decides "who is this?" so every surface answers the same way:

- :func:`current_user` — the live login session of a request **or** WebSocket (``HTTPConnection``),
  or None (``touch=False``: without counting as activity). Sync (DB): call it from sync handlers
  (threadpool) or use :func:`current_user_async`.
  :func:`session_hash` gives the socket registry (``Hub.register(session_hash=...)``) and the 60 s
  re-check (``auth.sessions.session_watchdog``) the hash of the connection's session.
- :func:`require_page_user` — the guard for **FastHTML pages** (``fasthtml.core.APIRouter`` has no
  per-route ``before=``, so handlers call it first)::

      user = require_page_user(req, Permission.STATUS_VIEW)
      if isinstance(user, Response):
          return user

  Policy: no session → ``303`` to ``/login``; session without the permission → ``403`` page. Both
  carry ``Cache-Control: no-store``. FastAPI routes use :func:`require_api_user` (through
  ``api.deps.require_permission``): 401/403 JSON with ``no-store``. WebSockets accept, send ``error``
  ``unauthorized``/``forbidden`` and close 4401/4403.
- :func:`panel_credential` — the panel credential (pairing cookie, allowlisted IP or open mode) a
  request or socket holds for one panel slug, shared by ``/panel/{slug}``, ``/ws/panel/{slug}`` and the
  PIN/lock handlers; :func:`kiosk_credential` is the ``/kiosk`` variant.
- :func:`elevation_of` — the live elevation of **this browser** (its ``as_elev`` cookie) for a panel
  credential; checked on every advanced request/command, never cached.
- :func:`device_cookie` — the remembered-device cookie the sign-in throttle reads (``auth.devices``).
- :func:`client_ip` — the peer address uvicorn reports (``X-Forwarded-For`` only when
  ``server.proxy_headers`` is configured, in which case uvicorn has already rewritten the peer;
  architecture §9.6). IPv4-mapped IPv6 addresses are reported as IPv4.
"""

from __future__ import annotations

from functools import partial
from typing import Final

import anyio
from fastapi import HTTPException, status
from starlette.requests import HTTPConnection
from starlette.responses import RedirectResponse, Response

from automation_server.auth import PANEL_COOKIE, cookie_name
from automation_server.auth.devices import device_cookie_name
from automation_server.auth.elevation import Elevation, elevation_cookie_name
from automation_server.auth.panels import PanelCredential, normalize_ip
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.sessions import SESSION_SID_KEY, UserSession, hash_sid
from automation_server.services import services

__all__ = [
    "LOGIN_PATH",
    "NO_STORE",
    "client_ip",
    "current_user",
    "current_user_async",
    "device_cookie",
    "elevation_cookie",
    "elevation_of",
    "kiosk_credential",
    "panel_cookie",
    "panel_credential",
    "panel_credential_async",
    "require_api_user",
    "require_page_user",
    "session_hash",
    "session_sid_of",
]

LOGIN_PATH: Final = "/login"
NO_STORE: Final = {"Cache-Control": "no-store"}


def client_ip(conn: HTTPConnection) -> str | None:
    """The client's IP (normalized), the raw peer host if it is not an IP, or None."""
    if not conn.client:
        return None
    return normalize_ip(conn.client.host) or conn.client.host


# --------------------------------------------------------------------------- users
def session_sid_of(conn: HTTPConnection) -> str | None:
    """The raw sid in this connection's signed session cookie, or None."""
    session = conn.scope.get("session") or {}
    sid = session.get(SESSION_SID_KEY)
    return sid if isinstance(sid, str) and sid else None


def session_hash(conn: HTTPConnection) -> str | None:
    """``sha256(sid)`` of this connection's session (for the socket registry), or None."""
    sid = session_sid_of(conn)
    return hash_sid(sid) if sid else None


def current_user(conn: HTTPConnection, *, touch: bool = True) -> UserSession | None:
    """The logged-in user of this request or WebSocket, or None (sync: reads the DB).

    ``touch`` records activity (the idle timer); pass False for requests a page or socket makes by
    itself (socket-triggered refreshes, reconnects): they must not keep a session from idling out."""
    sid = session_sid_of(conn)
    if sid is None:
        return None
    sessions = services(conn).auth.sessions
    return sessions.resolve(sid) if touch else sessions.resolve_hash(hash_sid(sid), touch=False)


async def current_user_async(conn: HTTPConnection, *, touch: bool = True) -> UserSession | None:
    """:func:`current_user` from async code (WebSocket handlers): the DB work runs in a thread."""
    return await anyio.to_thread.run_sync(partial(current_user, conn, touch=touch))


def require_page_user(conn: HTTPConnection, permission: Permission) -> UserSession | Response:
    """The user when they hold ``permission``; otherwise the response to return (see module docstring)."""
    user = current_user(conn)
    if user is None:
        return RedirectResponse(LOGIN_PATH, status_code=303, headers=NO_STORE)
    if not has_permission(user.role, permission):
        return Response("Forbidden", status_code=403, media_type="text/plain", headers=NO_STORE)
    return user


def require_api_user(conn: HTTPConnection, permission: Permission) -> UserSession:
    """The user when they hold ``permission``; raises ``HTTPException`` 401 (no session) or 403."""
    user = current_user(conn)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in required", headers=dict(NO_STORE))
    if not has_permission(user.role, permission):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed", headers=dict(NO_STORE))
    return user


# --------------------------------------------------------------------------- panels
def panel_cookie(conn: HTTPConnection) -> str | None:
    """The raw ``as_panel`` cookie value (``__Host-as_panel`` with HTTPS), or None."""
    https = services(conn).settings.server.https
    return conn.cookies.get(cookie_name(PANEL_COOKIE, https=https))


def device_cookie(conn: HTTPConnection) -> str | None:
    """The raw remembered-device cookie (``as_device``; ``__Host-as_device`` with HTTPS), or None.
    Not a credential: it only picks the sign-in throttle key (``auth.devices``)."""
    https = services(conn).settings.server.https
    return conn.cookies.get(device_cookie_name(https=https))


def panel_credential(conn: HTTPConnection, slug: str) -> PanelCredential | None:
    """The credential this request/socket holds for panel ``slug`` (sync: touches the DB)."""
    svc = services(conn)
    return svc.auth.panels.resolve(slug, cookie=panel_cookie(conn), client_ip=client_ip(conn))


def kiosk_credential(conn: HTTPConnection, requested_slug: str | None = None) -> PanelCredential | None:
    """``/kiosk``: the panel this device may open (pairing cookie, allowlisted IP, or an open panel)."""
    svc = services(conn)
    return svc.auth.panels.resolve_kiosk(
        cookie=panel_cookie(conn), client_ip=client_ip(conn), requested_slug=requested_slug
    )


def elevation_cookie(conn: HTTPConnection) -> str | None:
    """The raw ``as_elev`` cookie value (``__Host-as_elev`` with HTTPS), or None."""
    https = services(conn).settings.server.https
    return conn.cookies.get(elevation_cookie_name(https=https))


def elevation_of(
    conn: HTTPConnection, credential: PanelCredential, *, touch: bool = True
) -> Elevation | None:
    """This browser's live elevation for the credential's panel **and holder**, or None.

    ``touch`` records activity (every advanced request/command does)."""
    store = services(conn).auth.elevations
    return store.check(
        elevation_cookie(conn), panel_id=credential.panel_id, holder=credential.holder, touch=touch
    )


async def panel_credential_async(conn: HTTPConnection, slug: str) -> PanelCredential | None:
    """:func:`panel_credential` from async code (WebSocket handlers)."""
    return await anyio.to_thread.run_sync(partial(panel_credential, conn, slug))
