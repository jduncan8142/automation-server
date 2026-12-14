"""``GET /admin``: the live Dashboard (permission ``status.view``; architecture §11.5, mockup B
"Console").

The page is server-rendered complete (it reads correctly without JavaScript) and then kept live by
``static/js/admin.js`` over ``/ws/admin``:

- **Device health cards**: name, driver kind + address (mono), status pill, the recent-health bar
  (``live.admin_ws.HealthHistory``), a one-line detail; ``sim`` devices get a *Simulate* row for users
  with ``config.edit`` (online/offline switch, "Inject change": the one Simulate route,
  ``POST /admin/devices/{id}/simulate`` with ``view=toast``, which calls ``ControlService.simulate``).
- **Integrity**: validation errors/warnings (``ControlService.report``), broken controls, active
  lockouts (distinct accounts, addresses and PIN holders locked by the login, PIN and pairing
  throttles) and PIN failures in the last hour. "Run validation" (``POST /admin/validate``,
  ``config.edit``) is **read-only** (``admin._validation.run_check``, shared with System's "Check
  stored config"): it validates the saved configuration against the running drivers plus the drivers'
  current binding errors, and swaps the card in place. It never applies anything (no reload, no driver
  restart); saved changes that are not live yet are reported as a warning. The card keeps showing that
  result until another configuration goes live.
- **Connected panels**: every configured panel, one row per live socket (IP, build, page, elevation)
  or an *Offline* row with the last time its kiosk was seen. Re-rendered by htmx
  (``GET /admin/dashboard/panels``) whenever the socket reports a presence change.
- **Live controls**: every control — scene pickers (with Re-send), horizontal sliders with readout and
  cap, Mute buttons — operated over ``/ws/admin`` (``controls.operate``). A scene option the wall
  panel asks to hold (``confirm = "hold"``, e.g. "Off") is confirmed in a dialog first. "Re-send" posts to
  ``/admin/live/{id}/resend`` (``ControlService.resend``). A level whose value is not known yet (a
  command-only path after a restart) is set by clicking its track (admin.js sends an absolute ``set``).
  Re-rendered after Run validation and after the socket reconnects (``GET /admin/dashboard/live``).
- **Recent activity**: the audit tail with action-code chips, re-rendered by htmx
  (``GET /admin/dashboard/activity``) when the socket delivers new audit rows.
- Banners for panels in ``open`` mode (architecture §9.6) and the site-wide PIN-failure alert (§9.5).

Handlers are ``async``: in-memory control state is read on the event loop (where ``ControlService``
mutates it) and the few DB reads run in a worker thread. Every route uses the shared admin guard
(``admin._common.guard``). The ``GET /admin/dashboard/*`` partials refresh themselves on socket
events, so they resolve the session **without touching it** (``touch=False``): a dashboard left open
still signs out after the idle timeout (architecture §9.2).

The sidebar counts and footer every admin page shows live in ``admin._shell``; times, browsers and
device addresses are written with ``web.components.format``. *Simulate* posts to the one route on
Admin → Devices (``ControlService.simulate``).

This module keeps the routes, the page and its banners; each card is built by a module of the private
package ``admin._dashboard`` (``devices``, ``integrity``, ``live``, ``panels``, ``activity``, and
``common`` for the shared DB read). The names other modules and tests import from here
(``activity_summary``, ``device_address``, ``user_agent_label``, ``BAD_HEALTH``) are re-exported.
"""

from __future__ import annotations

from typing import Any, Final

import anyio
from fasthtml.common import A, B, Div, Span
from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request
from starlette.responses import Response

from automation_server.auth.guards import NO_STORE
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.pin import SITE_ALERT_PER_HOUR
from automation_server.auth.sessions import UserSession
from automation_server.core.model import PanelAuthMode, SiteConfig
from automation_server.live.admin_ws import HEALTH_SLOT_S, health_history
from automation_server.services import Services, services
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.assets import static_url
from automation_server.web.components.controls import json_block
from automation_server.web.components.format import device_address, user_agent_label
from automation_server.web.components.icons import SPRITE_URL, Icon
from automation_server.web.components.layout import admin_page
from automation_server.web.components.primitives import HEALTH_PRESENTATION, Btn
from automation_server.web.components.toasts import ToastKind, toast_headers, toast_trigger
from automation_server.web.pages.admin import _shell
from automation_server.web.pages.admin._common import guard, plural, user_actor
from automation_server.web.pages.admin._dashboard.activity import activity_card, activity_summary
from automation_server.web.pages.admin._dashboard.common import DbView, audit_tail, read_db
from automation_server.web.pages.admin._dashboard.devices import device_card
from automation_server.web.pages.admin._dashboard.integrity import _lockouts as _lockouts
from automation_server.web.pages.admin._dashboard.integrity import integrity_card
from automation_server.web.pages.admin._dashboard.live import UNKNOWN_LEVEL_NOTE as UNKNOWN_LEVEL_NOTE
from automation_server.web.pages.admin._dashboard.live import live_controls_card
from automation_server.web.pages.admin._dashboard.panels import panels_card
from automation_server.web.pages.admin._validation import run_check

