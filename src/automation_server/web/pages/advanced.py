"""``GET /panel/{slug}/advanced``: the PIN-gated advanced page (architecture §9.5, §11.3).

Access: the panel credential (in ``open`` mode there is none to hold, the client IP is the holder)
**plus** a live elevation bound to *this browser* (``as_elev`` naming this panel and the request's
current holder), or a signed-in user with ``panel.advanced``. Anything else → 303 to ``/panel/{slug}``.
Each load touches the elevation (it counts as activity).

Mockup A "Glass": the kiosk header with ``· Advanced``, status chips, the countdown chip
("Returns in 1:42", elevations only) and Exit (POST ``/panel/{slug}/lock``) where the gear sits on the
main page; segmented tabs and device warnings at the right of the tab bar.

**Tabs come from the data** (:func:`advanced_tabs`): one per device group (``Device.group``, the same
labels as the header chips, in the same order) holding the advanced placements whose first command
device is in that group, then **Panel**. A control whose devices carry no group falls back to "Sound"
(channel-strip controls) or "Lights". In the first deployment this gives **Lights** (scene tiles with
Re-send = ``force_select``, brightness-type faders), **Sound** (channel strips: icon, name, target
caption, readout, "Assumed" marker, fader, paired mute) and **Panel**. Inside a tab each control keeps
its own form: scene tiles and level cards, channel strips for dB faders and mutes (both stacked when a
group has both, e.g. an X32 scene recall in "Sound"). The first tab holding a channel strip opens first.

**Panel** tab: the kiosk theme toggle, this panel's connection, device health, **Re-sync devices**
(``POST /panel/{slug}/resync``: the server reads every watched point of this panel's devices again, so
state that drifted without a report heals; the results arrive as ordinary ``state`` pushes) and Reload
panel.

``POST /panel/{slug}/resync`` (``panel_resync``): an elevated browser of this panel or a signed-in user
with ``panel.advanced``; ``ControlService.resync_devices`` skips devices that are down or cannot read
and re-reads each device at most every ``RESYNC_COOLDOWN_S`` (429 + ``Retry-After`` when every one
was just re-read); audited as ``panel_resync``. Answers JSON ``{"ok", "devices", "message"}``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from fasthtml.common import H2, Button, Dd, Div, Dl, Dt, P, Section, Span
from fasthtml.core import APIRouter as UIRouter
from fasthtml.core import HttpHeader
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, RedirectResponse

from automation_server.audit import target_panel
from automation_server.auth.guards import (
    NO_STORE,
    client_ip,
    current_user,
    current_user_async,
    elevation_cookie,
    elevation_of,
    panel_credential,
    panel_credential_async,
)
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.throttle import retry_after_header
from automation_server.core.model import (
    ActorType,
    ControlKind,
    Panel,
    SiteConfig,
    is_valid_slug,
)
from automation_server.core.model import (
    Section as PanelSection,
)
from automation_server.drivers.base import DeviceHealth, Health
from automation_server.services import Services, services
from automation_server.web.components.assets import static_url
from automation_server.web.components.controls import (
    ChannelStrip,
    EmptyPanel,
    LevelCard,
    PlacedControl,
    SceneTiles,
    command_peers,
    control_group,
    device_chips,
    group_icon,
    is_sound,
    offline_label,
    panel_device_ids,
    panel_model,
    placed_controls,
    takes_commands,
)
from automation_server.web.components.icons import SPRITE_URL, Icon
from automation_server.web.components.layout import kiosk_page
from automation_server.web.components.primitives import health_presentation
from automation_server.web.components.toggles import ThemeToggle
from automation_server.web.pages.panel import (
    PanelAccess,
    kiosk_assets,
    panel_cookie_header,
    panel_settings,
    render_body_extras,
)

__all__ = [
    "FEEDBACK_OFFLINE_WARNING",
    "PANEL_TAB",
    "AdvancedTab",
    "advanced_tabs",
    "commands_go_out",
    "device_warning",
    "router",
]

router = UIRouter()


@dataclass(frozen=True, slots=True)
class AdvancedTab:
    """One tab of the advanced page."""

    key: str
    """DOM-safe and unique (``tab-<key>``, ``tp-<key>``; ``panel.js`` remembers it per browser tab)."""
    label: str
    icon: str
    items: tuple[PlacedControl, ...] = ()


PANEL_TAB: Final = AdvancedTab("panel", "Panel", "tablet")
"""Always last: theme, this panel, devices."""

NOTHING_TO_RESYNC: Final = (
    "Nothing to re-sync: this panel's devices are offline or cannot report their state."
)

FALLBACK_GROUPS: Final = ("Sound", "Lights")
"""Tab of a control none of whose command devices has a group: ``(strip controls, the rest)``."""


def _tab_key(label: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "group"
    key, n = base, 2
    while key in taken:
        key, n = f"{base}-{n}", n + 1
    taken.add(key)
    return key


def advanced_tabs(site: SiteConfig, items: Sequence[PlacedControl]) -> list[AdvancedTab]:
    """The control tabs (without Panel), from the data: one per device group of the placed controls
    (:func:`~automation_server.web.components.controls.control_group`), ordered like the header chips
    (site device order); groups only the fallback produced come after, in first-appearance order."""
    buckets: dict[str, list[PlacedControl]] = {}
    for item in items:
        group = control_group(site, item.control)
        if group is None:
            group = FALLBACK_GROUPS[0] if is_sound(item) else FALLBACK_GROUPS[1]
        buckets.setdefault(group, []).append(item)
    device_order = list(dict.fromkeys(d.group for d in site.devices if d.group))
    first_seen = list(buckets)
    ranked = sorted(
        buckets,
        key=lambda g: (0, device_order.index(g)) if g in device_order else (1, first_seen.index(g)),
    )
    taken = {PANEL_TAB.key}
    return [
        AdvancedTab(_tab_key(group, taken), group, group_icon(group), tuple(buckets[group]))
        for group in ranked
    ]


_WARNINGS: Final[Mapping[Health, str]] = {
    Health.DEGRADED: "{name}: limited — changes may not be confirmed",
    Health.OFFLINE: "{name} is offline",
    Health.ERROR: "{name} needs attention",
    Health.UNKNOWN: "{name}: connecting…",
}
"""Device warning wording (``panel.js`` uses the same table)."""
FEEDBACK_OFFLINE_WARNING: Final = (
    "{name} is offline — commands still go out, but the state shown can't be confirmed"
)
"""A device that only reads state back (e.g. a QLC+ web API read-back) is offline while a device
carrying the commands of what it reads still takes them (``controls.command_peers``): "is offline"
alone would overstate it (``panel.js`` mirrors it)."""


def device_warning(name: str, status: Health, *, commands_go_out: bool = False) -> str | None:
    """The tab-bar warning for a device, or None when it is fine (online or disabled).

    ``commands_go_out``: the device sends no command itself and a command device for the controls it
    reads still takes commands (:func:`commands_go_out`), so its being offline only loses the
    read-back."""
    if commands_go_out and status is Health.OFFLINE:
        return FEEDBACK_OFFLINE_WARNING.format(name=name)
    template = _WARNINGS.get(status)
    return template.format(name=name) if template else None


def commands_go_out(
    site: SiteConfig, device_ids: Sequence[str], health: Mapping[str, DeviceHealth]
) -> frozenset[str]:
    """The feedback-only devices of ``device_ids`` that have a command peer (``controls.command_peers``)
    that is enabled and currently takes commands (online, degraded or still connecting)."""
    return frozenset(
        device
        for device, peers in command_peers(site, device_ids).items()
        if any(takes_commands(site, peer, health) for peer in peers)
    )


@dataclass(frozen=True, slots=True)
class _Advanced:
    access: PanelAccess
    via: str
    """``pin`` (an elevation of this browser) or ``user`` (a signed-in user with panel.advanced)."""
    expires_in: int | None


def _advanced_access(conn: HTTPConnection, slug: str) -> _Advanced | None:
    """Sync (DB): see the module docstring. The signed-in user is looked up even when the device holds
    a credential, so ``panel.advanced`` works on paired, allowlisted and ``open`` devices alike."""
    credential = panel_credential(conn, slug)
    user = current_user(conn)
    if user is not None and not has_permission(user.role, Permission.PANEL_USE):
        user = None
    if credential is not None and elevation_of(conn, credential, touch=True) is not None:
        left = services(conn).auth.elevations.expires_in(elevation_cookie(conn))
        return _Advanced(PanelAccess(credential, user), "pin", max(0, int(left or 0)))
    if user is not None and has_permission(user.role, Permission.PANEL_ADVANCED):
        return _Advanced(PanelAccess(credential, user), "user", None)
    return None


# --------------------------------------------------------------------------- tab contents
def _lights_tab(
    site: SiteConfig,
    items: Sequence[PlacedControl],
    states: Mapping[str, Any],
    broken: Mapping[str, str],
    reapply: Collection[str] = (),
) -> Any:
    scenes, levels = [], []
    for item in items:
        if item.control.kind is ControlKind.SCENE_GROUP:
            scenes.append(
                SceneTiles(
                    item.control,
                    states.get(item.control.id),
                    placement=item.placement,
                    label=item.label,
                    broken=item.control.id in broken,
                    unavailable_text=offline_label(site, item.control),
                    resend=True,
                    reapply=item.control.id in reapply,
                )
            )
        else:
            levels.append(LevelCard(item, states, broken=broken, site=site))
    return Div(
        Div(*scenes, cls="adv-scenes") if scenes else "",
        Div(*levels, cls="adv-levels", data_count=str(len(levels))) if levels else "",
        cls="adv-lights",
        data_layout="both" if scenes and levels else ("scenes" if scenes else "levels"),
    )


def _sound_tab(
    site: SiteConfig, items: Sequence[PlacedControl], states: Mapping[str, Any], broken: Mapping[str, str]
) -> Any:
    return Div(
        *(ChannelStrip(item, states, broken=broken, site=site) for item in items),
        cls="strips",
        data_count=str(len(items)),
    )


def _control_tab(
    site: SiteConfig,
    items: Sequence[PlacedControl],
    states: Mapping[str, Any],
    broken: Mapping[str, str],
    reapply: Collection[str] = (),
) -> Any:
    """A group's controls, each in its own form: scene tiles and level cards, then channel strips."""
    strips = [i for i in items if is_sound(i)]
    others = [i for i in items if not is_sound(i)]
    if not others:
        return _sound_tab(site, strips, states, broken)
    if not strips:
        return _lights_tab(site, others, states, broken, reapply)
    return Div(
        _lights_tab(site, others, states, broken, reapply),
        _sound_tab(site, strips, states, broken),
        cls="adv-mixed",
    )


