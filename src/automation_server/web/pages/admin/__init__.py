"""Admin console pages (architecture §11.5).

Every route checks a **permission** with the shared admin guard (``_common.guard`` / ``guard_sync``: one
policy for sessions, htmx and refusals), renders with ``web.components.layout.admin_page`` plus the
shared chrome (``_shell.chrome`` and ``_shell.page_tail``: sidebar counts, footer, the styled confirm
dialog and ``admin.js``), gets ``Cache-Control: no-store`` (middleware) and uses htmx for partial
updates. ``_common`` also has ``confirm_attrs``, ``plural``, ``audit_user_action`` and ``user_actor``;
``_validation`` is the read-only check of the saved configuration (Dashboard and System).

:data:`ROUTERS` is the list ``web.app.create_web`` registers: add a new admin module here, never in
``web/app.py``.
"""

from __future__ import annotations

from typing import Final

from fasthtml.core import APIRouter as UIRouter

from automation_server.web.pages.admin import (
    audit,
    brand,
    controls,
    dashboard,
    devices,
    panels,
    schedules,
    security,
    settings,
    system,
    users,
)

__all__ = ["ROUTERS"]

ROUTERS: Final[tuple[UIRouter, ...]] = (
    dashboard.router,
    panels.router,
    controls.router,
    devices.router,
    schedules.router,
    users.router,
    security.router,
    audit.router,
    settings.router,
    brand.router,
    system.router,
)
