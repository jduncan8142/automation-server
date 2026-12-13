"""Shared plumbing for the configuration pages (see the package docstring).

**Permissions.** Pages render for ``status.view`` (operators see everything read-only, and get a styled
403 on create pages: :func:`forbidden_page`); every mutating route requires ``config.edit``, except
issuing pairing codes and revoking kiosks, which need ``security.manage`` (:data:`PAIR`). :func:`guard`
is the shared admin guard (``admin._common.guard``: one policy for every admin page).

**Commit.** Every successful configuration change ends with :func:`commit`: ``ControlService.reload()``
(which re-validates, restarts changed drivers and pushes ``reload``/``theme`` to affected kiosks) and one
audit row (``config_changed`` or ``device_changed``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import partial
from typing import Any, Final, Literal

import anyio
from fasthtml.common import Div, FtResponse, Li, P, Script, Span, Ul, Wbr
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from automation_server.auth.guards import NO_STORE
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.sessions import UserSession
from automation_server.core.issues import Issue, Severity
from automation_server.core.mapping import x32_db_to_float
from automation_server.core.model import ControlKind, DisplayLaw, PanelAuthMode, Theme
from automation_server.core.validate import ValidationReport
from automation_server.services import Services, services
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.assets import static_url
from automation_server.web.components.icons import Icon
from automation_server.web.components.layout import NavBadge, admin_page
from automation_server.web.components.primitives import Btn, Card, CodeChip
from automation_server.web.components.toggles import THEME_OPTIONS
from automation_server.web.pages.admin import _shell
from automation_server.web.pages.admin._common import audit_user_action, guard, is_htmx, plural, user_actor

__all__ = [
    "AUTH_MODE_LABELS",
    "CONFIG_SCRIPT",
    "EDIT",
    "KIND_LABELS",
    "MINUS_INF",
    "PAIR",
    "RESERVED_IDS",
    "THEME_LABELS",
    "VIEW",
    "IssueList",
    "Notice",
    "ReadOnlyNote",
    "breakable",
    "can_edit",
    "can_pair",
    "commit",
    "config_page",
    "dedupe_issues",
    "forbidden_page",
    "guard",
    "is_htmx",
    "nav_badges",
    "parse_level",
    "plural",
    "redirect",
    "report_signature",
    "run_db",
    "short_message",
    "text_field",
    "user_actor",
]

VIEW: Final = Permission.STATUS_VIEW
EDIT: Final = Permission.CONFIG_EDIT
PAIR: Final = Permission.SECURITY_MANAGE
"""Issuing pairing codes and revoking kiosks mint/withdraw kiosk credentials (auth.permissions:
``security.manage`` covers "PINs, pairing, lockouts")."""
MINUS_INF: Final = "−∞"
"""How an X32 fader at the bottom (0.0, "off") is written in level fields, like the readouts."""
_OFF_WORDS: Final = frozenset({"-inf", "−inf", "-∞", "−∞", "∞-", "off"})
CONFIG_SCRIPT: Final = "/static/js/admin-config.js"
RESERVED_IDS: Final = frozenset({"new"})
"""Ids/slugs that would collide with the ``…/new`` create routes."""

KIND_LABELS: Final[Mapping[ControlKind, tuple[str, str, str]]] = {
    ControlKind.SCENE_GROUP: ("Scene group", "Scene groups", "Tiles; one option active at a time"),
    ControlKind.LEVEL: ("Level", "Levels", "A fader with a readout (0–100 % or dB)"),
    ControlKind.MUTE: ("Mute", "Mutes", "An on/off mute, usually paired under a fader"),
}
"""``kind → (singular, plural, one-line description)``."""

THEME_LABELS: Final[Mapping[Theme, tuple[str, str]]] = {
    theme: (word, icon) for theme, word, icon in THEME_OPTIONS
}
"""``theme → (label, icon)`` in the display order of every theme choice (Light, System, Dark)."""

AUTH_MODE_LABELS: Final[Mapping[PanelAuthMode, tuple[str, str]]] = {
    PanelAuthMode.PAIRING: ("Pairing", "Kiosks enter a one-time code from this page."),
    PanelAuthMode.ALLOWLIST: ("Allowlist", "Only listed IP addresses or networks may open the panel."),
    PanelAuthMode.OPEN: ("Open", "Anyone on the network can use the main page."),
}

_ID_ATTR_RE: Final = re.compile(r"[^a-z0-9_-]+")


# --------------------------------------------------------------------------- plumbing
async def run_db[T](fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run a blocking (DB) call in a worker thread, off the event loop."""
    return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))


