"""``/admin/audit``: permissions (``status.view``), filters, cursor pagination, the htmx fragment, the
audited CSV export (a POST, with formula escaping; architecture §9.7-§9.8) and hostile query values."""

from __future__ import annotations

import ast
import csv
import io
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from tests.web.test_admin_system_support import (
    SAME_ORIGIN,
    assert_csp_safe,
    audit_rows,
    cheap_passwords,
    hx_get,
    login,
    svc_of,
)

from automation_server.core.model import ActorType
from automation_server.db.repo import AuditRecord
from automation_server.web.pages.admin.audit import (
    ACTION_GROUPS,
    PAGE_SIZE,
    AuditFilters,
    action_tone,
    csv_cell,
    detail_summary,
)

NOW = datetime.now(UTC)


def add(client: TestClient, *records: AuditRecord) -> None:
    svc_of(client).repo.insert_audit(records)


def rec(action: str, *, minutes: float = 0, actor: ActorType = ActorType.USER, **kwargs) -> AuditRecord:
    return AuditRecord(ts=NOW - timedelta(minutes=minutes), actor_type=actor, action=action, **kwargs)


def export(client: TestClient, **filters: str):
    return client.post("/admin/audit/export", data=filters, headers=SAME_ORIGIN, follow_redirects=False)


def rows_of(html: str) -> list[str]:
    body = html[html.index("<tbody>") : html.index("</tbody>")] if "<tbody>" in html else ""
    return re.findall(r'<code class="code-chip[^"]*">([^<]+)</code>', body)


