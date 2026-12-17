"""The main wall-panel page and its POST actions (architecture §4.3, §9.5-9.6, §11.2).

- ``GET /panel/{slug}`` (``panel``): the panel credential for **this** slug (pairing cookie,
  allowlisted IP or ``open`` mode) or a signed-in user with ``panel.use``; anything else goes to
  ``/kiosk`` (which finds the device's own panel or shows ``/pair``). A valid pairing cookie is
  re-issued on every load, so its 400-day lifetime slides. Renders mockup A "Glass": scene tiles,
  volume card(s) with paired mute, status chips, clock and the gear that opens the PIN sheet (a
  signed-in user with ``panel.advanced`` skips it, on any device; a PIN elevation never does, so the
  next person at the wall always needs the PIN); the panel model goes into
  ``<script type="application/json" id="panel-model">`` for ``panel.js``.
- ``POST /panel/{slug}/pin`` (``panel_pin``): reads ``pin`` with ``await req.form()``; the shared
  ``auth.pin`` flow (per-holder throttle + site-wide floor, every attempt audited). Success starts an
  elevation bound to this panel **and this browser** (``as_elev``) → ``{"ok": true, "redirect": …}``;
  wrong → 401 ``{"ok": false, "message", "remaining"?, "retry_after"?}``; locked → 429
  ``{"ok": false, "retry_after"}`` with ``Retry-After``.
- ``POST /panel/{slug}/lock`` (``panel_lock``): ends this browser's elevation, expires ``as_elev``,
  tells that browser's sockets (``elevation {active: false}``), audits ``elevation_end`` with the
  holder, 303 → ``/panel/{slug}``. The advanced page also POSTs it before it idles back by itself.
  A new PIN entry ends the browser's previous elevation the same way (reason ``replaced``).
- ``POST /panel/{slug}/theme`` (``panel_theme``): an elevated browser of this panel or a user with
  ``config.edit``; form field ``mode`` (``theme.js``); ``ControlService.set_panel_theme`` stores it and
  pushes ``theme`` to the panel's sockets; audited; 204.

Page handlers are sync (FastHTML runs them in a threadpool, so the DB lookups never block the loop);
the POST handlers are async and use the ``*_async`` guards.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

import anyio
from fasthtml.common import Div, Script
from fasthtml.core import APIRouter as UIRouter
from fasthtml.core import HttpHeader
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from automation_server.audit import target_panel
from automation_server.auth.elevation import clear_elevation_cookie, hash_elev_id, set_elevation_cookie
from automation_server.auth.guards import (
    NO_STORE,
    client_ip,
    current_user,
    current_user_async,
    elevation_cookie,
    elevation_of,
    panel_cookie,
    panel_credential,
    panel_credential_async,
)
from automation_server.auth.panels import PanelCredential, set_panel_cookie
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.pin import attempt_pin_async
from automation_server.auth.sessions import UserSession
from automation_server.auth.throttle import pin_key, retry_after_header
from automation_server.core.model import (
    ActorType,
    ControlKind,
    Panel,
    PanelAuthMode,
    Section,
    Theme,
    is_valid_slug,
)
from automation_server.db.repo import SETTING_BOUNDS
from automation_server.services import Services, services
from automation_server.web.components.assets import static_url
from automation_server.web.components.controls import (
    ChannelStrip,
    EmptyPanel,
    OfflineBanner,
    PanelModel,
    PlacedControl,
    SceneTiles,
    SleepOverlay,
    VolumeCard,
    device_chips,
    offline_label,
    panel_device_ids,
    panel_model,
    placed_controls,
)
from automation_server.web.components.icons import SPRITE_URL
from automation_server.web.components.keypad import PinSheet, format_wait
from automation_server.web.components.layout import kiosk_page
from automation_server.web.pages.pair import oversized_form

__all__ = [
    "KIOSK_MODULES",
    "PanelAccess",
    "kiosk_assets",
    "panel_access",
    "panel_cookie_header",
    "panel_settings",
    "render_body_extras",
    "router",
]

router = UIRouter()

KIOSK_MODULES: Final[Mapping[str, str]] = {
    "live": "/static/js/live.js",
    "tiles": "/static/js/tiles.js",
    "keypad": "/static/js/keypad.js",
    "idle": "/static/js/idle.js",
    "guard": "/static/js/guard.js",
}
"""Modules ``panel.js`` imports dynamically, by their content-hashed URLs (from the panel model), so a
release never runs a stale cached submodule."""


# --------------------------------------------------------------------------- access
@dataclass(frozen=True, slots=True)
class PanelAccess:
    """How a request may use a panel: a device credential, a signed-in user (``panel.use``), or both."""

    credential: PanelCredential | None
    user: UserSession | None

    def describe(self) -> str:
        """For the advanced page's Panel tab."""
        who = (self.user.display_name or self.user.username) if self.user else None
        if self.credential is None:
            return f"Signed in as {who or 'unknown'}"
        device = {
            PanelAuthMode.PAIRING: "Paired kiosk",
            PanelAuthMode.ALLOWLIST: "Allowlisted address",
            PanelAuthMode.OPEN: "Open panel (no credential)",
        }[self.credential.mode]
        return f"{device} · signed in as {who}" if who else device


