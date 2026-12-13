"""Shared pieces of the admin Dashboard cards: the DB read, the audit tail, clock text, mute pairs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from automation_server.core.model import ControlKind, PanelAuthMode, SiteConfig
from automation_server.db.repo import AuditRecord, PanelTokenRecord
from automation_server.services import Services

ACTIVITY_ROWS: Final = 8


def local_clock(ts: float | datetime) -> tuple[str, str]:
    """``("19:42:08", ISO-8601)`` in the server's local time (admin.js re-renders in the browser's)."""
    moment = ts if isinstance(ts, datetime) else datetime.fromtimestamp(ts).astimezone()
    local = moment.astimezone()
    return local.strftime("%H:%M:%S"), local.isoformat(timespec="seconds")


def mute_pairs(site: SiteConfig) -> dict[str, str]:
    """Level control id → its paired mute control id (from panel placements; mutes only)."""
    pairs: dict[str, str] = {}
    controls = site.controls_by_id()
    for panel in site.panels:
        for placement in panel.placements:
            mute = controls.get(placement.mute) if placement.mute else None
            level = controls.get(placement.control)
            if mute is not None and level is not None and mute.kind is ControlKind.MUTE:
                pairs.setdefault(level.id, mute.id)
    return pairs


# =========================================================================== data
@dataclass(frozen=True, slots=True)
class DbView:
    """What the dashboard needs from the DB (read in one worker-thread hop)."""

    users: int
    default_mode: PanelAuthMode
    tokens: Mapping[int, Sequence[PanelTokenRecord]]
    panel_ids: Mapping[str, int]
    audit: Sequence[AuditRecord]
    usernames: frozenset[str] = frozenset()


def audit_tail(svc: Services) -> tuple[list[AuditRecord], frozenset[str]]:
    """The newest :data:`ACTIVITY_ROWS` audit rows by **time** (worker thread).

    Rows are numbered in write order, and a coalesced slider command is written when the drag settles
    with the time it started, so a few more are read and sorted by timestamp. Also the usernames that
    exist, so a failed sign-in with a mistyped (perhaps secret) name is never shown."""
    rows = svc.repo.query_audit(limit=ACTIVITY_ROWS * 2)
    rows.sort(key=lambda r: (r.ts, r.id or 0), reverse=True)
    return rows[:ACTIVITY_ROWS], frozenset(u.username for u in svc.repo.list_users())


def read_db(svc: Services, *, audit: bool = True, panels: bool = True) -> DbView:
    repo = svc.repo
    records = repo.list_panel_records() if panels else []
    tokens: dict[int, list[PanelTokenRecord]] = {}
    if panels:
        for token in repo.list_panel_tokens():
            tokens.setdefault(token.panel_id, []).append(token)
    rows, usernames = audit_tail(svc) if audit else ([], frozenset())
    return DbView(
        users=repo.count_users(),
        default_mode=PanelAuthMode(repo.get_setting("panel.auth_mode")),
        tokens=tokens,
        panel_ids={r.slug: r.id for r in records},
        audit=rows,
        usernames=usernames,
    )
