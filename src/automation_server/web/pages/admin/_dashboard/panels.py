"""The Dashboard's Connected panels card: live sockets and offline kiosks per panel."""

from __future__ import annotations

from typing import Any

from fasthtml.common import H2, Div, Header, Section, Span

from automation_server.core.model import PanelAuthMode
from automation_server.core.model import Section as PanelSection
from automation_server.live.hub import Connection
from automation_server.services import Services
from automation_server.web.components.format import ago_seconds, user_agent_label
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, StatusPill
from automation_server.web.components.tables import DataTable
from automation_server.web.pages.admin._dashboard.common import DbView


# =========================================================================== panels
def _panel_rows(svc: Services, db: DbView, now: float) -> tuple[list[list[Any]], int]:
    site = svc.controls.site
    conns_by_panel: dict[str, list[Connection]] = {}
    for conn in svc.hub.connections(kind="panel"):
        conns_by_panel.setdefault(conn.panel_slug or "", []).append(conn)
    rows: list[list[Any]] = []
    online = 0
    for panel in site.panels:
        conns = sorted(conns_by_panel.get(panel.slug, []), key=lambda c: c.connected_at)
        mode = panel.auth_mode or db.default_mode
        if conns:
            online += 1
        for conn in conns:
            elevated = conn.section is PanelSection.ADVANCED and conn.elev_hash is not None
            stale = bool(conn.build) and conn.build != svc.build
            rows.append(
                [
                    (
                        Span(panel.name, cls="cell-main"),
                        Span(user_agent_label(conn.user_agent), cls="cell-sub"),
                    ),
                    (
                        Span(conn.ip or "—", cls="mono"),
                        Span(
                            conn.build or "—",
                            cls="cell-sub mono is-stale" if stale else "cell-sub mono",
                            title="Older build: the kiosk reloads when it reconnects" if stale else None,
                        ),
                    ),
                    (
                        StatusPill("Online", tone="ok", dot=True),
                        Span(Icon("lock-open"), "Advanced", cls="cell-sub dash-elev")
                        if elevated
                        else Span(
                            ago_seconds(now - conn.connected_at),
                            cls="cell-sub",
                            title=f"Connected {ago_seconds(now - conn.connected_at)}",
                        ),
                    ),
                ]
            )
        if not conns:
            panel_id = db.panel_ids.get(panel.slug)
            tokens = db.tokens.get(panel_id, ()) if panel_id is not None else ()
            token_seen = max((t.last_seen_at for t in tokens if t.last_seen_at), default=None)
            seen = token_seen.timestamp() if token_seen is not None else None
            last_ip = next(
                (
                    t.last_ip
                    for t in sorted(tokens, key=lambda t: t.last_seen_at or t.created_at, reverse=True)
                    if t.last_ip
                ),
                None,
            )
            here = svc.hub.panel_last_seen(panel.slug)  # recorded by the hub, dashboard open or not
            if here is not None and (seen is None or here[0] >= seen):
                seen, last_ip = here[0], here[1] or last_ip
            if seen is not None:
                status = f"seen {ago_seconds(now - seen)}"
            elif mode is PanelAuthMode.PAIRING and not tokens:
                status = "no kiosk paired"
            else:
                status = "not connected"
            rows.append(
                [
                    (Span(panel.name, cls="cell-main"), Span(f"{mode.value.title()} mode", cls="cell-sub")),
                    (Span(last_ip or "—", cls="mono"), Span("—", cls="cell-sub mono")),
                    (StatusPill("Offline", tone="off", icon="x-circle"), Span(status, cls="cell-sub")),
                ]
            )
    return rows, online


def panels_card(svc: Services, db: DbView, *, can_edit: bool = False) -> Any:
    now = svc.clock.time()
    rows, online = _panel_rows(svc, db, now)
    total = len(svc.controls.site.panels)
    return Section(
        Header(
            H2("Connected panels", id="dash-panels-title"),
            Span(f"{online} of {total} online", cls="card-sub"),
            Div(Btn("Manage", variant="ghost", size="xs", href="/admin/panels"), cls="card-actions")
            if can_edit
            else "",
            cls="card-head",
        ),
        DataTable(
            ["Panel", "Address · build", "Status"],
            rows,
            caption="Connected panels",
            caption_hidden=True,
            empty="No panels configured",
            empty_text="Create one under Operate → Panels, then pair a kiosk from its page.",
            cls="dash-table",
        ),
        id="dash-panels",
        cls="card dash-panels",
        aria_labelledby="dash-panels-title",
        hx_get="/admin/dashboard/panels",
        hx_trigger="dash:presence from:body delay:300ms",
        hx_swap="outerHTML",
    )
