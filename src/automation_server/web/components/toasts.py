"""Toast notifications (custom; FastHTML's stock toaster hard-codes a 400 px width).

Every page shell (``layout.app_page`` / ``admin_page`` / ``kiosk_page``) already renders the one
:func:`ToastRegion` — pages must not add another. ``static/js/toasts.js`` shows and dismisses toasts.

Triggering a toast from a handler:

- **htmx response header** (preferred for admin forms): return ``toast_trigger("Saved", "success")``
  among the response parts (it is an ``HttpHeader``), or merge :func:`toast_headers` into a
  Starlette response. htmx fires a ``toast`` event; toasts.js renders it.
- **Out-of-band swap**: include :func:`Toast` in an htmx response; it is appended to ``#toasts``.
- **From JavaScript**: ``document.dispatchEvent(new CustomEvent("toast", {detail: {message, kind}}))``.

Kinds: ``info``, ``success``, ``warning``, ``error`` (errors use ``role="alert"`` and stay longer).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final, Literal

from fasthtml.common import Button, Div, Span
from fasthtml.core import HttpHeader

from automation_server.web.components.assets import static_url
from automation_server.web.components.icons import SPRITE_URL, Icon

__all__ = [
    "TOAST_EVENT",
    "TOAST_ICONS",
    "ToastItem",
    "ToastKind",
    "ToastRegion",
    "hx_trigger_value",
    "toast_headers",
    "toast_trigger",
]

ToastKind = Literal["info", "success", "warning", "error"]
TOAST_EVENT: Final = "toast"
TOAST_ICONS: Final[Mapping[str, str]] = {
    "info": "info",
    "success": "check-circle",
    "warning": "alert-triangle",
    "error": "x-circle",
}
MAX_MESSAGE: Final = 300


def ToastRegion(*, variant: Literal["admin", "kiosk"] = "admin") -> Any:
    """The live region toasts are appended to (rendered once per page by the shells).

    The kiosk region carries ``surface-kiosk`` itself (it is a sibling of the kiosk shell), so toasts
    use the Glass tokens. toasts.js shows at most three at once and folds repeats into a count.
    """
    return Div(
        id="toasts",
        cls="toasts toasts-kiosk surface-kiosk" if variant == "kiosk" else "toasts",
        role="status",
        aria_live="polite",
        data_toast_region=True,
        data_sprite=static_url(SPRITE_URL),
    )


def _kind(kind: str) -> ToastKind:
    return kind if kind in TOAST_ICONS else "info"  # type: ignore[return-value]


def ToastItem(message: str, kind: ToastKind = "info", *, timeout_ms: int | None = None) -> Any:
    """One toast element (what toasts.js builds client-side)."""
    k = _kind(kind)
    return Div(
        Icon(TOAST_ICONS[k]),
        Span(message[:MAX_MESSAGE], cls="toast-msg"),
        Button(Icon("x"), type="button", cls="toast-close", aria_label="Dismiss"),
        cls=f"toast toast-{k}",
        role="alert" if k == "error" else None,
        data_toast=True,
        data_timeout=str(timeout_ms) if timeout_ms else None,
    )


def _payload(message: str, kind: str, timeout_ms: int | None) -> dict[str, Any]:
    detail: dict[str, Any] = {"message": message[:MAX_MESSAGE], "kind": _kind(kind)}
    if timeout_ms:
        detail["timeout"] = int(timeout_ms)
    return detail


def hx_trigger_value(events: Mapping[str, Any]) -> str:
    """JSON for an ``HX-Trigger`` header (ASCII-only, so any message survives the header encoding)."""
    return json.dumps(dict(events), ensure_ascii=True, separators=(",", ":"))


def toast_trigger(message: str, kind: ToastKind = "info", *, timeout_ms: int | None = None) -> HttpHeader:
    """``HX-Trigger: {"toast": {...}}`` as a FastHTML response part."""
    return HttpHeader("HX-Trigger", hx_trigger_value({TOAST_EVENT: _payload(message, kind, timeout_ms)}))


def toast_headers(message: str, kind: ToastKind = "info", *, timeout_ms: int | None = None) -> dict[str, str]:
    """The same header as a dict, for Starlette responses (``Response(..., headers=...)``)."""
    return {"HX-Trigger": hx_trigger_value({TOAST_EVENT: _payload(message, kind, timeout_ms)})}