def panel_access(conn: HTTPConnection, slug: str) -> PanelAccess | None:
    """The panel credential for ``slug`` and/or a signed-in user with ``panel.use``; None when neither.

    The user is looked up even when the device holds a credential (a signed-in user with
    ``panel.advanced`` skips the PIN on any device, also in ``open`` mode). Sync (DB): call from sync
    handlers."""
    credential = panel_credential(conn, slug)
    user = current_user(conn)
    if user is not None and not has_permission(user.role, Permission.PANEL_USE):
        user = None
    if credential is None and user is None:
        return None
    return PanelAccess(credential, user)


def _not_found() -> Response:
    return Response("Not Found", status_code=404, media_type="text/plain", headers=NO_STORE)


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303, headers=dict(NO_STORE))


def panel_cookie_header(conn: HTTPConnection, credential: PanelCredential | None) -> HttpHeader | None:
    """Re-issue (slide) the pairing cookie the request just authenticated with."""
    if credential is None or credential.mode is not PanelAuthMode.PAIRING or credential.token_id is None:
        return None
    value = panel_cookie(conn)
    if not value:
        return None
    probe = Response()
    set_panel_cookie(probe, value, https=services(conn).settings.server.https)
    return HttpHeader("set-cookie", probe.headers["set-cookie"])


# --------------------------------------------------------------------------- shared page parts
def panel_settings(svc: Services, panel: Panel) -> dict[str, int]:
    """``dim_after_s`` / ``idle_return_s`` (site settings, optionally overridden in
    ``Panel.settings``) and the PIN length."""
    site = svc.repo.get_settings()
    values = {
        "dim_after_s": int(site.get("panel.dim_after_s", 120)),
        "idle_return_s": int(site.get("panel.idle_return_s", 300)),
        "pin_length": int(site.get("pin.length", 6)),
    }
    for key in ("dim_after_s", "idle_return_s"):
        raw = panel.settings.get(key)
        low, high = SETTING_BOUNDS[f"panel.{key}"]
        if isinstance(raw, int) and not isinstance(raw, bool) and low <= raw <= high:
            values[key] = raw
    return values


def kiosk_assets() -> dict[str, str]:
    return {name: static_url(path) for name, path in KIOSK_MODULES.items()}


def render_body_extras(model: Mapping[str, Any]) -> tuple[Any, ...]:
    """Overlays, the panel model and ``panel.js`` (appended after the kiosk shell)."""
    return (
        OfflineBanner(),
        SleepOverlay(),
        PanelModel(model),
        Script(type="module", src=static_url("/static/js/panel.js")),
    )


def _main_body(
    panel: Panel,
    items: list[PlacedControl],
    svc: Services,
    states: Mapping[str, Any],
    broken: Mapping[str, str],
) -> Any:
    site = svc.controls.site
    reapply = svc.controls.reapply_controls()
    scenes = []
    levels = []
    for item in items:
        control = item.control
        if control.kind is ControlKind.SCENE_GROUP:
            scenes.append(
                SceneTiles(
                    control,
                    states.get(control.id),
                    placement=item.placement,
                    label=item.label,
                    broken=control.id in broken,
                    unavailable_text=offline_label(site, control),
                    reapply=control.id in reapply,
                )
            )
        elif control.kind is ControlKind.LEVEL:
            levels.append(VolumeCard(item, states, broken=broken, site=site))
        else:
            levels.append(ChannelStrip(item, states, broken=broken, site=site))
    if not scenes and not levels:
        return EmptyPanel(panel.name)
    layout = "both" if scenes and levels else ("scenes" if scenes else "levels")
    return Div(
        Div(*scenes, cls="panel-scenes", data_count=str(len(scenes))) if scenes else "",
        Div(*levels, cls="panel-levels", data_count=str(len(levels))) if levels else "",
        cls="panel-body",
        data_layout=layout,
    )