# --------------------------------------------------------------------------- permissions
def test_anonymous_is_sent_to_sign_in(client: TestClient) -> None:
    response = client.get("/admin/audit", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    response = export(client)
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_the_export_is_a_post_that_must_be_same_origin(client: TestClient) -> None:
    login(client)
    assert client.get("/admin/audit/export", follow_redirects=False).status_code == 405
    foreign = client.post(
        "/admin/audit/export", headers={"origin": "https://evil.example"}, follow_redirects=False
    )
    assert foreign.status_code == 403
    assert audit_rows(client, action="audit_exported") == []


def test_operators_never_see_what_was_typed_as_an_unknown_username(client: TestClient) -> None:
    """Wave 4 F25: a password typed into the username box (here by an admin) reached every operator
    through the audit page, its CSV export and the live audit feed."""
    cheap_passwords(client)
    secret = "correct-horse-battery-typo-in-username"
    typed = client.post(
        "/login", data={"username": secret, "password": "x" * 20}, headers=SAME_ORIGIN, follow_redirects=False
    )
    assert typed.status_code == 401
    rows = audit_rows(client, action="login_fail")
    assert len(rows) == 1 and rows[0].actor_id and rows[0].actor_id.startswith("unknown user #")
    login(client, "operator")
    page = client.get("/admin/audit")
    assert page.status_code == 200 and "login_fail" in page.text
    assert secret not in page.text and "unknown user #" in page.text
    exported = export(client)
    assert exported.status_code == 200 and secret not in exported.text and "unknown user #" in exported.text


@pytest.mark.parametrize("role", ["operator", "admin"])
def test_status_view_is_enough(client: TestClient, role: str) -> None:
    login(client, role)
    add(client, rec("login_ok", actor_id="grace", ip="10.0.0.5"))
    page = client.get("/admin/audit")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "login_ok" in page.text and "10.0.0.5" in page.text
    assert 'action="/admin/audit/export"' in page.text and 'method="post"' in page.text
    assert export(client).status_code == 200
    assert_csp_safe(page.text)


# --------------------------------------------------------------------------- filters
def test_filters(client: TestClient) -> None:
    login(client)
    add(
        client,
        rec("login_ok", minutes=60 * 24 * 3, actor_id="ancient"),
        rec("login_ok", minutes=50, actor_id="grace", target="grace"),
        rec(
            "login_fail", minutes=40, actor_id="mallory", target="mallory", detail={"reason": "bad_password"}
        ),
        rec("pin_fail", minutes=30, actor=ActorType.PANEL, actor_id="token:abc", target="main"),
        rec("control_command", minutes=20, actor=ActorType.PANEL, actor_id="main", target="main.volume"),
        rec("seed_imported", minutes=10, actor_id="ada", target="site"),
    )

    def actions(query: str) -> list[str]:
        return rows_of(hx_get(client, f"/admin/audit?{query}").text)

    assert actions("actor=panel") == ["control_command", "pin_fail"]
    assert actions("action=login_*") == ["login_fail", "login_ok", "login_ok"]
    assert actions("action=login_ok") == ["login_ok", "login_ok"]
    assert actions("action=pin_fail,seed_imported") == ["seed_imported", "pin_fail"]
    assert actions("target=main") == ["pin_fail"]
    assert actions("q=bad_pass") == ["login_fail"]
    today = NOW.astimezone().date()
    assert "ancient" not in hx_get(client, f"/admin/audit?since={today.isoformat()}").text
    yesterday = (today - timedelta(days=1)).isoformat()
    assert actions(f"until={(today - timedelta(days=2)).isoformat()}") == ["login_ok"]
    assert len(actions(f"since={yesterday}&until={today.isoformat()}")) == 5


def test_invalid_filters_are_reported_and_ignored(client: TestClient) -> None:
    login(client)
    add(client, rec("login_ok"))
    html = hx_get(client, "/admin/audit?actor=robot&action=DROP%20TABLE%3B&since=yesterday").text
    assert "Unknown actor type." in html and "Use an action code" in html and "Use a date like" in html
    assert rows_of(html) == ["login_ok"]


@pytest.mark.parametrize(
    "query",
    [
        "before=%C2%B2",
        "before=99999999999999999999999999",
        "before=3&prev=%C2%B2",
        "before=3&prev=99999999999999999999999.0",
        "before=-5",
        "since=0001-01-01",
        "since=9999-12-31",
        "until=9999-12-31",
        "until=0001-01-01",
        "since=20261018",
        "since=%C2%B2%C2%B2%C2%B2%C2%B2-01-01",
    ],
)
def test_hostile_query_values_never_fail(client: TestClient, query: str) -> None:
    login(client)
    add(client, rec("login_ok"))
    response = hx_get(client, f"/admin/audit?{query}")
    assert response.status_code == 200 and rows_of(response.text) == ["login_ok"]
    fields = dict(part.split("=", 1) for part in query.split("&"))
    assert export(client, **{k: unquote(v) for k, v in fields.items()}).status_code == 200


def test_invalid_dates_are_shown_back(client: TestClient) -> None:
    login(client)
    html = hx_get(client, "/admin/audit?since=2026-10-10&until=2026-10-01").text
    assert 'value="2026-10-01"' in html and "The end date is before the start date." in html
    html = hx_get(client, "/admin/audit?since=0001-01-01").text
    assert 'value="0001-01-01"' in html and "between 1970 and 9998" in html


def test_htmx_requests_get_only_the_view(client: TestClient) -> None:
    login(client)
    sign_ins = dict(ACTION_GROUPS)["Sign-ins"]
    fragment = hx_get(client, f"/admin/audit?action={sign_ins}").text
    assert fragment.lstrip().startswith('<div id="audit-view"') and "<html" not in fragment
    assert 'aria-current="true"' in fragment  # the "Sign-ins" chip is active
    full = client.get("/admin/audit").text
    assert "<html" in full and 'id="audit-view"' in full


def pager_links(html: str) -> dict[str, str]:
    """``{"Older": url, "Newer": url}`` for the pager links that are enabled."""
    pager = html[html.index('class="sys-pager"') :]
    links = {}
    for attrs, body in re.findall(r"<a ([^>]*)>(.*?)</a>", pager, re.DOTALL):
        href = re.search(r'href="([^"]+)"', attrs)
        label = "Older" if "Older" in body else "Newer" if "Newer" in body else None
        if href and label:
            links[label] = href.group(1).replace("&amp;", "&")
    return links


def test_cursor_pagination(client: TestClient) -> None:
    login(client)
    add(client, *(rec("control_command", minutes=i, target=f"c{i:03d}") for i in range(120)))
    first = hx_get(client, "/admin/audit").text
    assert len(rows_of(first)) == PAGE_SIZE and "Entries 1–50" in first and "Page 1" in first
    assert set(pager_links(first)) == {"Older"}
    second = hx_get(client, pager_links(first)["Older"]).text
    assert len(rows_of(second)) == PAGE_SIZE and "Entries 51–100" in second and "Page 2" in second
    assert set(pager_links(second)) == {"Older", "Newer"}
    third = hx_get(client, pager_links(second)["Older"]).text
    assert len(rows_of(third)) == 20 and "Page 3" in third and "Entries 101–120" in third
    assert set(pager_links(third)) == {"Newer"}
    back = hx_get(client, pager_links(third)["Newer"]).text
    assert "Page 2" in back and rows_of(back) == rows_of(second)
    assert "Page 1" in hx_get(client, pager_links(back)["Newer"]).text


def test_filters_url_round_trip_and_cursor_stack() -> None:
    filters = AuditFilters.from_query({"actor": "user", "action": "login_*", "q": "x", "since": "2026-10-01"})
    assert filters.url() == "/admin/audit?actor=user&action=login_%2A&q=x&since=2026-10-01"
    page2 = AuditFilters.from_query({"before": "500", "prev": "0"})
    assert page2.page == 2 and page2.newer() == "/admin/audit"
    page3 = AuditFilters.from_query({"before": "400", "prev": "0.500"})
    assert page3.newer() == "/admin/audit?before=500&prev=0" and page3.older(350).endswith("prev=0.500.400")
    assert AuditFilters.from_query({"prev": "1.2"}).prev == ()  # a stack without a cursor means nothing
    reversed_dates = AuditFilters.from_query({"since": "2026-10-10", "until": "2026-10-01"})
    assert reversed_dates.until is None and "until" in reversed_dates.errors


def test_detail_summary_and_tones() -> None:
    assert detail_summary({}) == ("", False)
    text, more = detail_summary({"changes": {"panel.dim_after_s": {"from": 120, "to": 180}}})
    assert text == "panel.dim_after_s: 120 → 180" and not more
    text, more = detail_summary({"a": 1, "b": "two", "c": [1, 2]})
    assert text == "a 1 · b two · c 1, 2" and not more
    text, more = detail_summary(
        {"counts": {"added": 2, "changed": 0, "removed": 1}, "panels": {}, "elevations_ended": 0}
    )
    assert text == "counts +2 ~0 −1 · panels none · elevations ended 0" and not more
    text, more = detail_summary({"rotated": True, "scope": "site", "user_id": None})
    assert text == "rotated yes · scope site · user id none" and not more
    long = "no reply for 6 s; polling every 2 s while the console is unreachable"
    text, more = detail_summary({"detail": long, "health": "degraded"})
    assert text.startswith("detail no reply") and "…" in text and more  # shortened: it expands
    text, more = detail_summary({"a": 1, "b": 2, "c": 3, "d": 4, "e": 5})
    assert more  # more than the summary shows
    assert action_tone("pin_fail") == "bad" and action_tone("login_ok") == "good"
    assert action_tone("session_revoked") == "warn" and action_tone("control_command") == "neutral"


# --------------------------------------------------------------------------- CSV
def test_csv_export_is_filtered_escaped_and_audited(client: TestClient) -> None:
    login(client)
    add(
        client,
        rec(
            "login_fail",
            minutes=3,
            actor_id="=HYPERLINK(1)",
            target="+evil",
            detail={"x": "-1"},
            ip="10.0.0.9",
        ),
        rec("pin_ok", minutes=2, actor=ActorType.PANEL, actor_id="token:abc", target="main"),
        rec("control_command", minutes=1, actor=ActorType.PANEL, actor_id="main"),
    )
    response = export(client, action="login_fail,pin_ok")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert re.fullmatch(
        r'attachment; filename="audit-\d{8}T\d{6}Z\.csv"', response.headers["content-disposition"]
    )
    assert response.headers["cache-control"] == "no-store"
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == ["id", "time_utc", "actor_type", "actor_id", "action", "target", "ip", "detail"]
    assert [r[4] for r in rows[1:]] == ["pin_ok", "login_fail"]
    fail = rows[2]
    assert fail[3] == "'=HYPERLINK(1)" and fail[5] == "'+evil" and fail[6] == "10.0.0.9"
    assert fail[7] == '{"x":"-1"}' and fail[2] == "user"
    exported = audit_rows(client, action="audit_exported")[0]
    assert exported.detail["rows"] == 2 and exported.detail["filters"] == {"action": "login_fail,pin_ok"}


def test_csv_cell() -> None:
    assert [csv_cell(v) for v in ("=1+1", "@SUM", "-2", "+3", "\tx", "ok", None, 5)] == [
        "'=1+1",
        "'@SUM",
        "'-2",
        "'+3",
        "'\tx",
        "ok",
        "",
        "5",
    ]
    for vector in ("\n=1+1", " =1+1", "\r\n@x", "\uff1d1+1", "\uff0b1", "\uff0d1", "\uff201", "  -2"):
        assert csv_cell(vector) == "'" + vector, repr(vector)
    assert csv_cell("a=1") == "a=1" and csv_cell("  ok") == "  ok"


def test_csv_pages_through_large_logs(client: TestClient) -> None:
    login(client)
    add(client, *(rec("control_command", minutes=i) for i in range(2500)))
    rows = list(csv.reader(io.StringIO(export(client).text)))
    assert len(rows) == 2501


# --------------------------------------------------------------------------- action registry (Wave 4 F20)
_AUDIT_CALLS = {"record", "audit", "_audit", "audit_user_action"}


def _literal_codes(node: ast.expr) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _literal_codes(node.body) + _literal_codes(node.orelse)
    return []


def _recorded_codes() -> dict[str, str]:
    """Every literal action code passed to an audit call in ``src`` → where (path:line)."""
    import automation_server

    src = Path(automation_server.__file__).parent
    found: dict[str, str] = {}
    for path in src.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assigned: dict[str, list[str]] = {}  # ``action = "a" if x else "b"`` then ``audit(..., action, ...)``
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and (codes := _literal_codes(node.value))
            ):
                assigned[node.targets[0].id] = codes
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else func.id
                if isinstance(func, ast.Name)
                else ""
            )
            args: list[ast.expr] = [k.value for k in node.keywords if k.arg == "action"]
            if name in _AUDIT_CALLS:
                args += list(node.args)
            elif name != "AuditRecord":
                continue
            for arg in args:
                codes = _literal_codes(arg)
                if not codes and isinstance(arg, ast.Name):
                    codes = assigned.get(arg.id, [])
                codes = [c for c in codes if re.fullmatch(r"[a-z]+(?:_[a-z]+)*", c)]
                if codes:
                    for code in codes:
                        found.setdefault(code, f"{path.relative_to(src)}:{node.lineno}")
                    break
    return found