def can_edit(user: UserSession) -> bool:
    return has_permission(user.role, EDIT)


def can_pair(user: UserSession) -> bool:
    return has_permission(user.role, PAIR)


def parse_level(text: str, law: DisplayLaw) -> float:
    """A level typed in display units (dB for ``x32_db``, % otherwise) → 0..1.

    dB accepts −90 … +10 (−90, "−∞", "-inf" and "off" are the fader's bottom, 0.0); % accepts 0–100.
    Raises ``ValueError`` with a readable message (shown next to the field)."""
    raw = text.strip().lower().replace(" ", "")
    raw = raw.removesuffix("db") if law is DisplayLaw.X32_DB else raw.removesuffix("%")
    if law is DisplayLaw.X32_DB and raw in _OFF_WORDS:
        return 0.0
    try:
        value = float(raw.replace("−", "-").replace(",", "."))
    except ValueError:
        raise ValueError("Enter a number") from None
    if not math.isfinite(value):
        raise ValueError("Enter a number")
    if law is DisplayLaw.X32_DB:
        if value > 10.0:
            raise ValueError("The fader tops out at +10 dB")
        if value < -90.0:
            raise ValueError("Enter −90 to +10 dB (−90 is the bottom: off)")
        return x32_db_to_float(value)
    if not 0.0 <= value <= 100.0:
        raise ValueError("Enter 0–100 %")
    return value / 100.0


def dedupe_issues(issues: Iterable[Issue]) -> list[Issue]:
    """Issues with distinct ``(code, message)``, first occurrence kept (several placements of one control
    can raise the same sentence)."""
    seen: set[tuple[str, str]] = set()
    unique: list[Issue] = []
    for issue in issues:
        key = (issue.code, issue.message)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    return unique


async def commit(
    req: Request,
    user: UserSession,
    *,
    action: Literal["config_changed", "device_changed"],
    target: str,
    detail: Mapping[str, Any],
) -> ValidationReport:
    """After a configuration write: reload the live site (pushes reload/theme to kiosks) and audit."""
    svc = services(req)
    report = await svc.controls.reload()
    audit_user_action(svc, req, user, action, target=target, detail=detail)
    return report


def report_signature(issues: Iterable[Issue]) -> set[tuple[str, str]]:
    """Comparable identity of error issues (code, message), to tell new problems from old ones."""
    return {(i.code, i.message) for i in issues if i.severity is Severity.ERROR}


def redirect(req: Request, url: str) -> Response:
    """``HX-Redirect`` for htmx requests, a 303 otherwise."""
    if is_htmx(req):
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def text_field(form: FormData | Mapping[str, Any], name: str, *, max_len: int = 400) -> str:
    """A stripped, length-bounded text value from a form ('' when missing or not a string)."""
    value = form.get(name)
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_len]


def breakable(text: str, *, after: str = "/.") -> tuple[Any, ...]:
    """``text`` with a ``<wbr>`` after each separator in ``after``, so a narrow cell wraps an address
    between its parts ("/panel/" + "main") instead of mid-word."""
    parts: list[Any] = []
    run = ""
    for char in text:
        run += char
        if char in after and len(run) > 1:  # never right after a leading separator ("/" + "panel/")
            parts += [run, Wbr()]
            run = ""
    if run:
        parts.append(run)
    return tuple(parts)


def dom_id(*parts: str) -> str:
    """A safe element id from arbitrary parts (``room.volume`` → ``room-volume``)."""
    return "-".join(_ID_ATTR_RE.sub("-", p.lower()).strip("-") or "x" for p in parts)


# --------------------------------------------------------------------------- page shell
def nav_badges(svc: Services) -> dict[str, NavBadge | int]:
    """Sidebar counts with warnings for broken controls / unhealthy devices (the shared admin chrome:
    :func:`automation_server.web.pages.admin._shell.nav_badges`)."""
    return _shell.nav_badges(svc)


