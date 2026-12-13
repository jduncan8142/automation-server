"""Request plumbing and small pieces every admin page shares (Wave 4: one family, not three).

The dashboard (F2a), the configuration pages (F2b) and the access and system pages (F2c) were built
with private helpers each; these are the shared versions they all use now. A new admin page should use
them too (with ``layout.admin_page`` plus ``_shell.chrome``/``_shell.page_tail``):

- :func:`is_htmx` — an htmx request (``HX-Request: true``) that is not a history restore (htmx asks for
  a whole page then).
- :func:`guard` (``async``) / :func:`guard_sync` — the page guard. One policy for every admin route:

  ===============================  =====================================================
  no session, htmx                 ``401`` + ``HX-Redirect: /login`` (never a redirect htmx
                                   would follow and swap the sign-in page into a card)
  no session, otherwise            ``303`` to ``/login``
  missing permission, htmx or      ``403`` + an error toast (``HX-Trigger``), body
  not a GET                        ``Forbidden``
  missing permission, page load    ``403`` + the admin shell with a "no access" explanation
  ===============================  =====================================================

  Every refusal carries ``Cache-Control: no-store``. Extra permissions in ``*also`` must all be held.
  ``touch=False`` resolves the session without counting as activity: for requests a page makes by
  itself (socket-triggered refreshes), so a console left open still signs out when idle.
- :func:`not_found` — the answer for a record that does not exist (a stale link): the admin shell with
  a way back for a page load, ``404`` + an error toast for htmx.
- :func:`confirm_attrs` — ``hx-confirm`` plus the styled confirm dialog's title, button labels and
  tone. ``admin.js`` (loaded by every admin page) shows the page's one :func:`ConfirmDialog`
  (``_shell.page_tail`` adds it) instead of the browser's ``confirm()``.
- :func:`plural`, :func:`audit_user_action` (one audit row for something a signed-in user did) and
  :func:`user_actor` (a per-request command actor).
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Any, Final, Literal

import anyio
from fasthtml.common import A
from fasthtml.core import FtResponse
from starlette.requests import HTTPConnection
from starlette.responses import RedirectResponse, Response

from automation_server.audit import target_panel
from automation_server.auth.guards import LOGIN_PATH, NO_STORE, client_ip, current_user
from automation_server.auth.permissions import Permission, has_permission, permissions_for
from automation_server.auth.sessions import UserSession
from automation_server.core.controls import Actor, ActorKind
from automation_server.core.model import ActorType
from automation_server.services import Services, services
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.layout import ADMIN_NAV, admin_page
from automation_server.web.components.primitives import Card, EmptyState
from automation_server.web.components.toasts import toast_headers
from automation_server.web.pages.admin import _shell
from automation_server.web.pages.admin._shell import ConfirmDialog

__all__ = [
    "FORBIDDEN_TOAST",
    "NOT_FOUND_TOAST",
    "ConfirmDialog",
    "Refusal",
    "audit_user_action",
    "cancel_pairing_codes",
    "confirm_attrs",
    "forbidden",
    "guard",
    "guard_sync",
    "is_htmx",
    "login_required",
    "not_found",
    "plural",
    "user_actor",
]

FORBIDDEN_TOAST: Final = "You do not have permission to do that."
_NAV_KEYS: Final = {href.rstrip("/").rsplit("/", 1)[-1]: key for key, _, href in ADMIN_NAV}
_PAGE_NAMES: Final = {key: label for key, label, _ in ADMIN_NAV}

Refusal = Response | FtResponse
"""What :func:`guard` returns instead of the user: return it as it is."""


# --------------------------------------------------------------------------- requests
def is_htmx(conn: HTTPConnection) -> bool:
    """True for an htmx request (``HX-Request: true``) that is not a history restore."""
    headers = conn.headers
    return headers.get("hx-request", "").lower() == "true" and "hx-history-restore-request" not in headers


def login_required(conn: HTTPConnection) -> Response:
    """The answer to a request without a live session (see the module docstring)."""
    if is_htmx(conn):
        return Response(status_code=401, headers={"HX-Redirect": LOGIN_PATH, **NO_STORE})
    return RedirectResponse(LOGIN_PATH, status_code=303, headers=NO_STORE)


def forbidden(conn: HTTPConnection, message: str = FORBIDDEN_TOAST) -> Response:
    """A refused action: ``403`` with an error toast for htmx (nothing is swapped), plain otherwise."""
    headers = {**toast_headers(message, "error"), **NO_STORE} if is_htmx(conn) else dict(NO_STORE)
    return Response("Forbidden", status_code=403, media_type="text/plain", headers=headers)


def guard_sync(
    conn: HTTPConnection, permission: Permission, *also: Permission, touch: bool = True
) -> UserSession | Refusal:
    """The user when they hold ``permission`` **and** every one of ``also``; else the response to
    return (see the module docstring). Sync: it reads the session from the DB."""
    user = current_user(conn, touch=touch)
    if user is None:
        return login_required(conn)
    if all(has_permission(user.role, p) for p in (permission, *also)):
        return user
    if is_htmx(conn) or conn.scope.get("method", "GET") != "GET":
        return forbidden(conn)
    return FtResponse(_no_access(conn, user), status_code=403, headers=dict(NO_STORE))


async def guard(
    conn: HTTPConnection, permission: Permission, *also: Permission, touch: bool = True
) -> UserSession | Refusal:
    """:func:`guard_sync` from an ``async`` handler (the DB read runs in a worker thread)."""
    return await anyio.to_thread.run_sync(partial(guard_sync, conn, permission, *also, touch=touch))


NOT_FOUND_TOAST: Final = "That no longer exists. Reload the page."


def not_found(conn: HTTPConnection, user: UserSession, *, what: str = "page") -> Refusal:
    """A record that does not exist (a stale link to a deleted or renamed panel, control or device):
    ``404`` + an error toast for htmx (nothing is swapped), else the admin shell with an explanation and
    a way back."""
    if is_htmx(conn) or conn.scope.get("method", "GET") != "GET":
        headers = {**toast_headers(NOT_FOUND_TOAST, "error"), **NO_STORE} if is_htmx(conn) else dict(NO_STORE)
        return Response("Not found", status_code=404, media_type="text/plain", headers=headers)
    parts = conn.url.path.rstrip("/").split("/")
    active = _NAV_KEYS.get(parts[2], "") if len(parts) > 2 else ""
    back = A("Go to the dashboard", href="/admin", cls="btn btn-primary")
    section = (
        A(f"Back to {_PAGE_NAMES[active]}", href=f"/admin/{parts[2]}", cls="btn")
        if active and active != "dashboard"
        else None
    )
    svc = services(conn)
    body = Card(
        EmptyState(
            f"This {what} doesn't exist",
            text="It may have been renamed or deleted. Check the list and try again.",
            icon="search",
            actions=tuple(a for a in (section, back) if a is not None),
        ),
        cls="sys-card sys-no-access",
    )
    page = (
        *admin_page(
            "Not found",
            body,
            brand=svc.settings.brand,
            user=user,
            active=active,
            theme=resolved_theme(conn),
            **_shell.chrome(svc, user),
        ),
        *_shell.page_tail(),
    )
    return FtResponse(page, status_code=404, headers=dict(NO_STORE))


def _no_access(conn: HTTPConnection, user: UserSession) -> tuple[Any, ...]:
    """The admin shell with a "you don't have access" explanation (a refused page load)."""
    parts = conn.url.path.rstrip("/").split("/")
    active = _NAV_KEYS.get(parts[2], "") if len(parts) > 2 else ""
    page = _PAGE_NAMES.get(active, "this page")
    links = []
    if has_permission(user.role, Permission.STATUS_VIEW):
        links = [
            A("Go to the dashboard", href="/admin", cls="btn btn-primary"),
            A("Open the audit log", href="/admin/audit", cls="btn"),
        ]
    svc = services(conn)
    return (
        *admin_page(
            "No access",
            Card(
                EmptyState(
                    "You don't have access to this page",
                    text=f"Your role ({user.role}) can't open {page}. Ask an admin if you need it.",
                    icon="lock",
                    actions=tuple(links) if links else None,
                ),
                cls="sys-card sys-no-access",
            ),
            brand=svc.settings.brand,
            user=user,
            active=active,
            theme=resolved_theme(conn),
            **_shell.chrome(svc, user),
        ),
        *_shell.page_tail(),
    )


# --------------------------------------------------------------------------- confirm dialog
def confirm_attrs(
    message: str,
    *,
    title: str | None = None,
    ok: str = "Confirm",
    no: str = "Cancel",
    tone: Literal["danger", "primary"] = "danger",
) -> dict[str, str]:
    """Attributes for an htmx trigger that must be confirmed first: ``hx-confirm`` plus the dialog's
    title, OK and dismiss labels and tone (read by ``admin.js``). Name ``no`` when "Cancel" would be
    ambiguous ("Cancel code" → "Keep code")."""
    attrs = {"hx_confirm": message, "data_confirm_ok": ok, "data_confirm_no": no, "data_confirm_tone": tone}
    if title:
        attrs["data_confirm_title"] = title
    return attrs


# --------------------------------------------------------------------------- small helpers
def plural(count: int, word: str, many: str | None = None) -> str:
    """``1 panel``, ``2 panels`` (``many`` for irregular plurals)."""
    return f"{count} {word if count == 1 else many or word + 's'}"


def audit_user_action(
    svc: Services,
    conn: HTTPConnection,
    user: UserSession,
    action: str,
    *,
    target: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Queue an audit row for something ``user`` did from the admin console (non-blocking)."""
    svc.audit.record(
        action,
        actor_type=ActorType.USER,
        actor_id=user.username,
        target=target,
        detail=dict(detail or {}),
        ip=client_ip(conn),
    )


async def cancel_pairing_codes(
    svc: Services, conn: HTTPConnection, user: UserSession, panel_id: int, slug: str
) -> int:
    """Burn a panel's outstanding pairing codes on an admin's request (Admin → Panels' pair dialog and
    Admin → Security's code list) and audit it once, the same way from both pages:
    ``pairing_code_cancelled``, target ``panel:<slug>``, detail ``{"codes": n}``. (The automatic burn
    after too many wrong codes is ``pairing_codes_burned``.) Returns how many codes were burned."""
    burned = await anyio.to_thread.run_sync(svc.repo.burn_pairing_codes, panel_id)
    if burned:
        audit_user_action(
            svc, conn, user, "pairing_code_cancelled", target=target_panel(slug), detail={"codes": burned}
        )
    return burned


def user_actor(user: UserSession, conn: HTTPConnection, *, conn_id: str | None = None) -> Actor:
    """A per-request command actor for the signed-in user (never cached)."""
    return Actor(
        ActorKind.USER,
        conn_id=conn_id,
        user_id=user.user_id,
        username=user.username,
        permissions=frozenset(str(p) for p in permissions_for(user.role)),
        ip=client_ip(conn),
    )
