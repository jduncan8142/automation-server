"""Wave 3 integration: every admin page shares one chrome (``web/pages/admin/_shell.py``) — the same
sidebar counts and warning flags, the same footer, the LIVE pill and ``admin.js`` — plus the cross-page
links and head items that tie the dashboard, configuration and system pages together."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from tests.api.support import app_settings, running, signed_in, svc_of

from automation_server.auth.panels import PanelAuth
from automation_server.auth.secrets import SecretStore
from automation_server.clock import SystemClock
from automation_server.drivers.sim import SimDriver
from automation_server.settings import Settings

ADMIN_PAGES = (
    "/admin",
    "/admin/panels",
    "/admin/panels/main",
    "/admin/controls",
    "/admin/devices",
    "/admin/users",
    "/admin/security",
    "/admin/audit",
    "/admin/settings",
    "/admin/brand",
    "/admin/system",
)


@pytest.fixture
def client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    with running(app_settings(make_settings)) as test_client:
        yield test_client


def _nav_badge(html: str, href: str) -> str:
    match = re.search(rf'<a href="{re.escape(href)}"[^>]*class="nav-link".*?</a>', html, re.DOTALL)
    assert match, f"no nav link to {href}"
    return match.group(0)


@pytest.mark.parametrize("path", ADMIN_PAGES)
def test_every_admin_page_has_the_shared_chrome(client: TestClient, path: str) -> None:
    signed_in(client, "alice", role="admin")
    html = client.get(path).text
    assert re.search(r'<script type="module" src="/static/js/admin\.js\?v=\w+"', html), "admin.js missing"
    assert re.search(r'data-live="off"[^>]*class="live-pill"', html), "LIVE pill missing (starts off)"
    assert re.search(r'<span class="nav-count">1</span>', _nav_badge(html, "/admin/users")), "Users count"
    assert '<span class="nav-count">10</span>' in _nav_badge(html, "/admin/controls")
    assert '<span class="nav-count">2</span>' in _nav_badge(html, "/admin/devices")
    assert "Server up" in html and " · DB " in html, "shared sidebar footer"


def test_operators_get_no_users_count(client: TestClient) -> None:
    signed_in(client, "olive", role="operator")
    for path in ("/admin", "/admin/panels", "/admin/audit"):
        html = client.get(path).text
        assert 'href="/admin/users"' not in html, path  # no link, so no count either


def _sidebar_links(html: str) -> list[str]:
    nav = html[html.index('class="sidebar-nav admin-nav"') :]
    nav = nav[: nav.index("</nav>")]
    return re.findall(r'<a href="([^"]+)"[^>]*class="nav-link"', nav)


@pytest.mark.parametrize(
    ("role", "hidden"),
    [
        ("admin", set()),
        ("operator", {"/admin/users", "/admin/security", "/admin/settings", "/admin/brand"}),
    ],
)
def test_the_sidebar_lists_only_pages_the_role_can_open(
    client: TestClient, role: str, hidden: set[str]
) -> None:
    from automation_server.web.components.layout import ADMIN_NAV

    signed_in(client, "olive", role=role)
    every = [href for _, _, href in ADMIN_NAV]
    for path in ("/admin", "/admin/audit", "/admin/users"):  # the refusal page carries the same sidebar
        assert _sidebar_links(client.get(path).text) == [h for h in every if h not in hidden], path
    for href in every:  # a listed page opens; an unlisted one is refused
        assert client.get(href).status_code == (403 if href in hidden else 200), href


def test_unhealthy_devices_are_flagged_on_every_page(client: TestClient) -> None:
    signed_in(client, "alice", role="admin")
    driver = svc_of(client).devices.get("audio")
    assert isinstance(driver, SimDriver)
    driver.set_online(False)
    client.portal.call(_settle)
    for path in ("/admin", "/admin/devices", "/admin/system"):
        badge = _nav_badge(client.get(path).text, "/admin/devices")
        assert 'class="nav-flag is-danger"' in badge and "1 device needs attention" in badge, path


async def _settle() -> None:
    import asyncio

    for _ in range(20):
        await asyncio.sleep(0.01)


def test_pair_a_kiosk_goes_to_the_only_panel(client: TestClient) -> None:
    signed_in(client, "alice", role="admin")
    html = client.get("/admin").text
    assert re.search(r'<a href="/admin/panels/main\?pair=1"[^>]*>.*?Pair a kiosk', html, re.DOTALL)
    # and that page issues the code as soon as it has loaded (the pair dialog opens)
    page = client.get("/admin/panels/main?pair=1").text
    assert re.search(r'<div[^>]*hx-post="/admin/panels/main/pair"[^>]*hx-trigger="load"', page)


@pytest.mark.parametrize("path", ["/login", "/pair", "/admin"])
def test_pages_declare_a_favicon(client: TestClient, path: str) -> None:
    signed_in(client, "alice", role="admin")
    html = client.get(path).text
    icon = re.search(r'<link rel="icon" href="(/static/icons/favicon\.svg\?v=\w+)" type="image/svg', html)
    assert icon and client.get(icon.group(1)).status_code == 200


def test_cli_pairing_codes_are_keyed_like_the_server(client: TestClient, settings: Settings) -> None:
    """``automation-server panel pair-code`` and the server hash codes with the same derived key."""
    svc = svc_of(client)
    key = SecretStore(settings.secrets_dir).pairing_code_key
    code, _ = PanelAuth(svc.repo, SystemClock(), code_key=key).issue_pairing_code("main")
    assert svc.auth.panels.redeem_pairing_code(code, client_ip="10.0.0.9", user_agent="test") is not None
    unkeyed, _ = PanelAuth(svc.repo, SystemClock()).issue_pairing_code("main")  # an older, keyless CLI
    assert svc.auth.panels.redeem_pairing_code(unkeyed, client_ip="10.0.0.9", user_agent="test") is not None


def test_favicon_ico_redirects_to_the_icon(client: TestClient) -> None:
    response = client.get("/favicon.ico", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/static/icons/favicon.svg?v=")


def test_activity_names_the_panel_a_signed_in_user_operated_from(client: TestClient) -> None:
    """A signed-in user's command from a panel page reads "panel main", not "dashboard" (F1 ⇄ F2a)."""
    from datetime import UTC, datetime

    from automation_server.core.model import ActorType
    from automation_server.db.repo import AuditRecord
    from automation_server.web.pages.admin.dashboard import activity_summary

    site = svc_of(client).controls.site

    def who(detail: dict[str, object]) -> str:
        rec = AuditRecord(
            ts=datetime.now(UTC),
            actor_type=ActorType.USER,
            actor_id="alice",
            action="control_command",
            target="room.volume",
            detail={"op": "set", "from": 0.5, "value": 0.6} | detail,
        )
        return activity_summary(rec, site, {})[1]

    assert who({"conn": "c7", "panel": "main"}) == "alice · panel main"
    assert who({"conn": "c8"}) == "alice · dashboard"


