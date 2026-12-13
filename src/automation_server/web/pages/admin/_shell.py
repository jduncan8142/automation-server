"""Chrome shared by every admin page (Wave 3 integration): sidebar badges, sidebar footer, live layer,
the styled confirm dialog.

The dashboard (F2a), the configuration pages (F2b) and the system pages (F2c) render the same sidebar
— counts for panels, controls and devices, a warning flag for controls that need setup and for devices
that need attention, the Users count for those who may manage users — and the same footer, and every
one ends with :func:`page_tail`: the styled confirm dialog and ``admin.js``, which keeps the top bar's
LIVE pill and the Devices flag current over ``/ws/admin`` (the pill starts as OFFLINE and turns LIVE
once the socket is open), shows that dialog for ``hx-confirm`` and toasts failed htmx requests that
brought no toast of their own.

Reads in-memory state plus, for the Users count, one ``COUNT`` query: call :func:`chrome` from a sync
handler or a worker thread, or pass ``users`` when the count is already known.
"""

from __future__ import annotations

import contextlib
from typing import Any, Final

from fasthtml.common import H2, B, Br, Button, Dialog, Div, P, Script, Span

from automation_server import __version__
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.sessions import UserSession
from automation_server.drivers.base import Health
from automation_server.services import Services
from automation_server.web.components.assets import static_url
from automation_server.web.components.icons import Icon
from automation_server.web.components.layout import NavBadge, format_uptime

__all__ = [
    "ADMIN_JS",
    "BAD_HEALTH",
    "ConfirmDialog",
    "chrome",
    "live_script",
    "nav_badges",
    "page_tail",
    "sidebar_footer",
]

ADMIN_JS: Final = "/static/js/admin.js"
BAD_HEALTH: Final = frozenset({Health.DEGRADED, Health.OFFLINE, Health.ERROR})
"""Device states that count as "needs attention" (the sidebar's Devices flag; admin.js uses the same)."""


def nav_badges(
    svc: Services, *, user: UserSession | None = None, users: int | None = None
) -> dict[str, NavBadge | int]:
    """Sidebar counts: panels; controls (a warning when some need setup); devices (a warning when some
    are degraded, offline or in error: danger when any is offline or in error); users — ``users`` when
    given, else counted for a ``user`` who may manage users."""
    site = svc.controls.site
    badges: dict[str, NavBadge | int] = {"panels": len(site.panels)}
    broken = len(svc.controls.broken())
    badges["controls"] = (
        NavBadge(broken, tone="warn", label=f"{broken} {'needs' if broken == 1 else 'need'} setup")
        if broken
        else len(site.controls)
    )
    health = svc.controls.health()
    attention = [d for d, h in health.items() if h.status in BAD_HEALTH]
    if attention:
        severe = any(health[d].status in (Health.OFFLINE, Health.ERROR) for d in attention)
        noun = "device needs" if len(attention) == 1 else "devices need"
        badges["devices"] = NavBadge(
            len(attention), tone="danger" if severe else "warn", label=f"{len(attention)} {noun} attention"
        )
    else:
        badges["devices"] = len(site.devices)
    if users is None and user is not None and has_permission(user.role, Permission.USERS_MANAGE):
        users = svc.repo.count_users()
    if users is not None:
        badges["users"] = users
    return badges


def _db_size(svc: Services) -> int:
    total = 0
    for suffix in ("", "-wal"):
        path = svc.settings.db_path.with_name(svc.settings.db_path.name + suffix)
        with contextlib.suppress(OSError):
            total += path.stat().st_size
    return total


def _size(nbytes: int) -> str:
    if nbytes < 1024 * 1024:
        return f"{max(1, round(nbytes / 1024))} KB"
    return f"{nbytes / (1024 * 1024):.1f} MB"


def sidebar_footer(svc: Services) -> Any:
    """``v1.0.0 · build <id>`` / ``Server up 3d 4h · DB 2.4 MB`` (mockup B sidebar footer)."""
    build = "" if svc.build == __version__ else f" · build {svc.build}"
    return (
        B(f"v{__version__}"),
        Span(build),
        Br(),
        Span(f"Server up {format_uptime(svc.uptime())} · DB {_size(_db_size(svc))}"),
    )


def chrome(svc: Services, user: UserSession | None, *, users: int | None = None) -> dict[str, Any]:
    """The ``layout.admin_page`` keyword arguments every admin page shares (pair with :func:`live_script`)."""
    return {
        "nav_badges": nav_badges(svc, user=user, users=users),
        "footer": sidebar_footer(svc),
        "live": False,
    }


def live_script() -> Any:
    """The ``admin.js`` module tag (LIVE pill, Devices flag, confirm dialog, error toasts; the
    dashboard's live cards)."""
    return Script(type="module", src=static_url(ADMIN_JS))


def ConfirmDialog() -> Any:
    """The page's styled confirm dialog: ``admin.js`` fills it from the trigger's ``hx-confirm`` and
    ``data-confirm-title/-ok/-no/-tone`` (``_common.confirm_attrs``) and shows it."""
    return Dialog(
        Div(
            Span(Icon("alert-triangle"), cls="confirm-icon", aria_hidden="true"),
            H2("Are you sure?", id="confirm-title", data_confirm_title=True),
            cls="dialog-head",
        ),
        Div(P("", id="confirm-text", data_confirm_text=True), cls="dialog-body"),
        Div(
            Button("Cancel", type="button", cls="btn", data_confirm_cancel=True),
            Button("Confirm", type="button", cls="btn btn-danger", data_confirm_ok=True),
            cls="dialog-foot",
        ),
        id="confirm-dialog",
        cls="dialog confirm-dialog",
        role="alertdialog",
        aria_labelledby="confirm-title",
        aria_describedby="confirm-text",
    )


def page_tail() -> tuple[Any, Any]:
    """What every admin page ends with: the confirm dialog and ``admin.js``."""
    return ConfirmDialog(), live_script()