def _device_rows(site: SiteConfig, device_ids: Sequence[str], health: Mapping[str, DeviceHealth]) -> Any:
    rows = []
    for device_id in device_ids:
        device = site.device(device_id)
        if device is None:
            continue
        status = health.get(device_id, DeviceHealth(Health.UNKNOWN)).status
        shown = health_presentation(status)
        icon = group_icon(device.group, fallback="server")
        rows.append(
            Div(
                Span(Icon(icon), cls="dev-icon", aria_hidden="true"),
                Div(
                    Span(device.name, cls="dev-name"),
                    Span(device.group or "Device", " · ", Span(device.driver, cls="mono"), cls="dev-sub"),
                    cls="dev-text",
                ),
                Span(
                    Icon(shown.icon),
                    Span(shown.word, cls="chip-state"),
                    cls="chip chip-sm",
                    data_status=status.value,
                    data_device_chip=device_id,
                ),
                cls="dev-row",
            )
        )
    return Div(*rows, cls="dev-rows") if rows else P("No devices are used by this panel.", cls="muted")


def _panel_tab(
    req: Request,
    svc: Services,
    panel: Panel,
    access: PanelAccess,
    device_ids: Sequence[str],
    health: Mapping[str, DeviceHealth],
    *,
    can_theme: bool,
) -> Any:
    site = svc.controls.site
    facts = (
        ("Name", panel.name),
        ("Access", access.describe()),
        ("Address", client_ip(req) or "Unknown"),
        ("Connection", Span("Connecting…", data_conn_text=True)),
        ("Build", Span(svc.build, cls="mono")),
    )
    toggle = ThemeToggle(panel.theme, target="panel", panel_slug=panel.slug, label="Panel theme")
    if not can_theme:  # POST /panel/{slug}/theme would refuse: say so instead of failing on tap
        toggle.attrs["aria-disabled"] = "true"
    return Div(
        Section(
            H2("Theme", cls="card-title", id="h-theme"),
            P(
                "Applies to this wall panel only."
                if can_theme
                else "Only an administrator can change this panel's theme.",
                cls="ptab-hint",
            ),
            toggle,
            H2("This panel", cls="card-title ptab-sub"),
            Dl(*(part for key, value in facts for part in (Dt(key), Dd(value))), cls="kv"),
            cls="card ptab-card",
            aria_labelledby="h-theme",
        ),
        Section(
            H2("Devices", cls="card-title", id="h-devices"),
            _device_rows(site, device_ids, health),
            Div(
                Button(
                    Icon("refresh-cw"),
                    Span("Re-sync devices"),
                    type="button",
                    cls="btn",
                    data_action="resync",
                    title="Ask the devices for their current state again",
                    disabled=not device_ids,
                ),
                Button(
                    Icon("rotate-ccw"), Span("Reload panel"), type="button", cls="btn", data_action="reload"
                ),
                cls="ptab-actions",
            ),
            cls="card ptab-card",
            aria_labelledby="h-devices",
        ),
        cls="adv-panel-tab",
    )