def test_user_commands_from_a_panel_page_record_the_panel(client: TestClient) -> None:
    from automation_server.core.controls import Actor, ActorKind

    svc = svc_of(client)
    actor = Actor(
        ActorKind.USER,
        conn_id="c42",
        panel_slug="main",
        user_id=1,
        username="alice",
        permissions=frozenset({"panel.use"}),
    )
    result = client.portal.call(svc.controls.command, actor, "room.lights", "select", "half")
    assert result.ok
    client.portal.call(svc.audit.flush)
    (row,) = svc.repo.query_audit(action="control_command")
    assert row.detail.get("panel") == "main" and row.detail.get("conn") == "c42"


def test_admin_js_speaks_the_live_socket_contract() -> None:
    """admin.js (F2a) drives /ws/admin through live.js's LiveSocket (F1): every option it passes is one
    the constructor reads, and every message type it handles is one the server sends."""
    from pathlib import Path

    js = Path(__file__).resolve().parents[2] / "src" / "automation_server" / "static" / "js"
    admin, live = (js / "admin.js").read_text("utf-8"), (js / "live.js").read_text("utf-8")
    protocol = (js.parents[1] / "live" / "protocol.py").read_text("utf-8")
    assert "import { LiveSocket } from './live.js';" in admin
    options = re.search(r"new LiveSocket\(socketUrl\(this\.config\.ws\), \{(.*?)\n\s*\}\);", admin, re.DOTALL)
    ctor = re.search(r"constructor\(url, \{([^}]*)\}", live)
    assert options and ctor
    passed = set(re.findall(r"^\s*(\w+):", options.group(1), re.MULTILINE))
    assert passed == {"hello", "onMessage", "onStatus", "buildId", "terminalRedirect"}
    assert all(name in ctor.group(1) for name in passed)
    handled = set(re.findall(r"case '(\w+)':", admin))
    sent = set(re.findall(r'type: Literal\["(\w+)"\]', protocol))
    assert handled and handled <= sent, handled - sent
