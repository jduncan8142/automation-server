"""Markup pieces shared by the F2c admin pages (classes live in ``admin.css`` section F2c).

- :func:`DialogHost` — the page's one form dialog (``#sys-dialog``; htmx swaps a :func:`DialogForm`
  into ``#sys-dialog-body`` and ``admin-system.js`` opens it). :func:`confirm` is the shared
  ``admin._common.confirm_attrs``: every admin page has the same styled confirm dialog.
- :func:`RowMenu` / :func:`MenuItem` — a row's "more actions" menu: a native ``popover`` (top layer, so
  a scrolling table never clips it; light-dismiss and Escape for free) placed under its button by
  ``admin-system.js``.
- :func:`StatTile`, :func:`KeyValues`, :func:`Callout`, :func:`Avatar`, :func:`RefreshButton`.

Nothing renders a ``style=`` attribute; colours come from tokens or ``data-swatch`` (``admin-system.js``).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Final, Literal

from fasthtml.common import H2, Button, Dd, Dialog, Div, Dl, Dt, Form, P, Span

from automation_server.web.components.format import initials
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, IconBtn
from automation_server.web.pages.admin._common import confirm_attrs as confirm

__all__ = [
    "DIALOG_BODY",
    "Avatar",
    "Callout",
    "DialogForm",
    "DialogHost",
    "KeyValues",
    "MenuItem",
    "RefreshButton",
    "RowMenu",
    "StatTile",
    "confirm",
    "initials",
]

DIALOG_BODY: Final = "#sys-dialog-body"
"""htmx target of every "open a dialog" request (``ui.DialogHost``)."""

Tone = Literal["info", "ok", "warn", "danger"]
_CALLOUT_ICONS: Final = {
    "info": "info",
    "ok": "check-circle",
    "warn": "alert-triangle",
    "danger": "alert-circle",
}


def DialogHost() -> Any:
    """The form dialog (once per page; ``common.shell`` adds it)."""
    return Dialog(
        Div(id="sys-dialog-body", cls="sys-dialog-body"),
        id="sys-dialog",
        cls="dialog sys-dialog",
        aria_labelledby="sys-dialog-title",
    )


def DialogForm(
    title: str,
    *body: Any,
    action: str,
    submit: str,
    sub: str | None = None,
    icon: str | None = None,
    tone: Literal["primary", "danger"] = "primary",
    **attrs: Any,
) -> Any:
    """A form shown in ``#sys-dialog``: header (icon, title, one line), fields, Cancel + submit.

    It posts with htmx back into the dialog (a validation error re-renders it there); the success
    response retargets the page part it changed and closes the dialog (``common.hx_done``)."""
    head = Div(
        Span(Icon(icon), cls=f"sys-dialog-icon is-{tone}", aria_hidden="true") if icon else "",
        Div(
            H2(title, id="sys-dialog-title"),
            P(sub, cls="sys-dialog-sub") if sub else "",
            cls="sys-dialog-titles",
        ),
        IconBtn("x", label="Close", data_dialog_close=True, cls="sys-dialog-x"),
        cls="dialog-head sys-dialog-head",
    )
    return Form(
        head,
        Div(*body, cls="dialog-body sys-dialog-fields"),
        Div(
            Btn("Cancel", data_dialog_close=True),
            Btn(submit, variant=tone, type="submit"),
            cls="dialog-foot",
        ),
        method="post",
        action=action,
        hx_post=action,
        hx_target=DIALOG_BODY,
        hx_swap="innerHTML",
        hx_sync="this:drop",
        hx_disabled_elt="find button[type=submit]",
        cls="sys-dialog-form",
        **attrs,
    )


def RowMenu(menu_id: str, *items: Any, label: str = "More actions") -> tuple[Any, Any]:
    """The ``⋯`` button and its popover menu (see the module docstring)."""
    button = Button(
        Icon("ellipsis"),
        type="button",
        cls="icon-btn sys-menu-btn",
        popovertarget=menu_id,
        aria_label=label,
        title=label,
    )
    return button, Div(*items, id=menu_id, popover="auto", cls="menu sys-pop")


def MenuItem(
    label: str,
    icon: str,
    *,
    danger: bool = False,
    note: str | None = None,
    disabled: bool = False,
    **attrs: Any,
) -> Any:
    """One menu entry (a button carrying its own ``hx-*``). ``note`` explains a disabled entry (a
    tooltip on a disabled button is not shown)."""
    return Button(
        Icon(icon),
        Span(Span(label), Span(note, cls="sys-menu-note") if note else "", cls="sys-menu-text"),
        type="button",
        cls="menu-item sys-menu-item is-danger" if danger else "menu-item sys-menu-item",
        disabled=disabled,
        data_menu_item=True,
        **attrs,
    )


def StatTile(
    label: str,
    value: Any,
    *,
    sub: Any = None,
    icon: str | None = None,
    tone: Literal["ok", "warn", "danger", "accent"] | None = None,
    **attrs: Any,
) -> Any:
    """A summary tile (label, big value, one line under it); ``tone`` colours the icon and value."""
    return Div(
        Div(
            Span(Icon(icon), cls="sys-stat-icon", aria_hidden="true") if icon else "",
            Span(label, cls="sys-stat-label"),
            cls="sys-stat-head",
        ),
        Div(value, cls="sys-stat-value"),
        Div(sub, cls="sys-stat-sub") if sub is not None else "",
        cls=f"card sys-stat is-{tone}" if tone else "card sys-stat",
        **attrs,
    )


def KeyValues(rows: Iterable[tuple[str, Any]], *, cls: str = "") -> Any:
    """A definition list of label/value pairs."""
    return Dl(*(Div(Dt(k), Dd(v)) for k, v in rows), cls=f"sys-kv {cls}".strip())


def Callout(
    *content: Any, tone: Tone = "info", title: str | None = None, icon: str | None = None, **attrs: Any
) -> Any:
    """An inline notice: icon + optional bold title + text (never colour alone)."""
    return Div(
        Icon(icon or _CALLOUT_ICONS[tone]),
        Div(P(title, cls="sys-callout-title") if title else "", Div(*content, cls="sys-callout-text")),
        cls=f"sys-callout is-{tone}",
        **attrs,
    )


def Avatar(name: str) -> Any:
    """Initials in a circle (decorative)."""
    return Span(initials(name), cls="avatar sys-avatar", aria_hidden="true")


def RefreshButton(url: str, target: str, *, label: str = "Refresh") -> Any:
    """An icon button that re-fetches one card (``hx-get`` into ``target``, outerHTML)."""
    return IconBtn(
        "refresh-cw",
        label=label,
        hx_get=url,
        hx_target=target,
        hx_swap="outerHTML",
        hx_sync="this:drop",
        cls="sys-refresh",
    )
