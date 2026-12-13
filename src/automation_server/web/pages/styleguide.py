"""``GET /styleguide``: every shared component in every state, in light, dark and system, in the kiosk
("Glass") and admin ("Console") flavours, for design review.

Access: signed-in users with ``config.edit`` (``auth.guards.require_page_user``). The settings have no
development flag, so there is no anonymous access. The page renders inside the real admin shell (so
the shell itself is on show) and sends ``Cache-Control: no-store`` like other authenticated pages.

Each theme column forces its colour scheme on a subtree (``.scheme-light`` / ``.scheme-dark`` /
``.scheme-system``), so all three render side by side whatever the page theme is; the top-bar toggle
switches the page itself. Kiosk header previews are ``inert`` (their Exit form would really POST).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Final

from fasthtml.common import H2, H3, Button, Div, P, Section, Span
from fasthtml.core import APIRouter as UIRouter
from fasthtml.core import FtResponse, HttpHeader
from starlette.requests import Request
from starlette.responses import Response

from automation_server.auth.guards import NO_STORE, require_page_user
from automation_server.auth.permissions import Permission
from automation_server.core.mapping import x32_db_to_float
from automation_server.core.model import DisplayLaw, Panel, Theme
from automation_server.core.model import Section as PanelSection
from automation_server.drivers.base import Health
from automation_server.services import services
from automation_server.settings import BrandSettings
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.forms import (
    Checkbox,
    ErrorSummary,
    FormActions,
    NumberInput,
    PasswordInput,
    Select,
    SubmitButton,
    TextInput,
)
from automation_server.web.components.icons import Icon
from automation_server.web.components.layout import Chip, KioskChip, admin_page, error_page, kiosk_header
from automation_server.web.components.primitives import (
    Badge,
    Btn,
    Card,
    CodeChip,
    EmptyState,
    HealthPill,
    IconBtn,
    LivePill,
    LockChip,
    StatusPill,
)
from automation_server.web.components.slider import MuteButton, Readout, Slider
from automation_server.web.components.tables import Column, DataTable
from automation_server.web.components.toasts import ToastItem
from automation_server.web.components.toggles import Switch, ThemeToggle

__all__ = ["router"]

router = UIRouter()

SCHEMES: Final = (("light", "Light"), ("dark", "Dark"), ("system", "System"))
SWATCHES: Final = (
    "bg",
    "surface",
    "surface-2",
    "well",
    "border",
    "text",
    "text-muted",
    "accent",
    "accent-ink",
    "accent-soft",
    "ok",
    "warn",
    "danger",
    "danger-fill",
)
PREVIEW_PANEL: Final = Panel(slug="preview", name="Main Room")


def _db(value: float) -> float:
    return x32_db_to_float(value)


def _group(title: str, *content: Any) -> Any:
    return Div(H3(title), *content, cls="sg-col")


def _panes(build: Callable[[str], Sequence[Any]], *, kiosk: bool = False) -> Any:
    panes = []
    for scheme, label in SCHEMES:
        classes = f"sg-pane scheme-{scheme}" + (" surface-kiosk kiosk-backdrop" if kiosk else "")
        panes.append(
            Div(
                P(
                    Icon({"light": "sun", "dark": "moon", "system": "monitor"}[scheme]),
                    label,
                    cls="sg-pane-title",
                ),
                *build(scheme),
                cls=classes,
            )
        )
    return Div(*panes, cls="sg-themes sg-themes-wide" if kiosk else "sg-themes")


def _section(title: str, note: str, *content: Any) -> Any:
    return Section(H2(title), P(note, cls="sg-note"), *content, cls="sg-section")


# --------------------------------------------------------------------------- tokens
def _tokens(_: str) -> list[Any]:
    swatches = Div(*(Span(name, cls="sg-swatch", data_token=name) for name in SWATCHES), cls="sg-swatches")
    numerals = Div(
        Readout(_db(-6.0), DisplayLaw.X32_DB, size="lg", decorative=False),
        Readout(0.62, DisplayLaw.PERCENT, size="lg", decorative=False),
        Readout(0.0, DisplayLaw.X32_DB, size="lg", decorative=False),
        cls="sg-row",
    )
    return [swatches, numerals]


# --------------------------------------------------------------------------- admin flavour
def _live_row(
    prefix: str, key: str, label: str, value: float | None, display: DisplayLaw, **opts: Any
) -> Any:
    readout_id = f"{prefix}-ro-{key}"
    muted = bool(opts.get("muted"))
    mute = opts.pop("mute", True)
    return Div(
        Span(label, cls="sg-lc-label"),
        Slider(
            label=label, value=value, display=display, orientation="horizontal", readout_id=readout_id, **opts
        ),
        Readout(value, display, id=readout_id, size="sm", muted=muted),
        MuteButton(muted=muted, target=label, size="compact") if mute else Span(),
        cls="sg-lc-row is-muted" if muted else "sg-lc-row",
    )


def _scene_picker() -> Any:
    options = (("Full", True), ("Half Room", False), ("Presentation", False), ("Off", False))
    return Div(
        *(
            Button(
                Icon("check") if pressed else "",
                Span(name),
                type="button",
                cls="seg-btn",
                aria_pressed=str(pressed).lower(),
            )
            for name, pressed in options
        ),
        cls="seg seg-accent seg-block",
        role="group",
        aria_label="Lights scene",
    )


def _admin(theme: Theme) -> Callable[[str], list[Any]]:
    def build(p: str) -> list[Any]:
        return [
            _group(
                "Buttons",
                Div(
                    Btn("Run validation", icon="check-circle"),
                    Btn("Pair a kiosk", variant="primary", icon="key-round"),
                    Btn("Edit", variant="ghost", size="xs", icon="pencil"),
                    Btn("Delete", variant="danger", size="sm", icon="trash-2"),
                    Btn("Disabled", disabled=True),
                    IconBtn("refresh-cw", label="Refresh"),
                    cls="sg-row",
                ),
            ),
            _group(
                "Status pills (shape + word)",
                Div(
                    *(HealthPill(h) for h in Health),
                    StatusPill("Valid", tone="ok", icon="check"),
                    cls="sg-row",
                ),
            ),
            _group(
                "Badges, action codes, live",
                Div(
                    Badge(2),
                    Badge(1, tone="warn", icon="alert-triangle", label="1 device degraded"),
                    CodeChip("control_command"),
                    CodeChip("pin_ok", tone="good"),
                    CodeChip("pin_fail", tone="bad"),
                    LivePill(True),
                    LivePill(False),
                    cls="sg-row",
                ),
            ),
            _group(
                "Segmented controls",
                _scene_picker(),
                Div(ThemeToggle(theme, variant="labels"), ThemeToggle(theme), cls="sg-row"),
            ),
            _group(
                "Switches",
                Div(
                    Switch(
                        f"{p}-dim",
                        label="Dim panels at night",
                        checked=True,
                        id=f"{p}-sw-on",
                        show_state=True,
                    ),
                    Switch(f"{p}-open", label="Open mode", id=f"{p}-sw-off", show_state=True),
                    cls="sg-row",
                ),
            ),
            Card(
                _live_row(p, "volume", "Volume", _db(-6.0), DisplayLaw.X32_DB, control="room.volume"),
                _live_row(p, "lobby", "Lobby", _db(-12.0), DisplayLaw.X32_DB, cap=0.75),
                _live_row(p, "music", "Music", _db(-8.5), DisplayLaw.X32_DB, muted=True),
                _live_row(p, "bright", "Brightness", 0.8, DisplayLaw.PERCENT, mute=False),
                _live_row(p, "unknown", "Mics", None, DisplayLaw.X32_DB),
                title="Live controls",
                sub="Applied immediately · audited",
                actions=Btn("Edit", variant="ghost", size="xs", icon="sliders-horizontal"),
            ),
            Card(
                ErrorSummary([(f"{p}-f2", "Address must be host:port")], autofocus=False),
                Div(
                    TextInput(
                        f"{p}-name",
                        label="Name",
                        value="Audio console",
                        hint="Shown in admin only",
                        id=f"{p}-f1",
                    ),
                    TextInput(
                        f"{p}-addr",
                        label="Address",
                        value="192.0.2.10:99999",
                        error="Address must be host:port",
                        required=True,
                        id=f"{p}-f2",
                    ),
                    PasswordInput(f"{p}-pw", label="Password", id=f"{p}-f3", autocomplete="new-password"),
                    NumberInput(
                        f"{p}-idle", label="Return home after", value=300, min=5, unit="s", id=f"{p}-f4"
                    ),
                    Select(
                        f"{p}-mode",
                        label="Panel access",
                        options=[("pairing", "Pairing"), ("allowlist", "Allowlist"), ("open", "Open")],
                        value="pairing",
                        id=f"{p}-f5",
                    ),
                    Checkbox(f"{p}-cb", label="Re-send after restart", checked=True, id=f"{p}-f6"),
                    cls="form-grid",
                ),
                FormActions(Btn("Cancel", variant="ghost"), SubmitButton("Save", disabled=True)),
                title="Form fields",
            ),
            Card(
                DataTable(
                    ["Panel", Column("Address", mono=True), "Status", Column("Sockets", numeric=True)],
                    [
                        [
                            Div(Span("Main Room", cls="cell-main"), Span("Wall panel", cls="cell-sub")),
                            "192.0.2.31",
                            HealthPill(Health.ONLINE),
                            "2",
                        ],
                        [
                            Div(Span("Lobby", cls="cell-main"), Span("Spare tablet", cls="cell-sub")),
                            "192.0.2.44",
                            HealthPill(Health.OFFLINE),
                            "0",
                        ],
                    ],
                    caption="Connected panels",
                    caption_hidden=True,
                ),
                title="Connected panels",
                sub="1 of 2 online",
                flush=True,
            ),
            Card(
                EmptyState(
                    "No devices yet",
                    text="Add a device to start binding controls.",
                    icon="server",
                    actions=Btn("Add device", variant="primary", size="sm", icon="plus"),
                ),
                title="Empty state",
            ),
            _group(
                "Toasts",
                Div(
                    ToastItem("Settings saved", "success"),
                    ToastItem("Restarting the audio console driver", "info"),
                    ToastItem("3 PIN failures in the last hour", "warning"),
                    ToastItem("Lights offline: command not sent", "error"),
                    cls="toasts sg-toasts",
                ),
            ),
        ]

    return build


# --------------------------------------------------------------------------- kiosk flavour
def _kiosk(brand: BrandSettings, theme: Theme) -> Callable[[str], list[Any]]:
    chips = (Chip("Lights", Health.ONLINE, ("lights",)), Chip("Sound", Health.DEGRADED, ("audio",)))

    def build(p: str) -> list[Any]:
        volume_id, music_id = f"{p}-k-volume", f"{p}-k-music"
        return [
            Div(kiosk_header(brand=brand, panel=PREVIEW_PANEL, chips=chips), cls="sg-frame", inert=True),
            Div(
                kiosk_header(
                    brand=brand,
                    panel=PREVIEW_PANEL,
                    section=PanelSection.ADVANCED,
                    chips=chips,
                    action="exit",
                    expires_in=102,
                ),
                cls="sg-frame",
                inert=True,
            ),
            Div(
                Card(
                    Readout(_db(-6.0), DisplayLaw.X32_DB, id=volume_id, size="hero"),
                    Div(
                        Slider(
                            label="Volume",
                            value=_db(-6.0),
                            display=DisplayLaw.X32_DB,
                            cap=0.75,
                            readout_id=volume_id,
                            control="room.volume",
                        ),
                        cls="sg-slider-box",
                    ),
                    MuteButton(muted=False, target="Volume"),
                    title="Volume",
                    sub="Main stereo",
                    actions=LockChip("Max 0 dB"),
                    cls="sg-volume",
                ),
                Card(
                    Div(
                        Readout(_db(-8.5), DisplayLaw.X32_DB, id=music_id, size="lg", muted=True),
                        Span("Assumed", cls="assumed"),
                        cls="sg-row",
                    ),
                    Div(
                        Slider(
                            label="Music",
                            value=_db(-8.5),
                            display=DisplayLaw.X32_DB,
                            cap=0.875,
                            readout_id=music_id,
                            muted=True,
                            ticks=(10, 5, 0, -10, -20, -30, -60),
                        ),
                        cls="sg-slider-box",
                    ),
                    MuteButton(muted=True, target="Music"),
                    title="Music",
                    sub="Advanced cap +5 dB · muted",
                    cls="sg-volume",
                ),
                cls="sg-kiosk-body",
            ),
            _group(
                "Status chips",
                Div(*(_chip_sample(h) for h in Health), cls="sg-row"),
            ),
            _group(
                "Buttons",
                Div(
                    Btn("Re-send scene", icon="refresh-cw"),
                    Btn("Exit", variant="inverse", icon="log-out"),
                    IconBtn("settings", label="Advanced controls (PIN required)", size="lg"),
                    LockChip("Max 0 dB"),
                    cls="sg-row",
                ),
            ),
            _group(
                "Tabs and the panel theme",
                Div(
                    *(
                        Button(
                            Icon(icon),
                            Span(name),
                            type="button",
                            cls="seg-btn",
                            role="tab",
                            aria_selected=str(sel).lower(),
                        )
                        for icon, name, sel in (
                            ("lightbulb", "Lights", False),
                            ("sliders-horizontal", "Sound", True),
                            ("panels-top-left", "Panel", False),
                        )
                    ),
                    cls="seg seg-lg",
                    role="tablist",
                    aria_label="Advanced sections",
                ),
                ThemeToggle(theme, variant="kiosk"),
            ),
            _group(
                "Portrait slider and switch",
                Slider(
                    label="Brightness",
                    value=0.8,
                    display=DisplayLaw.PERCENT,
                    orientation="horizontal",
                    size="touch",
                    cap=0.9,
                ),
                Switch(f"{p}-k-sw", label="Return home when idle", checked=True, id=f"{p}-k-sw"),
            ),
            _group(
                "Sheet and banner",
                Div(
                    Div(
                        P(Icon("lock"), cls="muted"),
                        H2("Enter PIN", cls="sheet-title"),
                        P("Unlock advanced controls for Main Room", cls="sheet-sub"),
                        Div(Btn("Cancel"), cls="sheet-actions"),
                        cls="sheet",
                    ),
                    cls="sg-sheet-demo",
                ),
                Div(Icon("wifi-off"), Span("Reconnecting to control server…"), cls="banner sg-static"),
            ),
            _group(
                "Toasts",
                Div(
                    ToastItem("Lights set to Full", "success"),
                    ToastItem("Sound offline", "error"),
                    cls="toasts toasts-kiosk sg-toasts",
                ),
            ),
        ]

    return build


def _chip_sample(status: Health) -> Any:
    return KioskChip(Chip(status.value.capitalize(), status))


# --------------------------------------------------------------------------- route
@router("/styleguide", methods=["get"], name="styleguide")
def styleguide(req: Request) -> Any:
    user = require_page_user(req, Permission.CONFIG_EDIT)
    if isinstance(user, Response):
        if user.status_code != 403:
            return user  # no session: to sign-in
        page = error_page(
            "No access",
            "Your role can't open the style guide. Ask an admin if you need it.",
            brand=services(req).settings.brand,
            theme=resolved_theme(req),
            links=(("Go to the dashboard", "/admin"),),
            icon="lock",
        )
        return FtResponse(page, status_code=403, headers=dict(NO_STORE))
    svc = services(req)
    brand = svc.settings.brand
    theme = resolved_theme(req)
    content = Div(
        _section(
            "Tokens",
            "Every colour is a light-dark() pair; the brand accent drives the accent family. Readouts use "
            "tabular numerals and the server's display law.",
            _panes(_tokens),
        ),
        _section(
            "Admin (Console)",
            "Desktop density: 13-15 px text, 32-44 px targets, 12/9/7 px radii, card shadows in light "
            "mode only. Sliders here are live: drag, or focus and use the arrow keys.",
            _panes(_admin(theme)),
        ),
        _section(
            "Kiosk (Glass)",
            "Touch first: 56 px minimum targets, 18 px minimum labels, translucent surfaces that also "
            "read without blur. Faders move relative to the finger; a tap never changes the level.",
            _panes(_kiosk(brand, theme), kiosk=True),
        ),
        cls="sg",
    )
    page = admin_page(
        "Style guide",
        content,
        brand=brand,
        user=user,
        active="",
        theme=theme,
        summary="Shared components in light, dark and system themes",
        crumbs=(("Admin", "/admin"), ("Style guide", None)),
        uptime_seconds=svc.uptime(),
    )
    return (*page, HttpHeader("Cache-Control", "no-store"))
