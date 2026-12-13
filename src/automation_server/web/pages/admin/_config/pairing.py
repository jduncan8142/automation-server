""" "Pair a kiosk" (architecture §9.6) and the kiosk token table.

- :func:`PairDialogBody` fills the page's ``<dialog id="pair-dialog">`` after ``POST …/pair`` issued a
  code through ``auth.panels.issue_pairing_code``: the big 6-digit code, a 10-minute countdown
  (``admin-config.js`` runs it from ``data-seconds``; the server's TTL is the authority), instructions
  and a poller that refreshes the kiosk table every 3 s while the dialog is open and turns into a
  "Kiosk paired" confirmation when a token newer than the code appears, or into "code no longer valid"
  (:func:`PairEndedNotice`, answered with 286 so htmx stops polling) when the code was burned by too
  many wrong attempts or expired. Closing the dialog without a pairing cancels the unused code.
- :func:`KiosksCard` lists the panel's live tokens (created, last seen, IP, browser) with Revoke, which
  calls ``auth.panels.revoke_token`` — its revoke listener ends the kiosk's elevations and closes its
  sockets with 4401. For a panel in open or allowlist access (no pairing needed) it shows the address
  the panel's kiosk starts at instead (``/kiosk?panel=<slug>``; ``PANEL=<slug>`` in the kiosk
  launcher's ``kiosk.conf``), with a copy button.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, Final

from fasthtml.common import H2, B, Button, Code, Div, Form, Li, Ol, P, Span, Time, Ul

from automation_server.core.model import PanelAuthMode
from automation_server.db.repo import PanelTokenRecord
from automation_server.web.components.format import ago, user_agent_label
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card, EmptyState, StatusPill
from automation_server.web.pages.admin._config.common import AUTH_MODE_LABELS, Notice

__all__ = ["KiosksCard", "PairDialogBody", "PairEndedNotice", "PairedNotice"]

KIOSKS_ID: Final = "kiosks-card"


def _time(when: datetime | None, now: datetime) -> Any:
    if when is None:
        return Span("never", cls="muted")
    return Time(ago(when, now), datetime=when.isoformat(), title=when.strftime("%Y-%m-%d %H:%M:%S UTC"))


def KiosksCard(
    *,
    slug: str,
    tokens: Sequence[PanelTokenRecord],
    online: Collection[str],
    now: datetime,
    editable: bool,
    mode: PanelAuthMode,
    kiosk_url: str | None = None,
    local_only: bool = False,
) -> Any:
    """The panel's paired kiosks (swapped as a whole after revoke / while pairing).

    ``editable`` is whether the viewer may pair and revoke (``security.manage``); ``kiosk_url`` is the
    address a kiosk of this panel starts at (shown when the panel needs no pairing); ``local_only``: it
    is a loopback address (no network address is configured), so only its path is shown."""
    rows = []
    for token in tokens:
        is_online = token.id in online
        revoke = (
            Btn(
                "Revoke",
                variant="ghost",
                size="xs",
                icon="x-circle",
                cls="btn-danger-ghost",
                hx_post=f"/admin/panels/{slug}/tokens/{token.id}/revoke",
                hx_target=f"#{KIOSKS_ID}",
                hx_swap="outerHTML",
                hx_confirm=(
                    "Revoke this kiosk? It disconnects at once and needs a new pairing code to come back."
                ),
                data_confirm_title="Revoke kiosk",
                data_confirm_ok="Revoke",
                hx_disabled_elt="this",
            )
            if editable
            else ""
        )
        rows.append(
            Li(
                Div(
                    Span(Icon("tablet"), cls="kiosk-icon", aria_hidden="true"),
                    Div(
                        Span(
                            user_agent_label(token.user_agent),
                            cls="kiosk-name",
                            title=token.user_agent or None,
                        ),
                        Span(
                            token.last_ip or "address unknown",
                            " · ",
                            Code(token.id[:8], cls="token-id", title=f"Kiosk token {token.id}"),
                            cls="kiosk-sub",
                        ),
                        cls="kiosk-ident",
                    ),
                    StatusPill("Online", tone="ok", dot=True)
                    if is_online
                    else StatusPill("Offline", tone="off", icon="wifi-off"),
                    Span(revoke, cls="kiosk-actions") if editable else "",
                    cls="kiosk-head",
                ),
                Div(
                    Span(Span("Paired", cls="kv-key"), _time(token.created_at, now)),
                    Span(Span("Last seen", cls="kv-key"), _time(token.last_seen_at, now)),
                    cls="kiosk-meta",
                ),
                cls="kiosk-item",
            )
        )
    pairing = mode is PanelAuthMode.PAIRING
    table: Any = Ul(*rows, cls="kiosk-list", role="list", aria_label="Paired kiosks")
    if not rows:
        table = (
            EmptyState(
                "No kiosks paired",
                text="Pair a kiosk to let a wall panel open this page without signing in.",
                icon="tablet",
            )
            if pairing
            else ""
        )
    note: Any = ""
    address: Any = ""
    if not pairing:
        word = AUTH_MODE_LABELS[mode][0].lower()
        note = Notice(
            f"This panel uses {word} access, so pairing cookies are not checked. "
            "Switch Access to Pairing in Settings to use paired kiosks.",
            tone="warn",
            cls="card-notice",
        )
        if kiosk_url:
            open_mode = mode is PanelAuthMode.OPEN
            who = "Any kiosk on the network" if open_mode else "A kiosk at an allowed address"
            shown = f"/kiosk?panel={slug}" if local_only else kiosk_url
            where = " at this server's network address" if local_only else " there"
            address = Div(
                P(Span("Kiosk address", cls="kv-key"), cls="kiosk-address-label"),
                Div(
                    Code(shown, cls="kiosk-address-url"),
                    Button(
                        Icon("copy"),
                        type="button",
                        cls="icon-btn copy-btn",
                        data_copy=shown,
                        aria_label="Copy the kiosk address",
                        title="Copy",
                    ),
                    cls="kiosk-address-row",
                ),
                P(
                    f"{who} opens this panel{where} without pairing. With the kiosk launcher, set ",
                    Code(f"PANEL={slug}"),
                    " in its kiosk.conf.",
                    cls="hint",
                ),
                cls="kiosk-address",
            )
    online_count = sum(1 for t in tokens if t.id in online)
    return Card(
        note,
        address,
        table,
        title="Kiosks",
        sub=f"{len(tokens)} paired · {online_count} online" if tokens else "Paired devices",
        actions=Btn(
            "Pair a kiosk",
            size="xs",
            icon="key-round",
            hx_post=f"/admin/panels/{slug}/pair",
            hx_target="#pair-dialog",
            hx_swap="innerHTML",
            hx_disabled_elt="this",
        )
        if editable
        else None,
        flush=True,
        id=KIOSKS_ID,
        cls="kiosks-card",
    )


def PairedNotice() -> Any:
    """Replaces the dialog's poller (out of band) once a kiosk has paired."""
    return Div(
        Icon("check-circle"),
        Span(B("Kiosk paired."), " It now shows in the kiosk list."),
        id="pair-status",
        cls="pair-status is-done",
        role="status",
        hx_swap_oob="true",
        data_pair_ended="paired",
    )


