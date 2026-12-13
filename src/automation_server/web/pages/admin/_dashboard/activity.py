"""The Dashboard's Recent activity card and its one-line audit summaries."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any, Final

from fasthtml.common import H2, Div, Header, Li, Ol, P, Section, Span, Time

from automation_server.audit import ACTIONS, panel_of_target
from automation_server.core.model import ActorType, ControlKind, DisplayLaw, SiteConfig
from automation_server.db.repo import AuditRecord
from automation_server.services import Services
from automation_server.web.components.primitives import Btn, CodeChip
from automation_server.web.components.slider import display_level
from automation_server.web.pages.admin._dashboard.common import local_clock, mute_pairs

_PANEL_TARGET_ACTIONS: Final = ("pin_", "elevation_", "panel_", "pair")
"""Panel-actor rows whose bare ``target`` (rows written before targets were ``panel:<slug>``) names the
panel; the ``actor_id`` of a panel row is a holder (``token:3``), never shown."""


# =========================================================================== activity
def _chip_tone(action: str) -> str:
    info = ACTIONS.get(action)
    return info.tone if info is not None else "neutral"


def _level_text(value: object, display: DisplayLaw) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return display_level(float(value), display)


def _command_summary(rec: AuditRecord, site: SiteConfig, mute_of: Mapping[str, str]) -> str:
    detail = rec.detail
    control = site.control(rec.target) if rec.target else None
    label = control.label if control is not None else (rec.target or "Control")
    value = detail.get("value")
    if control is None:
        return f"{label} → {value}"
    if control.kind is ControlKind.SCENE_GROUP:
        option = control.option(value) if isinstance(value, str) else None
        text = f"{label} → {option.label if option else value}"
        return f"{text} (re-sent)" if detail.get("op") in ("force_select", "resend") else text
    if control.kind is ControlKind.MUTE:
        owner = site.control(mute_of[control.id]) if control.id in mute_of else None
        name = owner.label if owner is not None else label
        return f"{name} → {'muted' if value is True else 'unmuted'}"
    new = _level_text(value, control.params.display)
    old = _level_text(detail.get("from"), control.params.display)
    if new is None:
        return f"{label} → {value}"
    if old is not None and old != new:
        return f"{label} {old} → {new}"
    return f"{label} → {new}"


def activity_summary(
    rec: AuditRecord,
    site: SiteConfig,
    mute_of: Mapping[str, str],
    usernames: frozenset[str] | None = None,
) -> tuple[str, str]:
    """``(what, who)`` lines for one audit row.

    A failed sign-in names the account only when it exists (``usernames``; unknown when None): what
    someone typed into the username field may be a password, and this card is often on a shared
    screen. The full row stays in Admin → Audit."""
    d = rec.detail
    action = rec.action
    if action == "control_command":
        what = _command_summary(rec, site, mute_of)
    elif action == "login_fail":
        what = (
            "Sign-in refused (too many attempts)"
            if d.get("reason") in ("throttled", "busy")
            else "Sign-in failed"
        )
    elif action == "login_failures_alert":
        what = f"{d.get('failures', 'Many')} failed sign-ins in a row"
    elif action == "device_changed":
        what = {"restart": "Device restarted", "enable": "Device enabled", "disable": "Device disabled"}.get(
            str(d.get("op")), "Device changed"
        )
    elif action == "device_simulated":
        what = {
            "online": "Simulated device online",
            "offline": "Simulated device offline",
            "latency": "Simulated latency changed",
            "drop": "Simulated drop rate changed",
        }.get(str(d.get("action")), "Simulated a change at the device")
    elif action == "validation_run":
        errors = d.get("errors", 0)
        what = (
            "Validation passed"
            if not errors
            else f"Validation found {errors} error{'s' if errors != 1 else ''}"
        )
    elif action == "device_health":
        what = f"Device {d.get('to', 'changed')}" if d.get("to") != "online" else "Device back online"
    elif action == "audit_dropped":
        what = f"{d.get('dropped', 'Some')} audit rows dropped"
    else:
        info = ACTIONS.get(action)
        what = info.label if info is not None else action.replace("_", " ").capitalize()

    if rec.actor_type is ActorType.PANEL:
        slug = panel_of_target(rec.target)
        if slug is None and action.startswith(_PANEL_TARGET_ACTIONS):
            slug = rec.target  # an older row with a bare slug
        if slug is None and rec.actor_id and ":" not in rec.actor_id:
            slug = rec.actor_id  # a panel's command rows name the panel; holders (``token:3``) never show
        who = f"panel {slug}" if slug else "panel"
    elif action in ("login_fail", "login_failures_alert") and (
        usernames is None or rec.actor_id not in usernames or d.get("reason") == "unknown_user"
    ):
        who = "unknown user"
    elif rec.actor_type in (ActorType.USER, ActorType.API):
        who = rec.actor_id or "user"
        conn = d.get("conn")
        if action == "control_command":
            panel = d.get("panel")
            who += " · API" if conn == "api" else f" · panel {panel}" if panel else " · dashboard"
    elif rec.actor_type is ActorType.DEVICE:
        who = f"device {rec.actor_id}" if rec.actor_id else "device"
    elif rec.actor_id and rec.actor_id.startswith("cli:"):
        who = f"{rec.actor_id.removeprefix('cli:')} · command line"  # automation-server over SSH
    else:
        who = "system"
    extras: list[str] = []
    if action == "pin_fail" and isinstance(d.get("failures"), int):
        extras.append(f"attempt {d['failures']}")
    if action in ("device_changed", "device_simulated") and rec.target:
        extras.append(rec.target.removeprefix("device:"))
    if action.startswith(("login_", "setup_", "logout")) and rec.ip:
        extras.append(rec.ip)
    return what, " · ".join([who, *extras])


def activity_card(svc: Services, rows: Iterable[AuditRecord], usernames: frozenset[str]) -> Any:
    site = svc.controls.site
    mute_of = {mute: level for level, mute in mute_pairs(site).items()}
    items = []
    for rec in rows:
        what, who = activity_summary(rec, site, mute_of, usernames)
        clock, iso = local_clock(rec.ts)
        items.append(
            Li(
                Time(clock, datetime=iso, cls="dash-time"),
                Div(
                    CodeChip(rec.action, tone=_chip_tone(rec.action)),
                    Span(what, cls="dash-what", title=what),
                    cls="dash-ev",
                ),  # type: ignore[arg-type]
                Span(who, cls="dash-who"),
            )
        )
    body: Any = (
        Ol(*items, cls="dash-audit", role="list")
        if items
        else Div(P("Nothing has happened yet.", cls="empty-title"), cls="empty")
    )
    return Section(
        Header(
            H2("Recent activity", id="dash-activity-title"),
            Div(Btn("Audit log", variant="ghost", size="xs", href="/admin/audit"), cls="card-actions"),
            cls="card-head",
        ),
        body,
        id="dash-activity",
        cls="card dash-activity",
        aria_labelledby="dash-activity-title",
        aria_live="off",
        hx_get="/admin/dashboard/activity",
        hx_trigger="dash:audit from:body delay:500ms",
        hx_swap="outerHTML",
    )
