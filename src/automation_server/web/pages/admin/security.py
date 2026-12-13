"""``/admin/security``: PIN, panel access, sessions, elevations, lockouts (permission ``security.manage``).

Architecture §9.2, §9.5, §9.6, §9.8, §11.5.

- **Site PIN** set / rotate together with its length (``PinService.set_pin`` with ``pin.length``, 4-8
  digits: kiosk PIN pads submit at that length, so length and PIN change in one step and kiosks reload;
  only the peppered Argon2 hash is stored; never displayed; typed twice; trivially guessable PINs such
  as ``111111`` or ``123456`` are refused). Rotating ends every elevation that the site PIN granted
  (panels without their own override) and pushes ``elevation {active: false}`` to their sockets;
  audited ``pin_changed``.
- **Panel access**: the site default ``panel.auth_mode`` (``pairing`` / ``allowlist`` / ``open``).
  Choosing ``open`` asks for a second, explicit confirmation first. On a change, the panels that follow
  the default lose their elevations, and their sockets are closed (1012) so every kiosk re-authorizes
  under the new mode — a client that ignored a ``reload`` would otherwise keep a socket the new mode
  no longer allows (architecture §4.2 rule 8); a change *to* ``open`` only asks them to reload.
  **PIN elevation** timeouts (shared with Admin → Settings: ``_system.site_settings``).
- **Live state**: active sessions of every user (sign out one; signing out your own session sends you
  to the sign-in page), active elevations (end one), outstanding pairing codes (cancel; codes are
  only stored hashed, so they are never shown), current lockouts of the sign-in, PIN and pairing
  throttles (clear one), the site-wide PIN failure count of the last hour with its alert and floor,
  accounts locked by the hard cap, and the read-only ``security.admin_cidrs`` from ``config.toml``.

Every change is audited (``pin_changed``, ``config_changed``, ``session_revoked``, ``elevation_end``,
``pairing_code_cancelled``, ``lockout_cleared``). Each action answers with the card it changed plus the
summary tiles (an out-of-band swap). Nothing on the page polls: a polling page would keep an
unattended admin session alive forever, so the live cards have a Refresh button instead.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

import anyio
from fasthtml.common import A, Code, Div, Form, Input, Label, Li, P, Span, Strong, Ul
from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request
from starlette.responses import Response

from automation_server.audit import target_panel
from automation_server.auth.guards import LOGIN_PATH, NO_STORE, client_ip
from automation_server.auth.permissions import Permission
from automation_server.auth.pin import SITE_ALERT_PER_HOUR, pin_problem, site_alert_active
from automation_server.auth.sessions import UserSession
from automation_server.core.model import PanelAuthMode
from automation_server.db.repo import SETTING_BOUNDS, PanelRecord, PinRecord, SessionRecord, UserRecord
from automation_server.services import Services, services
from automation_server.web.components.format import user_agent_label
from automation_server.web.components.forms import FormActions, PasswordInput, Select
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Badge, Btn, Card, EmptyState, StatusPill
from automation_server.web.components.tables import Column, DataTable
from automation_server.web.pages.admin._common import cancel_pairing_codes
from automation_server.web.pages.admin._system import elevations as elev
from automation_server.web.pages.admin._system import site_settings
from automation_server.web.pages.admin._system.common import (
    When,
    ago,
    audit,
    guard,
    guard_async,
    hx_done,
    hx_refuse,
    login_key_owner,
    plural,
    shell,
    span_text,
)
from automation_server.web.pages.admin._system.ui import Callout, RefreshButton, StatTile, confirm

__all__ = ["router"]

router = UIRouter()

PAGE: Final = "/admin/security"
CARDS: Final = ("access", "lockouts", "sessions", "elevations", "pairing")
HANDLE_RE: Final = re.compile(r"^[0-9a-f]{20}$")
SLUG_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MODES: Final = (
    (
        PanelAuthMode.PAIRING,
        "Pairing",
        "link",
        "Recommended. Each kiosk is paired once with a 6-digit code from Panels → (the panel) → "
        "Pair a kiosk.",
    ),
    (
        PanelAuthMode.ALLOWLIST,
        "Allowlist",
        "wifi",
        "Kiosks are recognised by IP address. Needs DHCP reservations; for read-only kiosk profiles.",
    ),
    (
        PanelAuthMode.OPEN,
        "Open",
        "lock-open",
        "No credential: anyone on the network can use the main page. The advanced page still needs the PIN.",
    ),
)


# --------------------------------------------------------------------------- model
def session_handle(sid_hash: str) -> str:
    """The opaque id the page uses for one session (never the stored hash itself)."""
    return hashlib.sha256(f"session:{sid_hash}".encode()).hexdigest()[:20]


@dataclass(frozen=True, slots=True)
class SessionView:
    handle: str
    record: SessionRecord = field(repr=False)
    user: UserRecord | None
    current: bool


@dataclass(frozen=True, slots=True)
class LockoutView:
    throttle: str
    """``login`` / ``pin`` / ``pair`` (which :class:`Throttle` the key lives in)."""
    key: str
    kind: str
    what: str
    remaining_s: float


@dataclass(frozen=True, slots=True)
class CodeView:
    panel_slug: str
    panel_name: str
    created_by: str | None
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class SecurityModel:
    now: datetime
    pin: PinRecord | None
    pin_length: int
    settings: Mapping[str, Any]
    panels: tuple[PanelRecord, ...]
    sessions: tuple[SessionView, ...]
    elevations: tuple[elev.ElevationView, ...]
    codes: tuple[CodeView, ...]
    lockouts: tuple[LockoutView, ...]
    locked_users: tuple[UserRecord, ...]
    pin_failures: int
    pin_alert: bool
    pin_floor_s: float
    pairing_failures: int
    admin_cidrs: tuple[str, ...]
    client_ip: str | None
    session_idle_s: float

    @property
    def site_mode(self) -> PanelAuthMode:
        return PanelAuthMode(self.settings["panel.auth_mode"])

    def panel_name(self, panel_id: int) -> str:
        return next((p.name for p in self.panels if p.id == panel_id), f"panel {panel_id}")


def _holder_text(holder: str) -> str:
    kind, _, value = holder.partition(":")
    if kind == "token":
        return f"kiosk {value[:8]}"
    return f"address {value}" if kind == "ip" else holder


def _lockouts(svc: Services, panels: Mapping[int, str], usernames: set[str]) -> list[LockoutView]:
    out: list[LockoutView] = []
    for key, left in svc.auth.login_throttle.lockouts().items():
        owner = login_key_owner(key, usernames)
        if owner is not None:
            name, addr = owner
            if addr and addr.startswith("device:"):
                what = f"user {name} on a remembered device"
            else:
                what = f"user {name}" + (f" from {addr}" if addr else "")
        else:
            what = f"address {key.partition(':')[2]}"
        out.append(LockoutView("login", key, "Sign-in", what, left))
    for key, left in svc.auth.pin_throttle.lockouts().items():
        _, panel_id, holder = key.split(":", 2) if key.count(":") >= 2 else ("", "", key)
        name = panels.get(int(panel_id), f"panel {panel_id}") if panel_id.isdigit() else "panel"
        out.append(LockoutView("pin", key, "PIN", f"{name} · {_holder_text(holder)}", left))
    for key, left in svc.auth.pair_throttle.lockouts().items():
        what = "every kiosk" if key == "pair:global" else f"address {key.removeprefix('pair:ip:')}"
        out.append(LockoutView("pair", key, "Pairing", what, left))
    out.sort(key=lambda v: -v.remaining_s)
    return out


def load_model(svc: Services, me: UserSession, ip: str | None) -> SecurityModel:
    """Everything the page shows (sync: DB)."""
    repo = svc.repo
    now = svc.clock.now()
    users = {u.id: u for u in repo.list_users()}
    panels = tuple(repo.list_panel_records())
    panel_names = {p.id: p.name for p in panels}
    panel_slugs = {p.id: p.slug for p in panels}
    idle = svc.auth.sessions.idle
    sessions = tuple(
        SessionView(session_handle(s.sid_hash), s, users.get(s.user_id), s.sid_hash == me.sid_hash)
        for s in repo.list_sessions()
        if s.expires_at > now and now - s.last_seen_at < idle
    )
    codes = tuple(
        CodeView(
            panel_slugs.get(c.panel_id, ""),
            panel_names.get(c.panel_id, f"panel {c.panel_id}"),
            users[c.created_by].username if c.created_by in users else None,
            c.expires_at,
        )
        for c in repo.list_pairing_codes(outstanding_only=True)
    )
    hard = svc.settings.security.hard_disable_after
    return SecurityModel(
        now=now,
        pin=repo.get_site_pin(),
        pin_length=svc.auth.pins.configured_length(),
        settings=repo.get_settings(),
        panels=panels,
        sessions=sessions,
        elevations=tuple(elev.snapshot(svc.auth.elevations)),
        codes=codes,
        lockouts=tuple(_lockouts(svc, panel_names, {u.username.casefold() for u in users.values()})),
        locked_users=tuple(u for u in users.values() if not u.active and u.consecutive_failures >= hard),
        pin_failures=svc.auth.pin_failures.count(),
        pin_alert=site_alert_active(svc.auth.pin_failures),
        pin_floor_s=svc.auth.pin_throttle.floor_remaining(),
        pairing_failures=svc.auth.panels.pairing_failures,
        admin_cidrs=tuple(svc.settings.security.admin_cidrs),
        client_ip=ip,
        session_idle_s=idle.total_seconds(),
    )


async def _model(req: Request, me: UserSession) -> SecurityModel:
    return await anyio.to_thread.run_sync(load_model, services(req), me, client_ip(req))


# --------------------------------------------------------------------------- formatting
# --------------------------------------------------------------------------- summary tiles
def StatsStrip(model: SecurityModel, *, oob: bool = False) -> Any:
    pin_tile = (
        StatTile(
            "Site PIN",
            "Set",
            sub=f"Changed {ago(model.pin.rotated_at or model.pin.created_at, model.now)}",
            icon="key-round",
            tone="ok",
        )
        if model.pin
        else StatTile("Site PIN", "Not set", sub="Panels can't be unlocked", icon="key-round", tone="warn")
    )
    mode = model.site_mode
    lockouts = len(model.lockouts) + len(model.locked_users)
    failures_tone = "danger" if model.pin_alert else ("warn" if model.pin_failures else None)
    return Div(
        pin_tile,
        StatTile(
            "Panel access",
            mode.value.capitalize(),
            sub="Site default" if mode is not PanelAuthMode.OPEN else "Anyone on the network",
            icon="tablet",
            tone="danger" if mode is PanelAuthMode.OPEN else None,
        ),
        StatTile(
            "Sessions",
            str(len(model.sessions)),
            sub=f"{len(model.elevations)} panel elevation{'s' if len(model.elevations) != 1 else ''}",
            icon="monitor",
        ),
        StatTile(
            "Lockouts",
            str(lockouts),
            sub=f"{plural(len(model.locked_users), 'account')} locked · {len(model.lockouts)} throttled"
            if model.locked_users
            else "Sign-in, PIN and pairing",
            icon="lock",
            tone="warn" if lockouts else None,
        ),
        StatTile(
            "PIN failures",
            str(model.pin_failures),
            sub="Last hour" + (" · alert" if model.pin_alert else ""),
            icon="alert-triangle" if model.pin_alert else "shield",
            tone=failures_tone,
        ),
        id="security-stats",
        cls="sys-stats",
        hx_swap_oob="true" if oob else None,
    )


# --------------------------------------------------------------------------- cards
def _post(url: str, target: str, **attrs: Any) -> dict[str, Any]:
    return {
        "method": "post",
        "action": url,
        "hx_post": url,
        "hx_target": target,
        "hx_swap": "outerHTML",
        "hx_sync": "this:drop",
        "hx_disabled_elt": "find button[type=submit]",
        **attrs,
    }


def PinCard(
    model: SecurityModel, errors: Mapping[str, str] | None = None, *, length: int | None = None
) -> Any:
    errors = errors or {}
    pin = model.pin
    low, high = SETTING_BOUNDS["pin.length"]
    chosen = length or model.pin_length
    status = (
        StatusPill("Set", tone="ok", icon="check-circle")
        if pin
        else StatusPill("Not set", tone="warn", icon="alert-triangle")
    )
    meta = (
        P(
            "Set ",
            When(pin.created_at, model.now),
            *((" · rotated ", When(pin.rotated_at, model.now)) if pin.rotated_at else ()),
            ". The PIN is stored only as a peppered hash and is never shown again.",
            cls="sys-meta",
        )
        if pin
        else Callout(
            "Without a PIN nobody can open a panel's advanced page (signed-in users still can).",
            tone="warn",
            title="No site PIN yet",
        )
    )
    digits = {
        "inputmode": "numeric",
        "pattern": "[0-9]*",
        "maxlength": "8",
        "data_digits": True,
        "autocomplete": "off",
    }
    return Card(
        meta,
        Form(
            Select(
                "length",
                label="PIN length",
                options=[(str(n), f"{n} digits") for n in range(low, high + 1)],
                value=str(chosen),
                hint="Kiosk PIN pads take exactly this many digits, so the length changes with the PIN.",
                error=errors.get("length"),
                id="pin-length",
            ),
            Div(
                PasswordInput(
                    "pin",
                    label="New PIN",
                    required=True,
                    hint="As many digits as the PIN length.",
                    error=errors.get("pin"),
                    **digits,
                ),
                PasswordInput(
                    "pin_confirm",
                    label="Confirm PIN",
                    required=True,
                    error=errors.get("pin_confirm"),
                    **digits,
                ),
                cls="form-grid sys-form-pair",
            ),
            FormActions(
                Span(
                    "Rotating signs every unlocked panel out of its advanced page." if pin else "",
                    cls="sys-form-note",
                ),
                Btn("Rotate PIN" if pin else "Set PIN", variant="primary", type="submit", icon="key-round"),
            ),
            cls="sys-form",
            **_post(f"{PAGE}/pin", "#pin-card"),
        ),
        title="Site PIN",
        sub="Unlocks the advanced page on every panel",
        actions=status,
        id="pin-card",
        cls="sys-card",
    )


def AccessCard(
    model: SecurityModel, error: str | None = None, *, pending: PanelAuthMode | None = None
) -> Any:
    """The site default panel access; ``pending=OPEN`` asks to confirm open mode before saving it."""
    current = model.site_mode
    selected = pending or current
    confirming = pending is PanelAuthMode.OPEN and current is not PanelAuthMode.OPEN
    choices = [
        Label(
            Input(
                type="radio", name="mode", value=mode.value, checked=mode is selected, cls="sys-choice-input"
            ),
            Span(Icon(icon), cls="sys-choice-icon", aria_hidden="true"),
            Span(Strong(title), Span(text, cls="sys-choice-text"), cls="sys-choice-body"),
            cls="sys-choice is-danger" if mode is PanelAuthMode.OPEN else "sys-choice",
        )
        for mode, title, icon, text in MODES
    ]
    overrides = [p for p in model.panels if p.auth_mode is not None]
    panel_rows = [
        Li(
            Span(p.name, cls="sys-panel-name"),
            Code(p.slug),
            Span(
                (p.auth_mode or current).value.capitalize(),
                Badge("override", tone="accent") if p.auth_mode else Span("site default", cls="faint"),
                cls="sys-panel-mode",
            ),
        )
        for p in model.panels
    ]
    following = len(model.panels) - len(overrides)
    if confirming:
        actions: Any = Div(
            Callout(
                "Anyone who can reach this server will be able to change the volume and lights, without "
                "pairing, on "
                + ("the panel that follows" if following == 1 else f"the {following} panels that follow")
                + " the site default. The advanced page still needs the PIN.",
                tone="danger",
                title="Turn on open mode?",
            ),
            Input(type="hidden", name="confirm_open", value="1"),
            FormActions(
                Btn(
                    f"Keep {current.value}",
                    variant="ghost",
                    hx_get=f"{PAGE}/cards/access",
                    hx_target="#access-card",
                    hx_swap="outerHTML",
                ),
                Btn("Turn on open mode", variant="danger", type="submit", icon="lock-open"),
            ),
            cls="sys-confirm-open",
        )
    else:
        actions = FormActions(Btn("Save panel access", variant="primary", type="submit"))
    return Card(
        Callout(
            "Anyone who can reach this server can change the volume and lights from a panel page.",
            tone="danger",
            title="Open mode is on",
        )
        if current is PanelAuthMode.OPEN
        else "",
        Form(
            Div(*choices, cls="sys-choices", role="radiogroup", aria_label="Site default panel access"),
            P(error, cls="field-error") if error else "",
            Div(
                P("Panels", cls="sys-subhead"),
                Ul(*panel_rows, cls="sys-panel-list", role="list"),
                P(
                    (
                        "1 panel overrides the default. "
                        if len(overrides) == 1
                        else f"{len(overrides)} panels override the default. "
                    )
                    if overrides
                    else "Every panel follows the site default. ",
                    A("Per-panel overrides are set in Panels.", href="/admin/panels"),
                    cls="hint",
                ),
                cls="sys-panels",
            )
            if model.panels
            else "",
            actions,
            cls="sys-form",
            **_post(f"{PAGE}/panel-mode", "#access-card"),
        ),
        title="Panel access",
        sub="How kiosks prove they are allowed to open a panel",
        id="access-card",
        cls="sys-card",
    )


def ElevationCard(
    model: SecurityModel, values: Mapping[str, Any] | None = None, errors: Mapping[str, str] | None = None
) -> Any:
    values = {**model.settings, **(values or {})}
    errors = errors or {}
    return Card(
        Form(
            site_settings.BaseInput(model.settings, site_settings.ELEVATION_KEYS),
            Div(
                *(
                    site_settings.SettingInput(k, values.get(k), error=errors.get(k))
                    for k in site_settings.ELEVATION_KEYS
                ),
                cls="form-grid sys-form-pair",
            ),
            FormActions(Btn("Save timeouts", variant="primary", type="submit")),
            cls="sys-form",
            **_post(f"{PAGE}/elevation", "#elevation-card"),
        ),
        title="PIN elevation",
        sub="How long a panel stays unlocked after the PIN",
        id="elevation-card",
        cls="sys-card",
    )


def LockoutsCard(model: SecurityModel) -> Any:
    rows = [
        [
            Span(lock.kind, cls="sys-kind"),
            Span(lock.what, cls="sys-what"),
            Span(span_text(lock.remaining_s), cls="tnum"),
            Btn(
                "Clear",
                size="xs",
                aria_label=f"Clear the {lock.kind.lower()} lockout of {lock.what}",
                hx_post=f"{PAGE}/lockouts/clear",
                hx_vals=_json({"throttle": lock.throttle, "key": lock.key}),
                hx_target="#lockouts-card",
                hx_swap="outerHTML",
                **confirm(
                    f"Lift the {lock.kind.lower()} lockout of {lock.what} now?", ok="Clear", tone="primary"
                ),
            ),
        ]
        for lock in model.lockouts
    ]
    alerts: list[Any] = []
    if model.pin_alert:
        alerts.append(
            Callout(
                f"{model.pin_failures} wrong PINs in the last hour (alert at {SITE_ALERT_PER_HOUR}). "
                "Someone may be guessing; consider rotating the PIN.",
                tone="danger",
                title="PIN guessing alert",
            )
        )
    if model.pin_floor_s > 0:
        alerts.append(
            Callout(
                f"Every PIN attempt waits at least {span_text(model.pin_floor_s)} more (site-wide floor).",
                tone="warn",
            )
        )
    for user in model.locked_users:
        alerts.append(
            Callout(
                f"{user.username} was disabled after {user.consecutive_failures} failed sign-ins. ",
                A("Unlock in Users", href="/admin/users"),
                tone="warn",
            )
        )
    table = (
        DataTable(
            ["Kind", "Who", Column("Ends in", numeric=True), ""],
            rows,
            caption="Current lockouts",
            caption_hidden=True,
            compact=True,
        )
        if rows
        else EmptyState(
            "Nothing is throttled right now",
            text=f"{model.pin_failures} wrong PIN{'s' if model.pin_failures != 1 else ''} in the last hour; "
            f"{model.pairing_failures} failed pairing attempt{'s' if model.pairing_failures != 1 else ''} "
            "against the outstanding codes.",
            icon="check-circle",
        )
    )
    return Card(
        Div(*alerts, cls="sys-alerts") if alerts else "",
        table,
        title="Lockouts and alerts",
        sub="Throttled sign-ins, PINs and pairing",
        actions=RefreshButton(f"{PAGE}/cards/lockouts", "#lockouts-card"),
        flush=True,
        id="lockouts-card",
        cls="sys-card sys-lockouts" + (" has-alerts" if alerts else ""),
    )


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), separators=(",", ":"))


def SessionsCard(model: SecurityModel) -> Any:
    rows = []
    for view in model.sessions:
        s = view.record
        user = view.user
        name = (user.display_name or user.username) if user else f"user {s.user_id}"
        rows.append(
            [
                Div(
                    Span(name, Badge("This session", tone="accent") if view.current else "", cls="cell-main"),
                    Span(user.role if user else "", cls="cell-sub"),
                ),
                Span(s.ip or "—", cls="mono"),
                Span(user_agent_label(s.user_agent), title=s.user_agent or None),
                When(s.created_at, model.now),
                When(s.last_seen_at, model.now),
                When(s.expires_at, model.now, mode="ahead"),
                Btn(
                    "Sign out",
                    size="xs",
                    icon="log-out",
                    aria_label="Sign yourself out" if view.current else f"Sign out {name}",
                    hx_post=f"{PAGE}/sessions/{view.handle}/revoke",
                    hx_target="#sessions-card",
                    hx_swap="outerHTML",
                    **confirm(
                        "Sign yourself out now?"
                        if view.current
                        else f"Sign {name} out of this session and close its open admin pages?",
                        ok="Sign out",
                    ),
                ),
            ]
        )
    return Card(
        DataTable(
            ["User", "Address", "Device", "Signed in", "Last active", "Expires", ""],
            rows,
            caption="Active sessions",
            caption_hidden=True,
            empty="Nobody is signed in",
            cls="sys-sessions-table",
        ),
        title="Active sessions",
        sub=f"{len(model.sessions)} signed in · a session ends after {span_text(model.session_idle_s)} idle",
        actions=RefreshButton(f"{PAGE}/cards/sessions", "#sessions-card"),
        flush=True,
        id="sessions-card",
        cls="sys-card",
    )


def ElevationsCard(model: SecurityModel) -> Any:
    rows = [
        [
            Span(model.panel_name(v.panel_id), cls="cell-main"),
            Span(_holder_text(v.holder), cls="mono"),
            Span(f"{span_text(v.age_s)} ago", cls="tnum"),
            Span(span_text(v.ends_in_s), cls="tnum"),
            Btn(
                "End",
                size="xs",
                hx_post=f"{PAGE}/elevations/{v.handle}/end",
                hx_target="#elevations-card",
                hx_swap="outerHTML",
                aria_label=f"End the elevation on {model.panel_name(v.panel_id)}",
                **confirm(f"Lock the advanced page on {model.panel_name(v.panel_id)} now?", ok="End"),
            ),
        ]
        for v in model.elevations
    ]
    return Card(
        DataTable(
            ["Panel", "Kiosk", "Unlocked", Column("Ends in", numeric=True), ""],
            rows,
            caption="Active elevations",
            caption_hidden=True,
            compact=True,
            empty="No panel is unlocked",
        ),
        title="Unlocked panels",
        sub="Advanced pages opened with the PIN",
        actions=RefreshButton(f"{PAGE}/cards/elevations", "#elevations-card"),
        flush=True,
        id="elevations-card",
        cls="sys-card",
    )


def PairingCard(model: SecurityModel) -> Any:
    rows = [
        [
            Span(code.panel_name, cls="cell-main"),
            Span(code.created_by or "—"),
            When(code.expires_at, model.now, mode="ahead"),
            Btn(
                "Cancel",
                size="xs",
                hx_post=f"{PAGE}/pairing/{code.panel_slug}/cancel",
                hx_target="#pairing-card",
                hx_swap="outerHTML",
                aria_label=f"Cancel the pairing code for {code.panel_name}",
                **confirm(
                    f"Cancel the pairing code for {code.panel_name}?", ok="Cancel code", no="Keep code"
                ),
            )
            if code.panel_slug
            else "",
        ]
        for code in model.codes
    ]
    return Card(
        DataTable(
            ["Panel", "Issued by", "Expires", ""],
            rows,
            caption="Outstanding pairing codes",
            caption_hidden=True,
            compact=True,
            empty="No pairing codes outstanding",
            empty_text="Issue one from Panels → (the panel) → Pair a kiosk. Codes are stored hashed and "
            "never shown again.",
        ),
        title="Pairing codes",
        sub="Single use, valid 10 minutes",
        actions=RefreshButton(f"{PAGE}/cards/pairing", "#pairing-card"),
        flush=True,
        id="pairing-card",
        cls="sys-card",
    )


def NetworksCard(model: SecurityModel) -> Any:
    body: list[Any]
    if model.admin_cidrs:
        body = [
            P("Sign-in, the admin console and the API answer only these networks:", cls="sys-meta"),
            Div(*(Code(c, cls="sys-chip-code") for c in model.admin_cidrs), cls="sys-code-chips"),
        ]
    else:
        body = [
            Callout(
                "The admin console answers any network that can reach the server. Restrict it to the "
                "admin subnets with ",
                Code("admin_cidrs"),
                " under ",
                Code("[security]"),
                " in config.toml, then restart.",
                tone="info",
                title="Unrestricted",
            )
        ]
    body.append(P("Your address: ", Code(model.client_ip or "unknown"), cls="hint"))
    return Card(
        *body,
        title="Admin networks",
        sub="config.toml · read only",
        actions=StatusPill(
            f"{len(model.admin_cidrs)} network{'s' if len(model.admin_cidrs) != 1 else ''}",
            tone="ok",
            icon="shield",
        )
        if model.admin_cidrs
        else StatusPill("Any network", tone="off", icon="wifi"),
        id="networks-card",
        cls="sys-card",
    )


_CARD_BUILDERS: Final = {
    "access": AccessCard,
    "lockouts": LockoutsCard,
    "sessions": SessionsCard,
    "elevations": ElevationsCard,
    "pairing": PairingCard,
}


def _page_body(model: SecurityModel) -> tuple[Any, ...]:
    return (
        StatsStrip(model),
        Div(
            Div(PinCard(model), AccessCard(model), ElevationCard(model), cls="sys-col"),
            Div(
                LockoutsCard(model),
                ElevationsCard(model),
                PairingCard(model),
                NetworksCard(model),
                cls="sys-col",
            ),
            cls="sys-grid-2",
        ),
        SessionsCard(model),
    )


# --------------------------------------------------------------------------- routes
@router(PAGE, methods=["get"], name="admin_security")
def security_page(req: Request) -> Any:
    me = guard(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    model = load_model(services(req), me, client_ip(req))
    return shell(
        req,
        me,
        "Security",
        *_page_body(model),
        active="security",
        summary="The panel PIN, how kiosks get in, who is signed in, and what is locked out",
    )


@router(f"{PAGE}/cards/{{card}}", methods=["get"], name="admin_security_card")
def security_card(req: Request, card: str) -> Any:
    me = guard(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    if card not in _CARD_BUILDERS:
        return Response("Not Found", status_code=404, media_type="text/plain", headers=NO_STORE)
    model = load_model(services(req), me, client_ip(req))
    return _CARD_BUILDERS[card](model), StatsStrip(model, oob=True)


def _pin_length(raw: str, current: int) -> int | None:
    """The chosen PIN length (the stored one when the form has none); None when out of bounds."""
    low, high = SETTING_BOUNDS["pin.length"]
    text = raw.strip()
    if not text:
        return current
    if not (text.isascii() and text.isdigit()) or len(text) > 1:
        return None
    value = int(text)
    return value if low <= value <= high else None


@router(f"{PAGE}/pin", methods=["post"], name="admin_security_pin")
async def security_pin(req: Request) -> Any:
    me = await guard_async(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    form = await req.form()
    pin = str(form.get("pin", ""))
    again = str(form.get("pin_confirm", ""))
    current_length = await anyio.to_thread.run_sync(svc.auth.pins.configured_length)
    length = _pin_length(str(form.get("length", "")), current_length)
    errors: dict[str, str] = {}
    if length is None:
        low, high = SETTING_BOUNDS["pin.length"]
        errors["length"] = f"Choose {low} to {high} digits."
    elif (problem := pin_problem(pin, length)) is not None:
        errors["pin"] = problem
    elif pin != again:
        errors["pin_confirm"] = "The two PINs don't match."
    if errors or length is None:
        return PinCard(await _model(req, me), errors, length=length)

    def work() -> tuple[bool, list[str], int]:
        existed = svc.repo.get_site_pin() is not None
        before = svc.auth.pins.configured_length()
        svc.auth.pins.set_pin(pin, length=length)
        if length != before:  # the same step, so the stored PIN always has the configured length
            svc.repo.set_settings({"pin.length": length}, updated_by=me.user_id)
        ended: list[str] = []
        for panel in svc.repo.list_panel_records():
            if svc.repo.get_panel_pin(panel.id) is None:  # this panel's elevations came from the site PIN
                ended.extend(svc.auth.elevations.end_panel(panel.id))
        return existed, ended, before

    rotated, ended, before = await anyio.to_thread.run_sync(work)
    for elev_hash in ended:
        svc.hub.publish_elevation_end(elev_hash)
    detail: dict[str, Any] = {
        "scope": "site",
        "rotated": rotated,
        "length": length,
        "elevations_ended": len(ended),
    }
    if length != before:
        detail["length_from"] = before
        svc.hub.publish_reload()  # kiosks render their PIN pad for the new length
    audit(svc, req, me, "pin_changed", target="site", detail=detail)
    model = await _model(req, me)
    message = "PIN rotated" if rotated else "PIN set"
    if length != before:
        message += f" ({length} digits)"
    if ended:
        message += f"; {len(ended)} unlocked panel{'s' if len(ended) != 1 else ''} locked again"
    return hx_done(req, PinCard(model), StatsStrip(model, oob=True), redirect=PAGE, toast=message + ".")


@router(f"{PAGE}/panel-mode", methods=["post"], name="admin_security_panel_mode")
async def security_panel_mode(req: Request) -> Any:
    me = await guard_async(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    form = await req.form()
    try:
        mode = PanelAuthMode(str(form.get("mode", "")))
    except ValueError:
        return AccessCard(await _model(req, me), error="Choose how kiosks get access.")
    old = await anyio.to_thread.run_sync(svc.repo.get_setting, "panel.auth_mode")
    if old == mode.value:
        model = await _model(req, me)
        return hx_done(req, AccessCard(model), redirect=PAGE, toast="Panel access unchanged.", kind="info")
    if mode is PanelAuthMode.OPEN and str(form.get("confirm_open", "")) != "1":
        return AccessCard(await _model(req, me), pending=PanelAuthMode.OPEN)  # ask first, save nothing

    def work() -> tuple[list[str], list[str]]:
        svc.repo.set_setting("panel.auth_mode", mode.value, updated_by=me.user_id)
        following = [p for p in svc.repo.list_panel_records() if p.auth_mode is None]
        ended = [h for p in following for h in svc.auth.elevations.end_panel(p.id)]
        return [p.slug for p in following], ended

    slugs, ended = await anyio.to_thread.run_sync(work)
    for elev_hash in ended:
        svc.hub.publish_elevation_end(elev_hash)
    closed = 0
    if mode is PanelAuthMode.OPEN:  # nothing is refused now; kiosks just re-render
        for slug in slugs:
            svc.hub.publish_reload(slug)
    elif slugs:  # sockets authorized under the old mode re-authorize under the new one
        closed = await svc.hub.close_panels(slugs)
    audit(
        svc,
        req,
        me,
        "config_changed",
        target="panel.auth_mode",
        detail={
            "area": "security",
            "changes": {"panel.auth_mode": {"from": old, "to": mode.value}},
            "panels": slugs,
            "sockets_closed": closed,
            "elevations_ended": len(ended),
        },
    )
    model = await _model(req, me)
    if mode is PanelAuthMode.OPEN:
        toast, kind = "Panels are open: anyone on the network can use them.", "warning"
    else:
        toast, kind = f"Panel access is now {mode.value}.", "success"
    return hx_done(req, AccessCard(model), StatsStrip(model, oob=True), redirect=PAGE, toast=toast, kind=kind)


@router(f"{PAGE}/elevation", methods=["post"], name="admin_security_elevation")
async def security_elevation(req: Request) -> Any:
    me = await guard_async(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    form = await req.form()
    keys = site_settings.ELEVATION_KEYS
    current = await anyio.to_thread.run_sync(svc.repo.get_settings)
    raw = {k: str(form.get(site_settings.field_id(k), "")) for k in keys}
    values, errors = site_settings.parse(form, keys, current)
    if errors:
        return ElevationCard(await _model(req, me), raw, errors)
    base = site_settings.read_base(form, keys)
    try:
        changes = await site_settings.save(svc, req, me, values, area="security", base=base)
    except (site_settings.SettingsConflict, ValueError) as exc:
        problems = getattr(exc, "errors", None) or {"elevation.idle_s": str(exc)}
        return ElevationCard(await _model(req, me), raw, problems)
    model = await _model(req, me)
    toast = "Elevation timeouts saved." if changes else "Nothing changed."
    return hx_done(
        req, ElevationCard(model), redirect=PAGE, toast=toast, kind="success" if changes else "info"
    )


@router(f"{PAGE}/sessions/{{handle}}/revoke", methods=["post"], name="admin_security_session_revoke")
async def security_session_revoke(req: Request, handle: str) -> Any:
    me = await guard_async(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    if not HANDLE_RE.fullmatch(handle):
        return hx_refuse(req, "That session no longer exists.", redirect=PAGE)

    def work() -> tuple[SessionRecord, UserRecord | None] | None:
        for record in svc.repo.list_sessions():
            if session_handle(record.sid_hash) == handle:
                svc.auth.sessions.revoke_hash(record.sid_hash)
                return record, svc.repo.get_user(record.user_id)
        return None

    found = await anyio.to_thread.run_sync(work)
    if found is None:
        return hx_refuse(req, "That session already ended.", redirect=PAGE)
    record, user = found
    await svc.hub.close_session(record.sid_hash)
    mine = record.sid_hash == me.sid_hash
    audit(
        svc,
        req,
        me,
        "session_revoked",
        target=user.username if user else f"user:{record.user_id}",
        detail={"user_id": record.user_id, "scope": "session", "ip": record.ip, "own": mine},
    )
    if mine:
        return Response(status_code=200, headers={"HX-Redirect": LOGIN_PATH, **NO_STORE})
    model = await _model(req, me)
    who = user.username if user else "the user"
    return hx_done(
        req, SessionsCard(model), StatsStrip(model, oob=True), redirect=PAGE, toast=f"Signed {who} out."
    )


@router(f"{PAGE}/elevations/{{handle}}/end", methods=["post"], name="admin_security_elevation_end")
async def security_elevation_end(req: Request, handle: str) -> Any:
    me = await guard_async(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    ended = elev.end(svc.auth.elevations, handle) if HANDLE_RE.fullmatch(handle) else None
    if ended is None:
        return hx_refuse(req, "That panel is already locked.", redirect=PAGE)
    elev_hash, entry = ended
    svc.hub.publish_elevation_end(elev_hash)
    record = await anyio.to_thread.run_sync(svc.repo.get_panel_record_by_id, entry.panel_id)
    audit(
        svc,
        req,
        me,
        "elevation_end",
        target=target_panel(record.slug) if record else f"panel#{entry.panel_id}",
        detail={"holder": entry.holder, "reason": "admin"},
    )
    model = await _model(req, me)
    name = record.name if record else "The panel"
    return hx_done(
        req,
        ElevationsCard(model),
        StatsStrip(model, oob=True),
        redirect=PAGE,
        toast=f"{name} is locked again.",
    )


@router(f"{PAGE}/pairing/{{slug}}/cancel", methods=["post"], name="admin_security_pairing_cancel")
async def security_pairing_cancel(req: Request, slug: str) -> Any:
    me = await guard_async(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)

    record = (
        await anyio.to_thread.run_sync(svc.repo.get_panel_record, slug) if SLUG_RE.fullmatch(slug) else None
    )
    if record is None:
        return hx_refuse(req, "That panel no longer exists.", redirect=PAGE)
    burned = await cancel_pairing_codes(svc, req, me, record.id, record.slug)
    model = await _model(req, me)
    toast = f"Pairing code for {record.name} cancelled." if burned else "No code was outstanding."
    return hx_done(req, PairingCard(model), redirect=PAGE, toast=toast, kind="success" if burned else "info")


@router(f"{PAGE}/lockouts/clear", methods=["post"], name="admin_security_lockout_clear")
async def security_lockout_clear(req: Request) -> Any:
    me = await guard_async(req, Permission.SECURITY_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    form = await req.form()
    throttles = {
        "login": svc.auth.login_throttle,
        "pin": svc.auth.pin_throttle,
        "pair": svc.auth.pair_throttle,
    }
    name = str(form.get("throttle", ""))
    key = str(form.get("key", ""))
    throttle = throttles.get(name)
    if throttle is None or key not in throttle.lockouts():
        model = await _model(req, me)
        return hx_done(
            req,
            LockoutsCard(model),
            StatsStrip(model, oob=True),
            redirect=PAGE,
            toast="That lockout already ended.",
            kind="info",
        )
    throttle.reset(key)
    audit(svc, req, me, "lockout_cleared", target=key, detail={"throttle": name})
    model = await _model(req, me)
    return hx_done(
        req, LockoutsCard(model), StatsStrip(model, oob=True), redirect=PAGE, toast="Lockout cleared."
    )