def test_every_recorded_action_code_is_registered() -> None:
    """One registry (``automation_server.audit.ACTIONS``) drives the chips, suggestions, tones and the
    dashboard's words: a new ``record("...")`` must be registered there, or it would match no chip."""
    from automation_server.audit import ACTIONS

    recorded = _recorded_codes()
    assert len(recorded) > 30, recorded  # the scan itself works
    missing = {code: where for code, where in recorded.items() if code not in ACTIONS}
    assert not missing, f"register these audit actions in automation_server.audit.ACTIONS: {missing}"
    unused = set(ACTIONS) - set(recorded) - {"audit_dropped", "control_command", "logout"}
    assert not unused, f"registered but never recorded: {unused}"


def test_every_chip_matches_every_code_of_its_group(client: TestClient) -> None:
    """The "Panels" chip used to match ``panel_*`` only: no pairing codes, no wrong-code attempts."""
    from automation_server.audit import ACTIONS

    login(client)
    rows = [
        AuditRecord(ts=NOW - timedelta(seconds=i), actor_type=ActorType.SYSTEM, action=code)
        for i, code in enumerate(ACTIONS)
    ]
    add(client, *rows)
    for label, action in ACTION_GROUPS[1:]:
        query = AuditFilters.from_query({"action": action}).query_kwargs()
        got = {r.action for r in svc_of(client).repo.query_audit(**query, limit=500)}
        want = {code for code, info in ACTIONS.items() if info.group == label}
        assert got >= want, (label, want - got)
    panels = set(dict(ACTION_GROUPS)["Panels"].split(","))
    assert {"pair_fail", "pairing_code_issued", "pairing_code_cancelled", "pairing_codes_burned"} <= panels