def _warnings(site: SiteConfig, device_ids: Sequence[str], health: Mapping[str, DeviceHealth]) -> Any:
    items = []
    still_sent = commands_go_out(site, device_ids, health)
    for device_id in device_ids:
        device = site.device(device_id)
        if device is None:
            continue
        status = health.get(device_id, DeviceHealth(Health.UNKNOWN)).status
        text = device_warning(device.name, status, commands_go_out=device_id in still_sent)
        if text:
            items.append(
                Span(
                    Icon(health_presentation(status).icon),
                    Span(text),
                    cls="adv-warning",
                    data_status=status.value,
                    data_device=device_id,
                )
            )
    return Div(*items, cls="adv-warnings", data_device_warnings=True, aria_live="polite")


def _tabs(tabs: Sequence[AdvancedTab], selected: str) -> Any:
    buttons = []
    for tab in tabs:
        key, label, icon = tab.key, tab.label, tab.icon
        on = key == selected
        buttons.append(
            Button(
                Icon(icon),
                Span(label),
                type="button",
                role="tab",
                cls="seg-btn",
                id=f"tab-{key}",
                aria_controls=f"tp-{key}",
                aria_selected="true" if on else "false",
                tabindex="0" if on else "-1",
                data_tab=key,
            )
        )
    return Div(
        *buttons, cls="seg seg-lg adv-tabs", role="tablist", aria_label="Advanced sections", data_tabs=True
    )