__all__ = [
    "BAD_HEALTH",
    "activity_summary",
    "device_address",
    "router",
    "user_agent_label",
]

router = UIRouter()

ADMIN_JS: Final = _shell.ADMIN_JS
BAD_HEALTH: Final = _shell.BAD_HEALTH
"""Device states that count as "needs attention" (the sidebar's Devices flag)."""


# =========================================================================== shared helpers
def _toast(message: str, kind: ToastKind = "info", *, status_code: int = 200) -> Response:
    return Response(status_code=status_code, headers={**toast_headers(message, kind), **NO_STORE})


def _pair_action(site: SiteConfig, *, can_pair: bool, can_edit: bool) -> Any:
    """The header's pairing button. Codes are issued on a panel's page: with one panel it opens that
    page with the pair dialog open (``?pair=1``); with several, the panel list, where every row has a
    "Pair" action; with none, "New panel" (pairing needs a panel first)."""
    if not site.panels:
        return Btn("New panel", variant="primary", icon="plus", href="/admin/panels/new") if can_edit else ""
    if not can_pair:
        return ""
    href = f"/admin/panels/{site.panels[0].slug}?pair=1" if len(site.panels) == 1 else "/admin/panels"
    return Btn("Pair a kiosk", variant="primary", icon="key-round", href=href)


# =========================================================================== banners
def _offline_banner() -> Any:
    """Shown by admin.css while ``<html data-conn="offline">`` (after 1.5 s, architecture §11.4)."""
    return Div(
        Icon("wifi-off"),
        Div(B("Reconnecting to the server…"), Span(" Live controls are paused.")),
        cls="banner dash-offline",
        role="status",
    )


def _banners(svc: Services, db: DbView) -> list[Any]:
    out: list[Any] = []
    open_panels = [
        p.name for p in svc.controls.site.panels if (p.auth_mode or db.default_mode) is PanelAuthMode.OPEN
    ]
    if open_panels:
        names = ", ".join(open_panels)
        out.append(
            Div(
                Icon("alert-triangle"),
                Div(
                    B(f"Open mode: {names}"),
                    Span(
                        " — anyone on the network can operate "
                        + ("this panel" if len(open_panels) == 1 else "these panels")
                        + ". Use pairing for normal installs."
                    ),
                ),
                A("Panels", href="/admin/panels", cls="btn btn-xs"),
                cls="banner dash-banner",
                role="status",
            )
        )
    failures = svc.auth.pin_failures.count()
    if failures >= SITE_ALERT_PER_HOUR:
        out.append(
            Div(
                Icon("alert-circle"),
                Div(
                    B(f"{failures} incorrect PIN attempts in the last hour"),
                    Span(" — someone may be guessing the advanced-page PIN."),
                ),
                A("Security", href="/admin/security", cls="btn btn-xs"),
                cls="banner banner-danger dash-banner",
                role="alert",
            )
        )
    return out


# =========================================================================== page
def _client_config(svc: Services, *, can_operate: bool) -> Any:
    """Non-executable JSON for admin.js (CSP-safe data block)."""
    data = {
        "build": svc.build,
        "ws": "/ws/admin",
        "canOperate": can_operate,
        "slotSeconds": HEALTH_SLOT_S,
        "sprite": static_url(SPRITE_URL),
        "health": {
            h.value: {"tone": p.tone, "icon": p.icon, "word": p.word} for h, p in HEALTH_PRESENTATION.items()
        },
        "attention": sorted(h.value for h in BAD_HEALTH),
    }
    return json_block(data, id="dash-config")


def _summary(site: SiteConfig) -> str:
    return " · ".join(
        (
            plural(len(site.devices), "device"),
            plural(len(site.controls), "control"),
            plural(len(site.panels), "panel"),
        )
    )