def _control_ids(items: list[PlacedControl]) -> list[str]:
    ids: list[str] = []
    for item in items:
        ids.append(item.control.id)
        if item.mute is not None:
            ids.append(item.mute.id)
    return ids


# --------------------------------------------------------------------------- GET /panel/{slug}
@router("/panel/{slug}", methods=["get"], name="panel")
def panel_page(req: Request, slug: str) -> Any:
    svc = services(req)
    panel = svc.controls.site.panel(slug) if is_valid_slug(slug) else None
    if panel is None:
        # A wall panel lands here when it reloads after its panel was renamed or deleted: /kiosk finds
        # this device's panel or shows /pair, never a bare "Not Found" only a reboot would clear.
        return _redirect("/kiosk")
    access = panel_access(req, slug)
    if access is None:
        return _redirect("/kiosk")

    site = svc.controls.site
    items = placed_controls(site, panel, Section.MAIN)
    states = svc.controls.snapshot(_control_ids(items))
    health = svc.controls.health()
    broken = svc.controls.broken()
    device_ids = panel_device_ids(site, panel)
    chips = device_chips(site, health, device_ids)
    settings = panel_settings(svc, panel)

    elevated_here = (
        access.credential is not None and elevation_of(req, access.credential, touch=False) is not None
    )
    user_advanced = access.user is not None and has_permission(access.user.role, Permission.PANEL_ADVANCED)
    # Only a signed-in user skips the PIN. A PIN elevation still live on the main page (the advanced
    # page idled back, which also ends it) never lets the next person at the wall in without the PIN.
    skip_url = f"/panel/{slug}/advanced" if user_advanced else None
    model = panel_model(
        site=site,
        panel=panel,
        section=Section.MAIN,
        items=items,
        states=states,
        health=health,
        broken=broken,
        build=svc.build,
        now_ms=int(svc.clock.time() * 1000),
        dim_after_s=settings["dim_after_s"],
        idle_return_s=settings["idle_return_s"],
        pin_length=settings["pin_length"],
        elevation={"active": elevated_here or user_advanced, "expires_in": None},
        skip_pin=skip_url is not None,
        modules=kiosk_assets(),
        sprite=static_url(SPRITE_URL),
        reapply=svc.controls.reapply_controls(),
    )
    page = kiosk_page(
        panel.name,
        _main_body(panel, items, svc, states, broken),
        brand=svc.settings.brand,
        panel=panel,
        section=Section.MAIN,
        chips=chips,
        action="gear",
    )
    cookie = panel_cookie_header(req, access.credential)
    return (
        *page,
        PinSheet(length=settings["pin_length"], panel_slug=slug, panel_name=panel.name, skip_url=skip_url),
        *render_body_extras(model),
        HttpHeader("cache-control", "no-store"),
        *((cookie,) if cookie is not None else ()),
    )


