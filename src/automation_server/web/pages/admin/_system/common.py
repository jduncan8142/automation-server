"""Shared plumbing for the F2c admin pages: guard, shell, audit, htmx responses, time formatting.

**Guard.** :func:`guard` (sync) and :func:`guard_async` are the shared admin guard
(``admin._common.guard_sync`` / ``guard``: one policy for every admin page), with extra permissions that
must *all* be held (the database backup needs every admin permission). Handlers return anything that is
not a :class:`UserSession`; ``async`` handlers (which must read secrets with ``await req.form()``) use
:func:`guard_async`, which runs the DB read in a worker thread.

**Shell.** :func:`shell` wraps ``layout.admin_page`` with the resolved theme, the shared admin chrome
(``admin._shell``: sidebar counts — the Users count only for those who may manage users — footer, the
LIVE pill kept current by ``admin.js`` over ``/ws/admin``, the confirm dialog), the form dialog host
(``ui.DialogHost``) and the ``admin-system.js`` module.

**htmx responses.** State changes are htmx POSTs. :func:`hx_done` returns the fragment to swap plus
``HX-Trigger`` (a toast, and ``sys:dialog-close`` to close the dialog that held the form) and optional
``HX-Retarget``/``HX-Reswap``; a request without ``HX-Request`` (JavaScript off) gets a 303 back to the
page instead (post/redirect/get). :func:`hx_refuse` answers a refused action with an error toast and
swaps nothing. Form validation errors are answered with ``200`` and the re-rendered form: htmx 2 does
not swap 4xx responses.

**Time.** DB timestamps are aware UTC datetimes; pages show them in the server's local time zone
(the kiosks and the admin laptop share the site's clock) through :func:`When`, which carries the
exact UTC instant in ``<time datetime>`` and the full local time as a tooltip.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Collection
from datetime import datetime
from typing import Any, Final, Literal

from fasthtml.common import Script, Time
from fasthtml.core import HttpHeader
from starlette.requests import HTTPConnection
from starlette.responses import RedirectResponse

from automation_server.auth.guards import NO_STORE
from automation_server.auth.sessions import UserSession
from automation_server.services import Services, services
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.assets import static_url
from automation_server.web.components.format import ago, ahead, duration_text, span_text
from automation_server.web.components.layout import NavBadge, admin_page
from automation_server.web.components.toasts import TOAST_EVENT, ToastKind, hx_trigger_value
from automation_server.web.pages.admin import _shell
from automation_server.web.pages.admin._common import Refusal, is_htmx, plural
from automation_server.web.pages.admin._common import audit_user_action as audit
from automation_server.web.pages.admin._common import guard as guard_async
from automation_server.web.pages.admin._common import guard_sync as guard
from automation_server.web.pages.admin._system.ui import DIALOG_BODY, DialogHost

__all__ = [
    "DIALOG_BODY",
    "DIALOG_CLOSE_EVENT",
    "MAX_DB_ID",
    "SYSTEM_JS",
    "Refusal",
    "When",
    "ago",
    "ahead",
    "audit",
    "duration_text",
    "guard",
    "guard_async",
    "hx_done",
    "hx_refuse",
    "is_htmx",
    "local_text",
    "login_key_owner",
    "nav_badges",
    "plural",
    "shell",
    "span_text",
    "valid_id",
]

SYSTEM_JS: Final = "/static/js/admin-system.js"
DIALOG_CLOSE_EVENT: Final = "sys:dialog-close"
"""``HX-Trigger`` event that closes the dialog (``admin-system.js``)."""
MAX_DB_ID: Final = 2**63 - 1
"""The largest SQLite INTEGER: a bigger id in a URL is "no such row", never an ``OverflowError``."""
_MAX_TOAST: Final = 300


# --------------------------------------------------------------------------- shell
def valid_id(value: int) -> bool:
    """True for an id that can exist in the database (1 … :data:`MAX_DB_ID`)."""
    return 0 < value <= MAX_DB_ID


def login_key_owner(key: str, usernames: Collection[str]) -> tuple[str, str | None] | None:
    """``(username, address or None)`` for a sign-in throttle key (``u:<name>``, a remembered device's
    ``u:<name>@device:<id>`` of ``auth.throttle.login_keys`` → address ``device:<id>``, or the older
    per-address ``u:<name>@<addr>``); None for other keys.

    Usernames may contain ``@`` (never ``:``), so ``u:bob@site`` is the global key of ``bob@site`` when
    that account exists, and otherwise the per-client key of ``bob`` from ``site`` only when ``bob``
    exists (or, for unknown names, when ``site`` is an IP address or a device)."""
    if not key.startswith("u:"):
        return None
    rest = key[2:]
    if rest in usernames:
        return rest, None
    name, sep, addr = rest.rpartition("@")
    if sep and name and (name in usernames or _is_ip(addr) or addr.startswith("device:")):
        return name, addr
    return rest, None


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def nav_badges(svc: Services, user: UserSession | None = None) -> dict[str, NavBadge | int]:
    """Sidebar counts like mockup B (``admin._shell.nav_badges``): panels, controls, devices (a warning
    when any needs attention) and users (only for ``user`` holding ``users.manage``). Reads the in-memory
    site and health, plus one ``COUNT`` (sync: call from a sync handler)."""
    return _shell.nav_badges(svc, user=user)


def shell(
    conn: HTTPConnection,
    user: UserSession,
    title: str,
    *content: Any,
    active: str,
    summary: Any = None,
    actions: Any = None,
) -> tuple[Any, ...]:
    """A full admin page for one of the F2c pages (sync: :func:`nav_badges` reads the DB). ``summary``
    may be markup (an element with an id that htmx responses replace out of band)."""
    svc = services(conn)
    return (
        *admin_page(
            title,
            *content,
            DialogHost(),
            Script(type="module", src=static_url(SYSTEM_JS)),
            brand=svc.settings.brand,
            user=user,
            active=active,
            theme=resolved_theme(conn),
            summary=summary,
            actions=actions,
            **_shell.chrome(svc, user),
        ),
        *_shell.page_tail(),
    )


# --------------------------------------------------------------------------- htmx responses
def _events(toast: str | None, kind: ToastKind, close_dialog: bool) -> list[HttpHeader]:
    events: dict[str, Any] = {}
    if toast:
        events[TOAST_EVENT] = {"message": toast[:_MAX_TOAST], "kind": kind}
    if close_dialog:
        events[DIALOG_CLOSE_EVENT] = True
    return [HttpHeader("HX-Trigger", hx_trigger_value(events))] if events else []


def hx_done(
    conn: HTTPConnection,
    *parts: Any,
    redirect: str,
    toast: str | None = None,
    kind: ToastKind = "success",
    close_dialog: bool = False,
    retarget: str | None = None,
    reswap: str | None = None,
) -> Any:
    """The answer to a successful htmx action (see the module docstring); 303 to ``redirect`` without
    htmx."""
    if not is_htmx(conn):
        return RedirectResponse(redirect, status_code=303, headers=NO_STORE)
    headers = _events(toast, kind, close_dialog)
    if retarget:
        headers.append(HttpHeader("HX-Retarget", retarget))
    if reswap:
        headers.append(HttpHeader("HX-Reswap", reswap))
    return (*(parts or ("",)), *headers)


def hx_refuse(conn: HTTPConnection, message: str, *, redirect: str, kind: ToastKind = "error") -> Any:
    """A refused action: an error toast, nothing swapped (303 to ``redirect`` without htmx)."""
    return hx_done(conn, "", redirect=redirect, toast=message, kind=kind, reswap="none")


# --------------------------------------------------------------------------- time
# span_text, duration_text, ago and ahead come from ``web.components.format`` (one wording everywhere).
def local_text(dt: datetime, *, seconds: bool = False) -> str:
    """``2026-10-18 19:42`` in the server's local time zone."""
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def When(
    dt: datetime | None,
    now: datetime,
    *,
    mode: Literal["ago", "ahead", "absolute"] = "ago",
    empty: str = "—",
    cls: str | None = None,
) -> Any:
    """A ``<time>`` showing ``dt`` relatively (or absolutely) with the full local time as tooltip."""
    if dt is None:
        return Time(empty, cls=cls) if cls else empty
    text = {"ago": ago, "ahead": ahead}.get(mode)
    shown = text(dt, now) if text else local_text(dt)
    return Time(shown, datetime=dt.isoformat(), title=local_text(dt, seconds=True), cls=cls)
