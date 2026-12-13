"""Theme toggle (Light / System / Dark) and the on/off :func:`Switch`.

``static/js/theme.js`` handles toggle clicks (architecture §10.2):

- **app** toggles (``target="app"``: login, setup, pair, kiosk launcher, admin) apply the mode and
  write the ``as_theme_app`` cookie named by ``data-theme-cookie``;
- **panel** toggles (``target="panel"``, the advanced page and Admin → Panels previews) carry
  ``data-post-url="/panel/<slug>/theme"`` and POST the mode there as the form field ``mode``; they
  never write a cookie. On the advanced page (a kiosk page) the toggle also re-themes the page; on
  an app page such as Admin → Panels it is *remote*: it only changes its own pressed state and
  never touches the admin page's theme. **Handler contract:** store ``panels.theme``
  (``ControlService.set_panel_theme``), push ``theme`` to the panel's sockets, then answer 2xx
  (204 is fine). Never answer an unauthorized or expired request with a redirect *and* 2xx at the
  end of it: theme.js treats any redirect, and any non-2xx status, as "not saved" and reverts.

Markup contract read by theme.js: a ``[data-theme-toggle]`` group of ``button[data-theme-value]``
with ``aria-pressed``.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from fasthtml.common import Button, Div, Input, Label, Span

from automation_server.auth import THEME_APP_COOKIE
from automation_server.core.model import Theme, is_valid_slug
from automation_server.web.components.icons import Icon

__all__ = ["THEME_OPTIONS", "Switch", "ThemeToggle", "panel_theme_url"]

THEME_OPTIONS: Final[tuple[tuple[Theme, str, str], ...]] = (
    (Theme.LIGHT, "Light", "sun"),
    (Theme.SYSTEM, "System", "monitor"),
    (Theme.DARK, "Dark", "moon"),
)
"""``(mode, label, icon)`` in display order."""

ToggleVariant = Literal["icons", "labels", "kiosk"]


def panel_theme_url(slug: str) -> str:
    """``POST`` target of a panel's theme toggle (raises ``ValueError`` for a malformed slug)."""
    if not is_valid_slug(slug):
        raise ValueError(f"invalid panel slug {slug!r}")
    return f"/panel/{slug}/theme"


def _coerce(current: Theme | str) -> Theme:
    try:
        return Theme(current)
    except ValueError:
        return Theme.SYSTEM


def ThemeToggle(
    current: Theme | str,
    *,
    target: Literal["app", "panel"] = "app",
    panel_slug: str | None = None,
    variant: ToggleVariant | None = None,
    label: str = "Theme",
) -> Any:
    """Three-way segmented control with ``current`` pressed.

    ``variant``: ``icons`` (compact, admin top bar; the default for app toggles), ``labels`` (icon +
    word, admin forms) or ``kiosk`` (64 px stacked buttons; the default for panel toggles).
    ``panel_slug`` is required for ``target="panel"``.
    """
    mode = _coerce(current)
    shown: ToggleVariant = variant or ("kiosk" if target == "panel" else "icons")
    buttons = []
    for value, word, icon in THEME_OPTIONS:
        content = (Icon(icon), Span(word, cls="sr-only")) if shown == "icons" else (Icon(icon), Span(word))
        buttons.append(
            Button(
                *content,
                type="button",
                cls="seg-btn",
                data_theme_value=value.value,
                aria_pressed="true" if value is mode else "false",
                title=word if shown == "icons" else None,
            )
        )
    classes = {
        "icons": "seg seg-sm seg-icons theme-toggle",
        "labels": "seg theme-toggle",
        "kiosk": "seg seg-lg seg-stacked theme-toggle",
    }[shown]
    attrs: dict[str, Any] = {"data_theme_target": target}
    if target == "panel":
        if panel_slug is None:
            raise ValueError("a panel theme toggle needs panel_slug")
        attrs["data_panel"] = panel_slug
        attrs["data_post_url"] = panel_theme_url(panel_slug)
    else:
        attrs["data_theme_cookie"] = THEME_APP_COOKIE
    return Div(*buttons, role="group", aria_label=label, cls=classes, data_theme_toggle=True, **attrs)


def Switch(
    name: str,
    *,
    label: str,
    checked: bool = False,
    value: str = "on",
    disabled: bool = False,
    id: str | None = None,
    show_state: bool = False,
    **attrs: Any,
) -> Any:
    """An on/off switch: a native ``<input type=checkbox role=switch>`` (works in forms without JS).

    ``show_state`` adds an "On"/"Off" word that follows the checkbox (both words are rendered and
    CSS shows the one matching ``:checked``); use it where the state must be readable at a glance,
    not only from the thumb position.
    """
    field_id = id or f"sw-{name}"
    return Label(
        Input(
            type="checkbox",
            role="switch",
            cls="switch-input",
            id=field_id,
            name=name,
            value=value,
            checked=checked,
            disabled=disabled,
            **attrs,
        ),
        Span(cls="switch-track", aria_hidden="true"),
        Span(label, cls="switch-label"),
        Span(
            Span("On", cls="switch-state-on"),
            Span("Off", cls="switch-state-off"),
            cls="switch-state",
            aria_hidden="true",
        )
        if show_state
        else "",
        cls="switch",
        fr=field_id,
    )