# --------------------------------------------------------------------------- POST /panel/{slug}/pin
def _json(
    body: dict[str, Any], status_code: int = 200, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(body, status_code=status_code, headers={**NO_STORE, **(headers or {})})


@router("/panel/{slug}/pin", methods=["post"], name="panel_pin")
async def panel_pin(req: Request, slug: str) -> Any:
    if not is_valid_slug(slug):
        return _json({"ok": False, "message": "Unknown panel"}, 404)
    svc = services(req)
    if svc.controls.site.panel(slug) is None:
        return _json({"ok": False, "message": "Unknown panel"}, 404)
    credential = await panel_credential_async(req, slug)
    if credential is None:
        return _json({"ok": False, "message": "This device is not set up for this panel."}, 403)
    if (refused := oversized_form(req)) is not None:
        return refused
    form = await req.form()  # secrets are read explicitly (architecture §4.2 rule 5)
    pin = str(form.get("pin", ""))[:16]
    if not await anyio.to_thread.run_sync(svc.auth.pins.is_configured, credential.panel_id):
        return _json({"ok": False, "message": "No PIN has been set yet. Ask an administrator."}, 409)
    ip = client_ip(req)
    attempt = await attempt_pin_async(
        svc.auth.pins,
        svc.auth.pin_throttle,
        svc.auth.pin_failures,
        pin=pin,
        panel_id=credential.panel_id,
        holder=credential.holder,
        panel_slug=slug,
        ip=ip,
        audit=svc.audit,
    )
    if attempt.throttled:
        wait = math.ceil(attempt.retry_after)
        return _json(
            {
                "ok": False,
                "retry_after": wait,
                "message": f"Too many tries. Try again in {format_wait(wait)}.",
            },
            429,
            {"Retry-After": retry_after_header(attempt.retry_after)},
        )
    if not attempt.ok:
        body: dict[str, Any] = {"ok": False, "message": "Incorrect PIN"}
        headers: dict[str, str] = {}
        if attempt.retry_after > 0:
            body["retry_after"] = math.ceil(attempt.retry_after)
            headers["Retry-After"] = retry_after_header(attempt.retry_after)
        else:
            throttle = svc.auth.pin_throttle
            used = throttle.failures(pin_key(credential.panel_id, credential.holder))
            body["remaining"] = max(0, throttle.free + 1 - used)
        return _json(body, 401, headers)
    previous = elevation_cookie(req)
    if previous and svc.auth.elevations.end(previous):  # replaced: tell that elevation's sockets
        svc.hub.publish_elevation_end(hash_elev_id(previous))
        svc.audit.record(
            "elevation_end",
            actor_type=ActorType.PANEL,
            actor_id=credential.holder,
            target=target_panel(slug),
            detail={"reason": "replaced"},
            ip=ip,
        )
    elev_id = svc.auth.elevations.start(credential.panel_id, credential.holder)
    svc.audit.record(
        "elevation_start",
        actor_type=ActorType.PANEL,
        actor_id=credential.holder,
        target=target_panel(slug),
        detail={"panel_id": credential.panel_id},
        ip=ip,
    )
    response = _json({"ok": True, "redirect": f"/panel/{slug}/advanced"})
    set_elevation_cookie(response, elev_id, https=svc.settings.server.https)
    return response


# --------------------------------------------------------------------------- POST /panel/{slug}/lock
@router("/panel/{slug}/lock", methods=["post"], name="panel_lock")
async def panel_lock(req: Request, slug: str) -> Any:
    svc = services(req)
    known = is_valid_slug(slug) and svc.controls.site.panel(slug) is not None
    target = f"/panel/{slug}" if is_valid_slug(slug) else "/kiosk"
    elev_id = elevation_cookie(req)
    if elev_id and svc.auth.elevations.end(elev_id):
        svc.hub.publish_elevation_end(hash_elev_id(elev_id))
        credential = await panel_credential_async(req, slug) if known else None
        svc.audit.record(
            "elevation_end",
            actor_type=ActorType.PANEL,
            actor_id=credential.holder if credential is not None else None,
            target=target_panel(slug) if is_valid_slug(slug) else None,
            detail={"reason": "exit"},
            ip=client_ip(req),
        )
    response = _redirect(target)
    clear_elevation_cookie(response, https=svc.settings.server.https)
    return response


# --------------------------------------------------------------------------- POST /panel/{slug}/theme
@router("/panel/{slug}/theme", methods=["post"], name="panel_theme")
async def panel_theme(req: Request, slug: str) -> Any:
    if not is_valid_slug(slug):
        return _not_found()
    svc = services(req)
    if svc.controls.site.panel(slug) is None:
        return _not_found()
    if (refused := oversized_form(req)) is not None:
        return refused
    form = await req.form()
    try:
        mode = Theme(str(form.get("mode", "")))
    except ValueError:
        return Response("Unknown theme", status_code=400, media_type="text/plain", headers=NO_STORE)
    actor_type: ActorType | None = None
    actor_id: str | None = None
    credential = await panel_credential_async(req, slug)
    if credential is not None and elevation_of(req, credential, touch=True) is not None:
        actor_type, actor_id = ActorType.PANEL, credential.holder
    else:
        user = await current_user_async(req)
        if user is not None and has_permission(user.role, Permission.CONFIG_EDIT):
            actor_type, actor_id = ActorType.USER, user.username
    if actor_type is None:
        return Response("Forbidden", status_code=403, media_type="text/plain", headers=NO_STORE)
    if not await svc.controls.set_panel_theme(slug, mode):
        return _not_found()
    svc.audit.record(
        "config_changed",
        actor_type=actor_type,
        actor_id=actor_id,
        target=target_panel(slug),
        detail={"field": "theme", "value": mode.value},
        ip=client_ip(req),
    )
    return Response(status_code=204, headers=NO_STORE)