# --------------------------------------------------------------------------- GET /panel/{slug}/advanced
@router("/panel/{slug}/advanced", methods=["get"], name="panel_advanced")
def advanced_page(req: Request, slug: str) -> Any:
    svc = services(req)
    panel = svc.controls.site.panel(slug) if is_valid_slug(slug) else None
    if panel is None:  # renamed or deleted under an open page: /kiosk finds this device's panel
        return RedirectResponse("/kiosk", status_code=303, headers=dict(NO_STORE))
    granted = _advanced_access(req, slug)
    if granted is None:
        return RedirectResponse(f"/panel/{slug}", status_code=303, headers=dict(NO_STORE))

    site = svc.controls.site
    items = placed_controls(site, panel, PanelSection.ADVANCED)
    ids = [i.control.id for i in items] + [i.mute.id for i in items if i.mute is not None]
    states = svc.controls.snapshot(ids)
    health = svc.controls.health()
    broken = svc.controls.broken()
    reapply = svc.controls.reapply_controls()
    device_ids = panel_device_ids(site, panel)
    settings = panel_settings(svc, panel)

    control_tabs = advanced_tabs(site, items)
    tabs = [*control_tabs, PANEL_TAB]
    # the first tab with a channel strip opens first (typically "Sound"), else the first tab
    selected = next(
        (t.key for t in control_tabs if any(is_sound(i) for i in t.items)),
        tabs[0].key,
    )
    viewer = granted.access.user
    can_theme = granted.via == "pin" or (
        viewer is not None and has_permission(viewer.role, Permission.CONFIG_EDIT)
    )

    def tab_body(tab: AdvancedTab) -> Any:
        if tab is PANEL_TAB:
            return _panel_tab(req, svc, panel, granted.access, device_ids, health, can_theme=can_theme)
        return _control_tab(site, tab.items, states, broken, reapply)

    body = Div(
        Div(_tabs(tabs, selected), _warnings(site, device_ids, health), cls="adv-bar"),
        *(
            Div(
                tab_body(tab),
                cls="adv-panel",
                role="tabpanel",
                id=f"tp-{tab.key}",
                aria_labelledby=f"tab-{tab.key}",
                hidden=tab.key != selected,
                data_tabpanel=tab.key,
            )
            for tab in tabs
        ),
        "" if items else EmptyPanel(panel.name),
        cls="adv-body",
    )
    model = panel_model(
        site=site,
        panel=panel,
        section=PanelSection.ADVANCED,
        items=items,
        states=states,
        health=health,
        broken=broken,
        build=svc.build,
        now_ms=int(svc.clock.time() * 1000),
        dim_after_s=settings["dim_after_s"],
        idle_return_s=settings["idle_return_s"],
        pin_length=settings["pin_length"],
        elevation={"active": True, "expires_in": granted.expires_in, "via": granted.via},
        skip_pin=True,
        modules=kiosk_assets(),
        sprite=static_url(SPRITE_URL),
        reapply=reapply,
    )
    page = kiosk_page(
        f"{panel.name} · Advanced",
        body,
        brand=svc.settings.brand,
        panel=panel,
        section=PanelSection.ADVANCED,
        chips=device_chips(site, health, device_ids),
        action="exit",
        expires_in=granted.expires_in,
        footer=False,
    )
    cookie = panel_cookie_header(req, granted.access.credential)  # slides on every panel page load
    return (
        *page,
        *render_body_extras(model),
        HttpHeader("cache-control", "no-store"),
        *((cookie,) if cookie is not None else ()),
    )


