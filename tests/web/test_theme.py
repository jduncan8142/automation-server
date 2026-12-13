"""Theme resolution (architecture §10.2): kiosk paths use the panel's stored theme, every other page the
``as_theme_app`` cookie; the result lands on ``<html>`` and in a ``color-scheme`` meta before any CSS."""

from __future__ import annotations

import json
import re
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import itsdangerous
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from automation_server.auth.sessions import UserSession
from automation_server.core.model import Panel, SiteConfig, Theme
from automation_server.services import Services
from automation_server.web.beforeware import (
    KIOSK_PATH_RE,
    THEME_SCOPE_KEY,
    app_theme,
    color_scheme_content,
    resolved_theme,
    theme_before,
)


def svc_of(client: TestClient) -> Services:
    return client.app_state["services"]


def open_kiosk(client: TestClient) -> None:
    """Panel pages need a device credential since ticket F1; ``open`` mode needs none."""
    svc_of(client).repo.set_setting("panel.auth_mode", "open")


def html_attrs(page: str) -> str:
    return page[page.index("<html") : page.index(">", page.index("<html"))]


def head_of(page: str) -> str:
    return page[page.index("<head>") + len("<head>") : page.index("</head>")]


def make_request(path: str, *, services: Any = None, cookie: str | None = None) -> Request:
    headers = [(b"cookie", cookie.encode())] if cookie else []
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "root_path": "",
        "path": path,
        "query_string": b"",
        "headers": headers,
        "state": {"services": services} if services is not None else {},
    }
    return Request(scope)