def PairEndedNotice() -> Any:
    """Replaces the poller (out of band) when the code can no longer be used: it expired, was burned
    after too many wrong attempts at /pair (architecture §9.6), or was replaced from another window."""
    return Div(
        Icon("alert-triangle"),
        Span(
            B("This code no longer works."),
            " It expired or was cancelled after too many wrong attempts. Press “New code” to issue another.",
        ),
        id="pair-status",
        cls="pair-status is-ended",
        role="status",
        hx_swap_oob="true",
        data_pair_ended="expired",
    )


def PairDialogBody(
    *,
    panel_name: str,
    slug: str,
    code: str,
    ttl_seconds: int,
    issued_at: float,
    pair_url: str,
    mode: PanelAuthMode,
    local_only: bool = False,
) -> tuple[Any, ...]:
    """The content of ``#pair-dialog`` for a freshly issued code (``admin-config.js`` opens it).

    ``local_only``: ``pair_url`` is a loopback address (no network address is configured), so the steps
    say to use the server's network address instead."""
    minutes, seconds = divmod(max(0, ttl_seconds), 60)
    spoken = " ".join(code)
    warning: Any = ""
    if mode is not PanelAuthMode.PAIRING:
        warning = Notice(
            f"This panel uses {AUTH_MODE_LABELS[mode][0].lower()} access: a paired kiosk only counts "
            "once Access is set to Pairing.",
            tone="warn",
        )
    where: Any = Li("On the kiosk, open ", Code(pair_url), " (a kiosk started at /kiosk goes there itself).")
    if local_only:
        where = Li(
            "On the kiosk, open ",
            Code("/pair"),
            " at this server's network address (",
            Code(pair_url),
            " only works on the server itself).",
        )
    return (
        Div(
            Span(Icon("key-round"), cls="dialog-icon", aria_hidden="true"),
            Div(H2("Pair a kiosk", id="pair-title"), P(panel_name, cls="dialog-sub"), cls="dialog-titles"),
            Form(
                Button(Icon("x"), type="submit", cls="icon-btn", aria_label="Close", title="Close"),
                method="dialog",
                cls="dialog-close",
            ),
            cls="dialog-head",
        ),
        Div(
            warning,
            Div(
                Span(code[:3]),
                Span(code[3:]),
                cls="pair-code tnum",
                role="text",
                aria_label=f"Pairing code {spoken}",
                data_code=code,
            ),
            Div(
                Icon("timer"),
                Span("Expires in ", B(f"{minutes}:{seconds:02d}", data_countdown_text=True, cls="tnum")),
                Span(Span(cls="pair-bar-fill", data_countdown_bar=True), cls="pair-bar", aria_hidden="true"),
                cls="pair-timer",
                data_countdown=True,
                data_seconds=str(max(0, ttl_seconds)),
                data_total=str(max(1, ttl_seconds)),
            ),
            Ol(
                where,
                Li("Type the 6-digit code. It works once, for 10 minutes."),
                Li("The kiosk opens ", B(panel_name), " and stays paired until you revoke it."),
                cls="pair-steps",
            ),
            Div(
                Span(cls="spinner", aria_hidden="true"),
                Span("Waiting for the kiosk…"),
                id="pair-status",
                cls="pair-status",
                role="status",
                hx_get=f"/admin/panels/{slug}/kiosks?since={issued_at:.3f}",
                hx_trigger="every 3s",
                hx_target=f"#{KIOSKS_ID}",
                hx_swap="outerHTML",
            ),
            cls="dialog-body pair-body",
            data_cancel_url=f"/admin/panels/{slug}/pair/cancel",
        ),
        Div(
            Btn(
                "New code",
                icon="refresh-cw",
                hx_post=f"/admin/panels/{slug}/pair",
                hx_target="#pair-dialog",
                hx_swap="innerHTML",
                hx_disabled_elt="this",
            ),
            Form(Btn("Done", variant="primary", type="submit", autofocus=True), method="dialog"),
            cls="dialog-foot",
        ),
        Span(data_autoshow=True, hidden=True),
    )
