"""``/admin/settings``: the live site settings (permission ``config.edit``; architecture §8.1, §8.4).

One form for every DB setting with bounds (``db.repo.SETTING_BOUNDS``): kiosk dimming and return-home
times, the PIN elevation timeouts (idle ≤ absolute), the PIN length and free attempts, and audit
retention. Validation, saving and applying live are shared with Admin → Security
(``_system.site_settings``): saving stores only the values the user changed (a stale tab never undoes
changes made elsewhere; a field changed on both sides is refused), calls
``AuthServices.apply_settings`` and ``ControlService.reload()``, tells kiosks to reload when a panel
timing changed, and audits one ``config_changed`` row. ``panel.auth_mode`` lives on the Security page;
instance settings (network, brand, session lengths) are in ``config.toml`` and shown read-only here.

**PIN length.** Kiosk PIN pads submit at ``pin.length`` digits, so changing the length while a site PIN
exists would make that PIN impossible to type. With a site PIN set the field is read-only here and a
changed value is refused: the length is changed on the Security page together with a new PIN.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import anyio
from fasthtml.common import A, Code, Div, Form, P, Span
from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request

from automation_server.auth.permissions import Permission
from automation_server.auth.sessions import UserSession
from automation_server.services import Services, services
from automation_server.web.components.forms import ErrorSummary
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card
from automation_server.web.pages.admin._system import site_settings
from automation_server.web.pages.admin._system.common import (
    duration_text,
    guard,
    guard_async,
    hx_done,
    shell,
)
from automation_server.web.pages.admin._system.ui import KeyValues

__all__ = ["GROUPS", "router"]

router = UIRouter()

PAGE: Final = "/admin/settings"
FORM_ID: Final = "settings-form"
PIN_LENGTH_MOVED: Final = (
    "With a site PIN set, change the length on the Security page together with a new PIN."
)
GROUPS: Final[tuple[tuple[str, str, str, tuple[str, ...]], ...]] = (
    (
        "Kiosk panels",
        "tablet",
        "Screen timings on every wall panel. Kiosks reload to pick up a change.",
        ("panel.dim_after_s", "panel.idle_return_s"),
    ),
    (
        "PIN elevation",
        "timer",
        "How long the advanced page stays unlocked after the PIN.",
        site_settings.ELEVATION_KEYS,
    ),
    (
        "PIN entry",
        "key-round",
        "The site PIN itself, and with it the PIN length, is set on the Security page.",
        ("pin.length", "pin.free_attempts"),
    ),
    ("Audit log", "scroll-text", "How long the audit history is kept.", ("audit.retention_days",)),
)
"""``(title, icon, description, setting keys)`` — one card each."""
KEYS: Final = tuple(k for *_, keys in GROUPS for k in keys)


def _input(key: str, shown: Mapping[str, Any], errors: Mapping[str, str], *, pin_locked: bool) -> Any:
    if key == "pin.length" and pin_locked:
        note = Span(
            "Kiosk PIN pads take exactly this many digits. ",
            A("Change it with a new PIN on Security", href="/admin/security#pin-card"),
            ".",
        )
        return site_settings.SettingInput(
            key, shown.get(key), error=errors.get(key), readonly=True, note=note
        )
    return site_settings.SettingInput(key, shown.get(key), error=errors.get(key))


def SettingsForm(
    current: Mapping[str, Any],
    values: Mapping[str, Any] | None = None,
    errors: Mapping[str, str] | None = None,
    *,
    pin_locked: bool = False,
) -> Any:
    """The settings form; ``current`` (the stored values) is also its baseline (``site_settings``);
    ``pin_locked`` when a site PIN exists (the PIN length is then changed on the Security page)."""
    shown = {**current, **(values or {})}
    errors = errors or {}
    labels = {f.key: f.label for f in site_settings.FIELDS}
    cards = [
        Card(
            P(Icon(icon), Span(text), cls="sys-card-intro"),
            Div(
                *(_input(k, shown, errors, pin_locked=pin_locked) for k in keys),
                cls="form-grid sys-form-pair",
            ),
            title=title,
            cls="sys-card",
        )
        for title, icon, text, keys in GROUPS
    ]
    return Form(
        ErrorSummary((site_settings.field_id(k), f"{labels.get(k, k)}: {msg}") for k, msg in errors.items()),
        site_settings.BaseInput(current, KEYS),
        Div(*cards, cls="sys-grid-2 sys-settings-grid"),
        Div(
            P(Icon("info"), Span("Changes apply at once, without a restart."), cls="sys-form-note"),
            Btn("Reset form", type="reset", variant="ghost"),
            Btn("Save settings", variant="primary", type="submit", icon="save"),
            cls="sys-savebar",
        ),
        method="post",
        action=PAGE,
        hx_post=PAGE,
        hx_target=f"#{FORM_ID}",
        hx_swap="outerHTML",
        hx_sync="this:drop",
        hx_disabled_elt="find button[type=submit]",
        id=FORM_ID,
        cls="sys-stack sys-settings-form",
    )


def _instance_card(svc: Services) -> Any:
    s = svc.settings
    return Card(
        KeyValues(
            (
                ("Sessions end when idle for", duration_text(s.security.session_idle_minutes * 60)),
                ("Sessions end at the latest after", duration_text(s.security.session_absolute_hours * 3600)),
                ("Minimum password length", f"{s.security.password_min_length} characters"),
                ("Accounts lock after", f"{s.security.hard_disable_after} failed sign-ins in a row"),
                ("Listening on", Code(f"{s.server.host}:{s.server.port}")),
                ("Allowed host names", Code(", ".join(s.server.allowed_hosts) or "—")),
            ),
            cls="sys-kv-grid",
        ),
        P(
            "Set in ",
            Code(str(s.config_path)),
            "; restart the service after editing.",
            cls="hint sys-card-foot",
        ),
        title="Instance settings",
        sub="config.toml · read only",
        cls="sys-card",
    )


@router(PAGE, methods=["get"], name="admin_settings")
def settings_page(req: Request) -> Any:
    user = guard(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    return shell(
        req,
        user,
        "Settings",
        SettingsForm(svc.repo.get_settings(), pin_locked=svc.repo.get_site_pin() is not None),
        _instance_card(svc),
        active="settings",
        summary="Kiosk timings, PIN elevation and audit retention: stored in the database, applied live",
    )


@router(PAGE, methods=["post"], name="admin_settings_save")
async def settings_save(req: Request) -> Any:
    user = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    form = await req.form()

    def state() -> tuple[dict[str, Any], bool]:
        return svc.repo.get_settings(), svc.repo.get_site_pin() is not None

    current, pin_locked = await anyio.to_thread.run_sync(state)
    base = site_settings.read_base(form, KEYS)
    raw = {k: str(form.get(site_settings.field_id(k), "")) for k in KEYS}
    values, errors = site_settings.parse(form, KEYS, current)
    if pin_locked and "pin.length" in site_settings.changed_by_user(values, base, current):
        errors["pin.length"] = PIN_LENGTH_MOVED
    if errors:
        return SettingsForm(current, raw, errors, pin_locked=pin_locked)
    try:
        changes = await site_settings.save(svc, req, user, values, area="settings", base=base)
    except (site_settings.SettingsConflict, ValueError) as exc:
        problems = getattr(exc, "errors", None) or {"elevation.idle_s": str(exc)}
        current, pin_locked = await anyio.to_thread.run_sync(state)
        return SettingsForm(current, raw, problems, pin_locked=pin_locked)
    fresh, pin_locked = await anyio.to_thread.run_sync(state)
    if not changes:
        form_ft = SettingsForm(fresh, pin_locked=pin_locked)
        return hx_done(req, form_ft, redirect=PAGE, toast="Nothing changed.", kind="info")
    count = len(changes)
    return hx_done(
        req,
        SettingsForm(fresh, pin_locked=pin_locked),
        redirect=PAGE,
        toast=f"Saved {count} setting{'s' if count != 1 else ''}.",
    )
