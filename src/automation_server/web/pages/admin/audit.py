"""``/admin/audit``: the audit log (permission ``status.view``; architecture §9.8, §11.5).

Filters (query string, so a filtered view is a shareable link): ``actor`` (actor type), ``action`` (one
code, a comma-separated list of codes, or a prefix ending in ``*`` such as ``login_*``), ``target``
(exact), ``q`` (free text over action, target, actor and detail), ``since`` / ``until`` (dates in the
server's time zone, both inclusive). Action-code chips apply the common groups in one click.

Pagination is by cursor (``Repo.query_audit(before_id=...)``, newest first): ``before`` is the cursor of
this page and ``prev`` the cursors of the pages before it, so "Newer" works without an offset scan.
Filtering, chips and paging swap ``#audit-view`` with htmx and push the URL; without JavaScript they are
plain links and a GET form. Every query value is untrusted: cursors are 1-18 ASCII digits (anything else
is ignored), dates must be ``YYYY-MM-DD`` between 1970 and 9998, and an invalid date is shown back in
its field with the error instead of a server error.

``POST /admin/audit/export`` (a form carrying the filters, so it passes the Origin check like every
state change; architecture §9.7) downloads every matching row (newest first, at most :data:`CSV_MAX`) as
CSV; the download itself is audited (``audit_exported``). A cell that a spreadsheet would run as a
formula — its first non-blank character is ``=``, ``+``, ``-``, ``@`` or a full-width form of one, or it
starts with a tab or line break — is prefixed with ``'``.

Details show a one-line summary (keys in words, ``{added, changed, removed}`` counts as ``+1 ~0 −0``);
whenever that summary shortened anything, the row expands to the full JSON.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Final
from urllib.parse import urlencode

import anyio
from fasthtml.common import A, Datalist, Details, Div, Form, Input, Nav, Option, Pre, Span, Summary
from fasthtml.core import APIRouter as UIRouter
from starlette.datastructures import QueryParams
from starlette.requests import Request
from starlette.responses import Response

from automation_server.audit import ACTION_GROUP_ORDER, ACTIONS
from automation_server.auth.guards import NO_STORE
from automation_server.auth.permissions import Permission
from automation_server.auth.sessions import UserSession
from automation_server.clock import utc_iso
from automation_server.core.model import ActorType
from automation_server.db.repo import AuditRecord
from automation_server.services import services
from automation_server.web.components.forms import FormActions, Select, TextInput
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card, CodeChip
from automation_server.web.components.tables import DataTable
from automation_server.web.pages.admin._system.common import (
    audit,
    guard,
    guard_async,
    is_htmx,
    local_text,
    shell,
)

__all__ = [
    "ACTION_GROUPS",
    "CSV_MAX",
    "PAGE_SIZE",
    "AuditFilters",
    "AuditView",
    "action_tone",
    "csv_cell",
    "detail_summary",
    "router",
]

router = UIRouter()

PAGE: Final = "/admin/audit"
EXPORT: Final = "/admin/audit/export"
VIEW_ID: Final = "audit-view"
PAGE_SIZE: Final = 50
CSV_MAX: Final = 10_000
_BATCH: Final = 1000
_MAX_STACK: Final = 40
_ACTION_RE: Final = re.compile(r"^(?:[a-z0-9_.-]{1,64}\*?|[a-z0-9_.-]{1,64}(?:,[a-z0-9_.-]{1,64}){1,19})$")
_CURSOR_RE: Final = re.compile(r"[0-9]{1,18}")
_DATE_RE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_YEARS: Final = (1970, 9998)
_FORMULA_TRIGGERS: Final = frozenset("=+-@\uff1d\uff0b\uff0d\uff20")
_LINE_START: Final = ("\t", "\r", "\n")
_COUNT_KEYS: Final = (("added", "+"), ("changed", "~"), ("removed", "\u2212"))

ACTION_GROUPS: Final[tuple[tuple[str, str], ...]] = (
    ("All", ""),
    *(
        (group, ",".join(code for code, info in ACTIONS.items() if info.group == group))
        for group in ACTION_GROUP_ORDER
    ),
)
"""The chips above the table: ``(label, action filter)``, one per group of the action registry
(``automation_server.audit.ACTIONS``), so every recorded code is under exactly one chip."""

KNOWN_ACTIONS: Final = tuple(ACTIONS)
"""Suggestions for the action field (a ``<datalist>``; any code can be typed)."""

_ACTOR_ICONS: Final = {
    ActorType.USER: "user",
    ActorType.PANEL: "tablet",
    ActorType.API: "link",
    ActorType.SYSTEM: "cpu",
    ActorType.DEVICE: "server",
}
RESERVED_ACTORS: Final = frozenset({ActorType.API})
"""Actor types the schema reserves but v1 never records: JSON API calls are made with a signed-in user's
session and audited as that user (``detail.conn = "api"``; architecture §6.5), and API tokens arrive in
v1.1. The Actor filter leaves them out (a URL may still ask for them). Devices record their status
changes (``device_health``)."""


def action_tone(action: str) -> str:
    """The code-chip tone for an action: ``bad`` (failures), ``good``, ``warn`` or ``neutral``."""
    info = ACTIONS.get(action)
    if info is not None:
        return info.tone
    if action.endswith("_fail"):
        return "bad"
    return "good" if action.endswith("_ok") else "neutral"


# --------------------------------------------------------------------------- filters
def _date(raw: str) -> date | None:
    """A ``YYYY-MM-DD`` date in the supported years (the bounds of a query must convert to UTC)."""
    if not _DATE_RE.fullmatch(raw):
        return None
    try:
        day = date.fromisoformat(raw)
        _local_midnight(day)
        _local_midnight(day + timedelta(days=1))
    except (ValueError, OverflowError, OSError):
        return None
    return day if _YEARS[0] <= day.year <= _YEARS[1] else None


def _cursor(raw: str) -> int | None:
    """An audit row id from the URL (1-18 ASCII digits, so it always fits SQLite), else None."""
    return int(raw) if _CURSOR_RE.fullmatch(raw) and int(raw) > 0 else None


def _local_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min).astimezone()  # naive → the server's local zone


@dataclass(frozen=True, slots=True)
class AuditFilters:
    actor: str = ""
    action: str = ""
    target: str = ""
    q: str = ""
    since: date | None = None
    until: date | None = None
    before: int | None = None
    prev: tuple[int, ...] = ()
    """Cursors of the earlier pages (0 = the first page)."""
    errors: Mapping[str, str] = field(default_factory=dict)
    since_text: str = ""
    until_text: str = ""
    """What was typed into the date fields (shown again, also when invalid)."""

    @classmethod
    def from_query(cls, params: QueryParams | Mapping[str, str]) -> AuditFilters:
        errors: dict[str, str] = {}
        actor = str(params.get("actor", "")).strip()
        if actor and actor not in {a.value for a in ActorType}:
            errors["actor"] = "Unknown actor type."
            actor = ""
        action = str(params.get("action", "")).strip().lower().replace(" ", "")
        if action and not _ACTION_RE.fullmatch(action):
            errors["action"] = "Use an action code, codes separated by commas, or a prefix like login_*."
            action = ""
        target = str(params.get("target", "")).strip()[:256]
        q = str(params.get("q", "")).strip()[:200]
        since_raw = str(params.get("since", "")).strip()[:10]
        until_raw = str(params.get("until", "")).strip()[:10]
        since, until = _date(since_raw) if since_raw else None, _date(until_raw) if until_raw else None
        bad_date = f"Use a date like 2026-10-18, between {_YEARS[0]} and {_YEARS[1]}."
        if since_raw and since is None:
            errors["since"] = bad_date
        if until_raw and until is None:
            errors["until"] = bad_date
        if since and until and since > until:
            errors["until"] = "The end date is before the start date."
            until = None
        before = _cursor(str(params.get("before", "")))
        prev = tuple(
            0 if p == "0" else n
            for p in str(params.get("prev", ""))[:800].split(".")
            if p == "0" or (n := _cursor(p)) is not None
        )[-_MAX_STACK:]
        return cls(
            actor,
            action,
            target,
            q,
            since,
            until,
            before,
            prev if before else (),
            errors,
            since_text=since_raw,
            until_text=until_raw,
        )

    @property
    def active(self) -> bool:
        return bool(self.actor or self.action or self.target or self.q or self.since or self.until)

    @property
    def page(self) -> int:
        return len(self.prev) + 1 if self.before else 1

    def query_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for ``Repo.query_audit`` (without the cursor and limit)."""
        action: str | list[str] | None = None
        if self.action:
            action = self.action.split(",") if "," in self.action else self.action
        return {
            "actor_type": self.actor or None,
            "action": action,
            "target": self.target or None,
            "search": self.q or None,
            "since": _local_midnight(self.since) if self.since else None,
            "until": _local_midnight(self.until + timedelta(days=1)) if self.until else None,
        }

    def params(self, *, cursor: bool = True) -> dict[str, str]:
        out = {
            "actor": self.actor,
            "action": self.action,
            "target": self.target,
            "q": self.q,
            "since": self.since.isoformat() if self.since else "",
            "until": self.until.isoformat() if self.until else "",
        }
        if cursor and self.before:
            out["before"] = str(self.before)
            if self.prev:
                out["prev"] = ".".join(str(p) for p in self.prev)
        return {k: v for k, v in out.items() if v}

    def url(self, base: str = PAGE, *, cursor: bool = True, **changes: Any) -> str:
        query = urlencode((replace(self, **changes) if changes else self).params(cursor=cursor))
        return f"{base}?{query}" if query else base

    def first_page(self, **changes: Any) -> str:
        return self.url(cursor=False, before=None, prev=(), **changes)

    def older(self, last_id: int) -> str:
        return self.url(before=last_id, prev=(*self.prev, self.before or 0)[-_MAX_STACK:])

    def newer(self) -> str | None:
        if not self.before:
            return None
        if not self.prev or self.prev[-1] == 0:
            return self.first_page()
        return self.url(before=self.prev[-1], prev=self.prev[:-1])