async def config_page(
    req: Request,
    user: UserSession,
    title: str,
    *content: Any,
    active: Literal["panels", "controls", "devices"],
    summary: str | None = None,
    actions: Any = None,
    crumbs: Sequence[tuple[str, str | None]] | None = None,
) -> tuple[Any, ...]:
    """``layout.admin_page`` for a configuration page, plus the page JS (the shared admin chrome —
    sidebar counts, footer, LIVE pill, confirm dialog and ``admin.js`` — from ``_shell``)."""
    svc = services(req)
    chrome = await run_db(_shell.chrome, svc, user)  # the Users count reads the DB
    return (
        *admin_page(
            title,
            Div(*content, cls="cfg", data_config=active),
            Script(type="module", src=static_url(CONFIG_SCRIPT)),
            brand=svc.settings.brand,
            user=user,
            active=active,
            theme=resolved_theme(req),
            summary=summary,
            actions=actions,
            crumbs=crumbs,
            **chrome,
        ),
        *_shell.page_tail(),
    )


async def forbidden_page(
    req: Request,
    user: UserSession,
    title: str,
    *,
    active: Literal["panels", "controls", "devices"],
    back: tuple[str, str],
) -> FtResponse:
    """A styled 403 for a page the signed-in user may view around but not open (an operator on a
    create page), with the admin shell and a way back — instead of a bare "Forbidden"."""
    label, href = back
    page = await config_page(
        req,
        user,
        title,
        Card(
            Notice(
                Span("View only. ", cls="notice-strong"),
                "You can view the configuration but not change it: that needs the config.edit "
                "permission (administrators).",
                tone="info",
                icon="lock",
            ),
            Btn(label, icon="arrow-left", href=href),
            cls="cfg-narrow",
        ),
        active=active,
    )
    return FtResponse(page, status_code=403, headers=dict(NO_STORE))


# --------------------------------------------------------------------------- components
def Notice(
    *content: Any,
    tone: Literal["info", "ok", "warn", "danger"] = "info",
    icon: str | None = None,
    cls: str = "",
    **attrs: Any,
) -> Any:
    """An inline callout (warnings, read-only notes, "deleted" confirmations)."""
    default_icon = {"info": "info", "ok": "check-circle", "warn": "alert-triangle", "danger": "alert-circle"}
    return Div(
        Icon(icon or default_icon[tone]),
        Div(*content, cls="notice-body"),
        cls=" ".join(c for c in ("notice", f"notice-{tone}", cls) if c),
        role="status" if tone in ("info", "ok") else None,
        **attrs,
    )


def ReadOnlyNote() -> Any:
    return Notice(
        Span("View only. ", cls="notice-strong"),
        "Changing the configuration needs the config.edit permission (administrators).",
        tone="info",
        icon="lock",
    )


def short_message(issue: Issue) -> str:
    """The issue text without its ``"<control id>[ option 'x']: "`` prefix (shown next to the field)."""
    message = issue.message
    if issue.control_id:
        prefix = issue.control_id
        if issue.option_key:
            option_prefix = f"{prefix} option {issue.option_key!r}: "
            if message.startswith(option_prefix):
                return message[len(option_prefix) :]
        if message.startswith(f"{prefix}: "):
            return message[len(prefix) + 2 :]
    return message


def IssueList(issues: Sequence[Issue], *, short: bool = False, empty: str | None = None) -> Any:
    """Validation issues: icon + message + code chip, errors first."""
    if not issues:
        return P(Icon("check-circle"), Span(empty), cls="issues-empty") if empty else ""
    ordered = sorted(issues, key=lambda i: (i.severity is not Severity.ERROR, i.message))
    return Ul(
        *(
            Li(
                Icon("x-circle" if i.severity is Severity.ERROR else "alert-triangle"),
                Span(short_message(i) if short else i.message, cls="issue-text"),
                CodeChip(i.code),
                cls=f"issue issue-{i.severity.value}",
            )
            for i in ordered
        ),
        cls="issues",
        role="list",
    )