def sign_in(client: TestClient, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """A live session for ``role`` (same helper as test_styleguide.py)."""
    svc = svc_of(client)
    now = datetime.now(UTC)
    user = UserSession(
        sid_hash="hash",
        user_id=7,
        username="grace",
        role=role,
        display_name="Grace Hopper",
        created_at=now,
        expires_at=now + timedelta(hours=12),
    )
    monkeypatch.setattr(svc.auth.sessions, "resolve", lambda sid: user if sid == "theme-test-sid" else None)
    signer = itsdangerous.TimestampSigner(str(svc.secrets.session_key))
    client.cookies.set(
        "as_session", signer.sign(b64encode(json.dumps({"sid": "theme-test-sid"}).encode())).decode()
    )


def fake_services(*panels: Panel) -> Any:
    return SimpleNamespace(controls=SimpleNamespace(site=SiteConfig(panels=panels)))


def run_before(path: str, **kwargs: Any) -> tuple[dict[str, str], list[Any], Request]:
    req = make_request(path, **kwargs)
    htmlkw: dict[str, str] = {"lang": "en"}
    hdrs: list[Any] = ["viewport"]
    theme_before(req, htmlkw, hdrs)
    return htmlkw, hdrs, req


# --------------------------------------------------------------------------- kiosk paths
def test_kiosk_page_defaults_to_the_panels_dark_theme(client: TestClient) -> None:
    open_kiosk(client)
    page = client.get("/panel/main").text
    attrs = html_attrs(page)
    assert 'data-theme="dark"' in attrs and 'data-theme-key="panel"' in attrs and 'translate="no"' in attrs
    assert '<meta name="color-scheme" content="dark">' in page


@pytest.mark.parametrize(("mode", "scheme"), [(Theme.LIGHT, "light"), (Theme.SYSTEM, "light dark")])
def test_kiosk_page_uses_the_panel_theme_from_the_live_site(
    client: TestClient, mode: Theme, scheme: str
) -> None:
    open_kiosk(client)
    controls = svc_of(client).controls
    assert client.portal.call(controls.set_panel_theme, "main", mode)  # type: ignore[union-attr]
    page = client.get("/panel/main").text
    assert f'data-theme="{mode.value}"' in html_attrs(page)
    assert f'<meta name="color-scheme" content="{scheme}">' in page


def test_app_cookie_never_reaches_kiosk_pages(client: TestClient) -> None:
    open_kiosk(client)
    client.cookies.set("as_theme_app", "light")
    assert 'data-theme="dark"' in html_attrs(client.get("/panel/main").text)
    assert 'data-theme="light"' in html_attrs(client.get("/login").text)


def test_advanced_path_is_a_kiosk_path() -> None:
    panel = Panel(slug="gym", name="Gym", theme=Theme.LIGHT)
    htmlkw, _, req = run_before(
        "/panel/gym/advanced", services=fake_services(panel), cookie="as_theme_app=dark"
    )
    assert htmlkw["data-theme"] == "light" and htmlkw["data-theme-key"] == "panel"
    assert resolved_theme(req) is Theme.LIGHT
    assert KIOSK_PATH_RE.fullmatch("/panel/gym/advanced")
    assert not KIOSK_PATH_RE.fullmatch("/panel/gym/advanced/x")
    assert not KIOSK_PATH_RE.fullmatch("/panel/Gym")


def test_unknown_panel_or_no_services_falls_back_to_dark() -> None:
    htmlkw, _, _ = run_before("/panel/nope", services=fake_services())
    assert htmlkw["data-theme"] == "dark"
    htmlkw, _, _ = run_before("/panel/nope")  # lifespan not running
    assert htmlkw["data-theme"] == "dark"


def test_reduced_effects_panel_setting_reaches_html() -> None:
    slow = Panel(slug="slow", name="Slow", settings={"effects": "reduced"})
    fast = Panel(slug="fast", name="Fast", settings={"effects": "<b>"})
    htmlkw, _, _ = run_before("/panel/slow", services=fake_services(slow, fast))
    assert htmlkw["data-effects"] == "reduced"
    htmlkw, _, _ = run_before("/panel/fast", services=fake_services(slow, fast))
    assert "data-effects" not in htmlkw
    htmlkw, _, _ = run_before("/login", services=fake_services(slow))
    assert "data-effects" not in htmlkw and "translate" not in htmlkw


# --------------------------------------------------------------------------- app pages
def test_app_pages_default_to_system(client: TestClient) -> None:
    page = client.get("/login").text
    assert 'data-theme="system"' in html_attrs(page) and 'data-theme-key="app"' in html_attrs(page)
    assert '<meta name="color-scheme" content="light dark">' in page


@pytest.mark.parametrize("mode", ["light", "dark", "system"])
def test_app_cookie_values_are_honoured(client: TestClient, mode: str) -> None:
    client.cookies.set("as_theme_app", mode)
    page = client.get("/pair").text
    assert f'data-theme="{mode}"' in html_attrs(page)
    assert f'<meta name="color-scheme" content="{color_scheme_content(Theme(mode))}">' in page


@pytest.mark.parametrize("value", ["sepia", "DARK", '"><script>x</script>', "light dark", ""])
def test_unknown_cookie_values_are_rejected(client: TestClient, value: str) -> None:
    client.cookies.set("as_theme_app", value)
    page = client.get("/login").text
    assert 'data-theme="system"' in html_attrs(page)
    assert "sepia" not in page and "<script>x" not in page and "DARK" not in page


def test_app_theme_helper() -> None:
    assert app_theme(make_request("/", cookie="as_theme_app=dark")) is Theme.DARK
    assert app_theme(make_request("/", cookie="as_theme_app=nope")) is Theme.SYSTEM
    assert app_theme(make_request("/")) is Theme.SYSTEM


def test_resolved_theme_is_recorded_on_the_request() -> None:
    _, _, req = run_before("/admin", cookie="as_theme_app=light")
    assert req.scope[THEME_SCOPE_KEY] is Theme.LIGHT
    assert resolved_theme(req) is Theme.LIGHT
    assert resolved_theme(make_request("/admin", cookie="as_theme_app=dark")) is Theme.DARK  # recomputed


# --------------------------------------------------------------------------- head order
def assert_color_scheme_meta_first(page: str) -> None:
    """charset, title, then the color-scheme meta before every other meta, link and script."""
    head = head_of(page).strip()
    tags = re.findall(r"<(meta|link|script|title)\b([^>]*)>", head)
    assert tags[0] == ("meta", ' charset="utf-8"') and tags[1][0] == "title"
    assert tags[2][0] == "meta" and 'name="color-scheme"' in tags[2][1], tags[:4]
    assert head.count('name="color-scheme"') == 1


@pytest.mark.parametrize("path", ["/panel/main", "/login", "/admin", "/pair"])
def test_color_scheme_meta_precedes_every_other_head_element(client: TestClient, path: str) -> None:
    open_kiosk(client)
    assert_color_scheme_meta_first(client.get(path).text)


def test_real_admin_shell_head_order(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """/styleguide renders the real admin_page shell (htmx config, scripts) while signed in."""
    sign_in(client, monkeypatch, "admin")
    page = client.get("/styleguide", follow_redirects=False).text
    assert 'class="admin-shell' in page and 'name="htmx-config"' in page
    assert_color_scheme_meta_first(page)


def test_page_stylesheet_is_last_and_static_css_is_versioned(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, monkeypatch, "admin")  # /admin is guarded (ticket F2a)
    head = head_of(client.get("/admin").text)
    links = re.findall(r'<link rel="stylesheet" href="([^"]+)">', head)
    assert links[-1].startswith("/static/css/admin.css")
    assert all(re.fullmatch(r"/static/css/\w+\.css\?v=[0-9a-f]{12}", href) for href in links[:3])
    assert links[3] == "/brand/theme.css"


@pytest.mark.parametrize("mode", ["light", "dark", "system"])
def test_the_404_page_follows_the_chosen_theme(client: TestClient, mode: str) -> None:
    """Wave 4 F15: FastHTML exception handlers skip the beforeware, so the 404 page used to be a bare
    ``<html lang="en">`` that always followed the OS."""
    client.cookies.set("as_theme_app", mode)
    page = client.get("/admin-typo")
    assert page.status_code == 404
    attrs = html_attrs(page.text)
    assert f'data-theme="{mode}"' in attrs and 'data-theme-key="app"' in attrs
    head = head_of(page.text)
    assert '<meta name="color-scheme"' in head and 'rel="icon"' in head
    assert "app-shell" in page.text and "Go to the home page" in page.text