# --------------------------------------------------------------------------- rendering
def _key_text(key: Any) -> str:
    """``elevations_ended`` → ``elevations ended``."""
    return str(key).replace("_", " ")


def _plain(value: Any) -> str:
    """A value in words: nested values as compact JSON, booleans as yes/no."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None:
        return "none"
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping | list | tuple):
        return json.dumps(value, separators=(",", ":"), default=str)
    return str(value)


def _full_text(value: Any) -> str:
    if isinstance(value, Mapping):
        if not value:
            return "none"
        keys = {k for k, _ in _COUNT_KEYS}
        if set(value) <= keys and all(type(v) is int for v in value.values()):
            return " ".join(f"{sign}{value[k]}" for k, sign in _COUNT_KEYS if k in value)
        return ", ".join(f"{_key_text(k)}: {_plain(v)}" for k, v in value.items())
    if isinstance(value, list | tuple):
        return ", ".join(_plain(v) for v in value) if value else "none"
    return _plain(value)


def _value_text(value: Any, limit: int = 48) -> tuple[str, bool]:
    """``(text, shortened)``: a detail value in words, cut at ``limit`` characters."""
    text = _full_text(value)
    return (text, False) if len(text) <= limit else (text[: limit - 1] + "…", True)


def detail_summary(detail: Mapping[str, Any]) -> tuple[str, bool]:
    """A one-line summary of an audit ``detail`` and whether the full JSON is worth expanding (more
    than the summary shows, or anything in it shortened)."""
    if not detail:
        return "", False
    changes = detail.get("changes")
    shortened = False
    if isinstance(changes, Mapping) and changes:
        parts = []
        for key, change in list(changes.items())[:3]:
            if isinstance(change, Mapping) and {"from", "to"} <= set(change):
                old, cut_old = _value_text(change["from"], 24)
                new, cut_new = _value_text(change["to"], 24)
                parts.append(f"{key}: {old} → {new}")  # setting and field names stay as they are
                shortened |= cut_old or cut_new
            else:
                text, cut = _value_text(change, 32)
                parts.append(f"{key}: {text}")
                shortened |= cut
        rest = [k for k in detail if k != "changes"]
        return "; ".join(parts), shortened or len(changes) > 3 or bool(rest)
    items = list(detail.items())
    parts = []
    for key, value in items[:4]:
        text, cut = _value_text(value)
        parts.append(f"{_key_text(key)} {text}")
        shortened |= cut
    text = " · ".join(parts)
    expandable = shortened or len(items) > 4 or len(text) > 160
    return (text if len(text) <= 160 else text[:159] + "…"), expandable


def _when(record: AuditRecord, today: date) -> Any:
    local = record.ts.astimezone()
    day = local.date()
    label = "Today" if day == today else "Yesterday" if day == today - timedelta(days=1) else day.isoformat()
    return Div(
        Span(local.strftime("%H:%M:%S"), cls="cell-main tnum"),
        Span(label, cls="cell-sub"),
        title=local_text(record.ts, seconds=True),
    )


def _row(record: AuditRecord, today: date) -> list[Any]:
    summary, expandable = detail_summary(record.detail)
    pretty = json.dumps(dict(record.detail), indent=2, sort_keys=True, default=str) if expandable else ""
    details = (
        Details(
            Summary(
                Icon("chevron-right", cls="icon sys-detail-chev"),
                Span(summary, cls="sys-detail-text"),
                title="Show the full detail",
            ),
            Pre(pretty, cls="sys-code"),
            cls="sys-detail",
        )
        if expandable
        else Span(summary, cls="sys-detail-text")
        if summary
        else Span("—", cls="faint")
    )
    actor_type = ActorType(record.actor_type)
    return [
        _when(record, today),
        CodeChip(record.action, tone=action_tone(record.action)),  # type: ignore[arg-type]
        Div(
            Span(
                Icon(_ACTOR_ICONS.get(actor_type, "circle")),
                Span(record.actor_id or actor_type.value),
                cls="sys-actor",
                title=f"{actor_type.value} {record.actor_id or ''}".strip(),
            ),
            Span(record.ip, cls="cell-sub mono") if record.ip else "",
        ),
        Span(record.target or "—", cls="sys-target" if record.target else "faint"),
        details,
    ]


def _nav(url: str) -> dict[str, Any]:
    return {
        "href": url,
        "hx_get": url,
        "hx_target": f"#{VIEW_ID}",
        "hx_swap": "outerHTML",
        "hx_push_url": "true",
    }


def _filters_form(filters: AuditFilters) -> Any:
    errors = filters.errors
    shown = [a for a in ActorType if a not in RESERVED_ACTORS or a.value == filters.actor]
    actors = [("", "Any actor"), *((a.value, a.value.capitalize()) for a in shown)]
    return Form(
        Div(
            Select("actor", label="Actor", options=actors, value=filters.actor, error=errors.get("actor")),
            TextInput(
                "action",
                label="Action",
                value=filters.action,
                list="audit-actions",
                placeholder="e.g. login_*",
                autocomplete="off",
                spellcheck="false",
                error=errors.get("action"),
            ),
            TextInput(
                "target",
                label="Target",
                value=filters.target,
                placeholder="e.g. main",
                autocomplete="off",
            ),
            TextInput(
                "q",
                label="Text",
                value=filters.q,
                type="search",
                placeholder="Any text",
                autocomplete="off",
            ),
            TextInput(
                "since",
                label="From",
                type="date",
                value=filters.since_text,
                error=errors.get("since"),
            ),
            TextInput(
                "until",
                label="To",
                type="date",
                value=filters.until_text,
                error=errors.get("until"),
            ),
            cls="sys-filter-fields",
        ),
        Datalist(*(Option(value=a) for a in KNOWN_ACTIONS), id="audit-actions"),
        Div(
            _chips(filters),
            FormActions(
                A("Reset", cls="btn btn-ghost", **_nav(PAGE)) if filters.active else "",
                Btn("Apply filters", variant="primary", type="submit", icon="search"),
            ),
            cls="sys-filter-foot",
        ),
        method="get",
        action=PAGE,
        hx_get=PAGE,
        hx_target=f"#{VIEW_ID}",
        hx_swap="outerHTML",
        hx_push_url="true",
        cls="sys-filters",
        role="search",
        aria_label="Filter the audit log",
    )


def _chips(filters: AuditFilters) -> Any:
    return Nav(
        *(
            A(
                label,
                cls="sys-chip",
                aria_current="true" if filters.action == action else None,
                **_nav(filters.first_page(action=action)),
            )
            for label, action in ACTION_GROUPS
        ),
        cls="sys-chips",
        aria_label="Quick action filters",
    )


def AuditView(filters: AuditFilters, records: Sequence[AuditRecord], has_more: bool, today: date) -> Any:
    shown = records[:PAGE_SIZE]
    first = (filters.page - 1) * PAGE_SIZE + 1
    sub = f"Entries {first}–{first + len(shown) - 1}, newest first" if shown else "No entries"
    newer = filters.newer()
    pager = Div(
        A(Icon("chevron-left"), Span("Newer"), cls="btn btn-sm", **_nav(newer))
        if newer
        else Span(Icon("chevron-left"), Span("Newer"), cls="btn btn-sm", aria_disabled="true"),
        Span(f"Page {filters.page}", cls="sys-page-no"),
        A(Span("Older"), Icon("chevron-right"), cls="btn btn-sm", **_nav(filters.older(shown[-1].id or 0)))
        if has_more and shown
        else Span(Span("Older"), Icon("chevron-right"), cls="btn btn-sm", aria_disabled="true"),
        cls="sys-pager",
    )
    table = DataTable(
        ["Time", "Action", "Actor", "Target", "Details"],
        [_row(r, today) for r in shown],
        caption="Audit log entries",
        caption_hidden=True,
        empty="No matching entries" if filters.active else "The audit log is empty",
        empty_text="Try a wider date range or fewer filters." if filters.active else None,
        cls="sys-audit-table",
    )
    return Div(
        Card(_filters_form(filters), cls="sys-card sys-filter-card"),
        Card(
            table,
            pager if shown and (has_more or newer) else "",
            title="Entries",
            sub=sub,
            actions=Form(
                *(Input(type="hidden", name=k, value=v) for k, v in filters.params(cursor=False).items()),
                Btn("Download CSV", size="sm", icon="download", type="submit"),
                method="post",
                action=EXPORT,
                cls="sys-export-form",
            ),
            flush=True,
            cls="sys-card",
        ),
        id=VIEW_ID,
        cls="sys-stack",
    )


# --------------------------------------------------------------------------- routes
@router(PAGE, methods=["get"], name="admin_audit")
def audit_page(req: Request) -> Any:
    user = guard(req, Permission.STATUS_VIEW)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    filters = AuditFilters.from_query(req.query_params)
    records = svc.repo.query_audit(**filters.query_kwargs(), before_id=filters.before, limit=PAGE_SIZE + 1)
    today = svc.clock.now().astimezone().date()
    view = AuditView(filters, records, len(records) > PAGE_SIZE, today)
    if is_htmx(req):
        return view
    return shell(
        req,
        user,
        "Audit log",
        view,
        active="audit",
        summary="Who did what, when: sign-ins, PIN use, configuration changes and control commands",
    )


def csv_cell(value: Any) -> str:
    """A CSV cell that a spreadsheet will not evaluate as a formula (see the module docstring)."""
    text = "" if value is None else str(value)
    first = text.lstrip(" \t\r\n")[:1]
    return f"'{text}" if text.startswith(_LINE_START) or first in _FORMULA_TRIGGERS else text


@router(EXPORT, methods=["post"], name="admin_audit_export")
async def audit_export(req: Request) -> Any:
    user = await guard_async(req, Permission.STATUS_VIEW)
    if not isinstance(user, UserSession):
        return user
    form = await req.form()
    fields = {k: v for k, v in form.multi_items() if isinstance(v, str)}
    return await anyio.to_thread.run_sync(_export, req, user, AuditFilters.from_query(fields))


def _export(req: Request, user: UserSession, filters: AuditFilters) -> Any:
    """Build the CSV (worker thread: it reads up to :data:`CSV_MAX` rows)."""
    svc = services(req)
    rows: list[AuditRecord] = []
    cursor: int | None = None
    while len(rows) < CSV_MAX:
        limit = min(_BATCH, CSV_MAX - len(rows))
        batch = svc.repo.query_audit(**filters.query_kwargs(), before_id=cursor, limit=limit)
        rows.extend(batch)
        if len(batch) < limit or batch[-1].id is None:
            break
        cursor = batch[-1].id
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["id", "time_utc", "actor_type", "actor_id", "action", "target", "ip", "detail"])
    for r in rows:
        detail = json.dumps(dict(r.detail), sort_keys=True, separators=(",", ":"), default=str)
        writer.writerow(
            [
                csv_cell(v)
                for v in (r.id, utc_iso(r.ts), r.actor_type, r.actor_id, r.action, r.target, r.ip, detail)
            ]
        )
    audit(
        svc,
        req,
        user,
        "audit_exported",
        detail={
            "rows": len(rows),
            "truncated": len(rows) >= CSV_MAX,
            "filters": filters.params(cursor=False),
        },
    )
    stamp = svc.clock.now().strftime("%Y%m%dT%H%M%SZ")
    return Response(
        out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="audit-{stamp}.csv"', **NO_STORE},
    )
