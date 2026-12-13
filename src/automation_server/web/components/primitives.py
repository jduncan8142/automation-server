"""Small shared building blocks: buttons, status pills, badges, cards, page headers, empty states.

Every component renders classes from ``static/css/components.css`` and never a ``style=`` attribute.
Status is always shape (icon or dot) plus a word, never colour alone.

Tone names used throughout: ``ok``, ``warn``, ``danger``, ``off`` (neutral/unknown), ``accent``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final, Literal, NamedTuple

from fasthtml.common import H1, H2, A, Button, Code, Div, Header, P, Section, Span

from automation_server.drivers.base import Health
from automation_server.web.components.icons import Icon

__all__ = [
    "HEALTH_PRESENTATION",
    "Badge",
    "Btn",
    "Card",
    "CodeChip",
    "EmptyState",
    "HealthPill",
    "HealthPresentation",
    "IconBtn",
    "LivePill",
    "LockChip",
    "PageHeader",
    "StatusPill",
    "Tone",
    "coerce_health",
    "health_presentation",
]

Tone = Literal["ok", "warn", "danger", "off", "accent"]
ButtonVariant = Literal["secondary", "primary", "ghost", "danger", "inverse"]
ButtonSize = Literal["xs", "sm", "md", "lg"]


class HealthPresentation(NamedTuple):
    """How a device :class:`~automation_server.drivers.base.Health` is shown: tone, icon, word."""

    tone: Tone
    icon: str
    word: str


HEALTH_PRESENTATION: Final[Mapping[Health, HealthPresentation]] = {
    Health.ONLINE: HealthPresentation("ok", "check-circle", "Online"),
    Health.DEGRADED: HealthPresentation("warn", "alert-triangle", "Degraded"),
    Health.OFFLINE: HealthPresentation("danger", "wifi-off", "Offline"),
    Health.ERROR: HealthPresentation("danger", "x-circle", "Error"),
    Health.UNKNOWN: HealthPresentation("off", "circle-dashed", "Connecting"),
    Health.DISABLED: HealthPresentation("off", "circle-dashed", "Disabled"),
}
"""Shared by kiosk chips and admin pills. ``panel.js`` gets it in the page model (``presentation``) and
``admin.js`` in the dashboard config, so a ``health`` message is shown with the same icon and word."""


def coerce_health(status: Health | str) -> Health:
    """A :class:`Health` for ``status``; unknown strings become ``Health.UNKNOWN``."""
    try:
        return Health(status)
    except ValueError:
        return Health.UNKNOWN


def health_presentation(status: Health | str) -> HealthPresentation:
    """Presentation for a health value (unknown strings are shown as ``Health.UNKNOWN``)."""
    return HEALTH_PRESENTATION[coerce_health(status)]


def _join(*classes: str | None) -> str:
    return " ".join(c for c in classes if c)


def Btn(
    label: str,
    *,
    variant: ButtonVariant = "secondary",
    size: ButtonSize = "md",
    icon: str | None = None,
    href: str | None = None,
    type: Literal["button", "submit", "reset"] = "button",
    block: bool = False,
    cls: str = "",
    **attrs: Any,
) -> Any:
    """A button (or a link styled as one when ``href`` is given)."""
    classes = _join(
        "btn",
        None if variant == "secondary" else f"btn-{variant}",
        None if size == "md" else f"btn-{size}",
        "btn-block" if block else None,
        cls,
    )
    content = (Icon(icon), Span(label)) if icon else (Span(label),)
    if href is not None:
        return A(*content, href=href, cls=classes, **attrs)
    return Button(*content, type=type, cls=classes, **attrs)


def IconBtn(icon: str, *, label: str, size: Literal["md", "lg"] = "md", cls: str = "", **attrs: Any) -> Any:
    """An icon-only button; ``label`` is its accessible name (and tooltip)."""
    classes = _join("icon-btn", "icon-btn-lg" if size == "lg" else None, cls)
    return Button(
        Icon(icon), type=attrs.pop("type", "button"), cls=classes, aria_label=label, title=label, **attrs
    )


def StatusPill(
    text: str, *, tone: Tone = "off", icon: str | None = None, dot: bool = False, **attrs: Any
) -> Any:
    """Admin status pill ("Online", "Degraded", "Valid"): icon or dot plus a word."""
    mark = Icon(icon) if icon else (Span(cls="dot", aria_hidden="true") if dot else "")
    return Span(mark, text, cls=_join("pill", f"pill-{tone}", attrs.pop("cls", "")), **attrs)


def HealthPill(status: Health | str, *, text: str | None = None) -> Any:
    """A :func:`StatusPill` for a device health value."""
    value = coerce_health(status).value
    shown = HEALTH_PRESENTATION[Health(value)]
    if shown.tone == "ok":
        return StatusPill(text or shown.word, tone="ok", dot=True, data_status=value)
    return StatusPill(text or shown.word, tone=shown.tone, icon=shown.icon, data_status=value)


BadgeTone = Literal["neutral", "warn", "danger", "accent"]


def Badge(
    text: str | int, *, tone: BadgeTone = "neutral", icon: str | None = None, label: str | None = None
) -> Any:
    """A count badge; ``label`` gives screen readers the meaning ("2 devices degraded").

    The label is visually hidden text (``aria-label`` on a plain ``<span>`` is not announced).
    """
    classes = "badge" if tone == "neutral" else f"badge badge-{tone}"
    value: tuple[Any, ...] = (
        (Span(str(text), aria_hidden="true"), Span(label, cls="sr-only")) if label else (str(text),)
    )
    return Span(Icon(icon) if icon else "", *value, cls=classes, title=label)


def CodeChip(code: str, *, tone: Literal["neutral", "good", "warn", "bad"] = "neutral") -> Any:
    """An audit action code (``control_command``, ``pin_ok``, ``pin_fail``)."""
    return Code(code, cls="code-chip" if tone == "neutral" else f"code-chip code-chip-{tone}")


def LivePill(live: bool = True, *, text: str | None = None) -> Any:
    """The admin top-bar LIVE indicator; ``admin.js`` flips ``data-live`` when ``/ws/admin`` drops."""
    word = text or ("LIVE" if live else "OFFLINE")
    return Span(
        Span(cls="dot", aria_hidden="true"),
        Span(word, cls="live-pill-label"),
        cls="live-pill",
        data_live="on" if live else "off",
        role="status",
        title="Receiving live updates" if live else "Live updates are not connected",
    )


def LockChip(text: str) -> Any:
    """The kiosk "Max 0 dB" chip next to a capped fader."""
    return Span(Icon("lock"), Span(text), cls="lock-chip")


def Card(
    *content: Any,
    title: str | None = None,
    sub: str | None = None,
    actions: Any = None,
    glass: bool = False,
    flush: bool = False,
    title_id: str | None = None,
    cls: str = "",
    **attrs: Any,
) -> Any:
    """A card with an optional header (title, one-line sub, actions on the right).

    Inside ``.surface-kiosk`` every card takes the glass look; ``glass=True`` forces it elsewhere.
    """
    head = ""
    if title is not None:
        head = Header(
            H2(title, id=title_id),
            Span(sub, cls="card-sub") if sub else "",
            Div(actions, cls="card-actions") if actions is not None else "",
            cls="card-head",
        )
    body = Div(*content, cls="card-body is-flush" if flush else "card-body") if content else ""
    return Section(
        head,
        body,
        cls=_join("card", "card-glass" if glass else None, cls),
        aria_labelledby=title_id if title is not None and title_id else None,
        **attrs,
    )


def PageHeader(title: str, *, summary: str | None = None, actions: Any = None) -> Any:
    """Admin page header: title, one-line summary, primary actions on the right."""
    return Div(
        Div(H1(title), P(summary, cls="page-summary") if summary else "", cls="page-head-text"),
        Div(actions, cls="page-actions") if actions is not None else "",
        cls="page-head",
    )


def EmptyState(
    title: str, *, text: str | None = None, icon: str = "circle-dashed", actions: Any = None
) -> Any:
    """A friendly "nothing here yet" block."""
    return Div(
        Span(Icon(icon), cls="empty-icon", aria_hidden="true"),
        P(title, cls="empty-title"),
        P(text, cls="empty-text") if text else "",
        Div(actions, cls="empty-actions") if actions is not None else "",
        cls="empty",
    )