# --------------------------------------------------------------------------- POST /panel/{slug}/resync
def _json(
    body: dict[str, Any], status_code: int = 200, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(body, status_code=status_code, headers={**NO_STORE, **(headers or {})})


async def _advanced_actor(req: Request, slug: str) -> tuple[ActorType, str | None] | None:
    """Who may act on the advanced page: an elevated browser of this panel (touches the elevation) or
    a signed-in user with ``panel.advanced``; None for anyone else."""
    credential = await panel_credential_async(req, slug)
    if credential is not None and elevation_of(req, credential, touch=True) is not None:
        return ActorType.PANEL, credential.holder
    user = await current_user_async(req)
    if user is not None and has_permission(user.role, Permission.PANEL_ADVANCED):
        return ActorType.USER, user.username
    return None


@router("/panel/{slug}/resync", methods=["post"], name="panel_resync")
async def panel_resync(req: Request, slug: str) -> Any:
    if not is_valid_slug(slug):
        return _json({"ok": False, "message": "Unknown panel"}, 404)
    svc = services(req)
    site = svc.controls.site
    panel = site.panel(slug)
    if panel is None:
        return _json({"ok": False, "message": "Unknown panel"}, 404)
    actor = await _advanced_actor(req, slug)
    if actor is None:
        return _json({"ok": False, "message": "Unlock the advanced page first."}, 403)
    result = svc.controls.resync_devices(panel_device_ids(site, panel))
    if result.retry_after > 0:
        wait = math.ceil(result.retry_after)
        return _json(
            {
                "ok": False,
                "devices": [],
                "retry_after": wait,
                "message": f"Just re-synced. Try again in {wait} s.",
            },
            429,
            {"Retry-After": retry_after_header(result.retry_after)},
        )
    if not result.devices:
        return _json({"ok": False, "devices": [], "message": NOTHING_TO_RESYNC})
    actor_type, actor_id = actor
    svc.audit.record(
        "panel_resync",
        actor_type=actor_type,
        actor_id=actor_id,
        target=target_panel(slug),
        detail={"devices": list(result.devices), "points": result.points},
        ip=client_ip(req),
    )
    count = len(result.devices)
    device = site.device(result.devices[0])
    what = device.name if count == 1 and device is not None else f"{count} devices"
    return _json({"ok": True, "devices": list(result.devices), "message": f"Re-syncing {what}…"})