@router("/admin", methods=["get"], name="admin_dashboard")
async def dashboard_page(req: Request) -> Any:
    user = await guard(req, Permission.STATUS_VIEW)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    db = await anyio.to_thread.run_sync(read_db, svc)
    site = svc.controls.site
    health = svc.controls.health()
    now = svc.clock.time()
    health_history(svc).observe(health, now)
    can_operate = has_permission(user.role, Permission.CONTROLS_OPERATE)
    can_edit = has_permission(user.role, Permission.CONFIG_EDIT)
    bound: dict[str, int] = {}
    for control in site.controls:
        for device_id in control.device_ids():
            bound[device_id] = bound.get(device_id, 0) + 1
    cards = [
        device_card(svc, d, health[d.id], now=now, can_simulate=can_edit, controls=bound.get(d.id, 0))
        for d in site.devices
    ]
    actions = (
        Btn(
            "Run validation",
            icon="check-circle",
            hx_post="/admin/validate",
            hx_target="#dash-integrity",
            hx_swap="outerHTML",
            hx_disabled_elt="this",
        )
        if can_edit
        else "",
        _pair_action(site, can_pair=has_permission(user.role, Permission.SECURITY_MANAGE), can_edit=can_edit),
    )
    content = Div(
        _offline_banner(),
        *_banners(svc, db),
        Div(
            Div(
                Div(*cards, integrity_card(svc), cls="dash-health"),
                live_controls_card(svc, can_operate=can_operate, can_edit=can_edit),
                cls="dash-col",
            ),
            Div(
                panels_card(svc, db, can_edit=can_edit),
                activity_card(svc, db.audit, db.usernames),
                cls="dash-col",
            ),
            cls="dash-grid",
        ),
        _client_config(svc, can_operate=can_operate),
        cls="dash",
        data_dashboard=True,
    )
    return (
        *admin_page(
            "Dashboard",
            content,
            brand=svc.settings.brand,
            user=user,
            active="dashboard",
            theme=resolved_theme(req),
            summary=_summary(site),
            actions=actions,
            crumbs=(("Overview", None), ("Dashboard", None)),
            **_shell.chrome(
                svc, user, users=db.users if has_permission(user.role, Permission.USERS_MANAGE) else None
            ),
        ),
        *_shell.page_tail(),
    )


# --------------------------------------------------------------------------- partials (htmx)
# These refresh themselves on socket events (presence, audit, reconnect): never user activity.
@router("/admin/dashboard/panels", methods=["get"], name="admin_dash_panels")
async def dashboard_panels(req: Request) -> Any:
    user = await guard(req, Permission.STATUS_VIEW, touch=False)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    db = await anyio.to_thread.run_sync(lambda: read_db(svc, audit=False))
    return panels_card(svc, db, can_edit=has_permission(user.role, Permission.CONFIG_EDIT))


@router("/admin/dashboard/activity", methods=["get"], name="admin_dash_activity")
async def dashboard_activity(req: Request) -> Any:
    user = await guard(req, Permission.STATUS_VIEW, touch=False)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    rows, usernames = await anyio.to_thread.run_sync(audit_tail, svc)
    return activity_card(svc, rows, usernames)


@router("/admin/dashboard/integrity", methods=["get"], name="admin_dash_integrity")
async def dashboard_integrity(req: Request) -> Any:
    user = await guard(req, Permission.STATUS_VIEW, touch=False)
    if not isinstance(user, UserSession):
        return user
    return integrity_card(services(req))


@router("/admin/dashboard/live", methods=["get"], name="admin_dash_live")
async def dashboard_live(req: Request) -> Any:
    user = await guard(req, Permission.STATUS_VIEW, touch=False)
    if not isinstance(user, UserSession):
        return user
    return live_controls_card(
        services(req),
        can_operate=has_permission(user.role, Permission.CONTROLS_OPERATE),
        can_edit=has_permission(user.role, Permission.CONFIG_EDIT),
    )


# --------------------------------------------------------------------------- actions (htmx)
@router("/admin/validate", methods=["post"], name="admin_validate")
async def run_validation(req: Request) -> Any:
    """Validate the saved configuration (read-only, see the module docstring) and show the result:
    the integrity card (the request's target) and, out of band, the live controls card (its "Needs
    setup" marks follow the drivers' runtime binding errors)."""
    user = await guard(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    _check, _report, message, kind = await run_check(svc, req, user)
    live = live_controls_card(
        svc,
        can_operate=has_permission(user.role, Permission.CONTROLS_OPERATE),
        can_edit=True,
        oob=True,
    )
    return integrity_card(svc), live, toast_trigger(message, kind)


@router("/admin/live/{control_id}/resend", methods=["post"], name="admin_control_resend")
async def control_resend(req: Request, control_id: str) -> Response:
    user = await guard(req, Permission.CONTROLS_OPERATE)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    control = svc.controls.site.control(control_id or "")
    if control is None:
        return _toast("Unknown control.", "error", status_code=404)
    result = await svc.controls.resend(user_actor(user, req, conn_id="dashboard"), control.id)
    if result.ok and result.noop:
        return _toast(f"{control.label}: {result.error or 'already active'}; nothing was sent.", "info")
    if result.ok and result.error:  # sent, but not completely
        return _toast(f"{control.label}: sent again. {result.error}.", "warning")
    if result.ok:
        return _toast(f"{control.label}: sent again.", "success")
    return _toast(f"{control.label}: {result.error or 'could not be sent'}.", "error")
