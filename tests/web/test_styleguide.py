"""``/styleguide``: only signed-in users with ``config.edit``; renders every flavour CSP-safely."""

from __future__ import annotations

import json
import re
from base64 import b64encode
from datetime import UTC, datetime, timedelta

import itsdangerous
import pytest
from fastapi.testclient import TestClient

from automation_server.auth.sessions import UserSession
from automation_server.services import Services

TEST_SID = "test-sid-for-styleguide"


def svc_of(client: TestClient) -> Services:
    return client.app_state["services"]


def sign_in(client: TestClient, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """A live session for ``role``: a signed ``as_session`` cookie whose sid the session service knows."""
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
    monkeypatch.setattr(svc.auth.sessions, "resolve", lambda sid: user if sid == TEST_SID else None)
    signer = itsdangerous.TimestampSigner(str(svc.secrets.session_key))
    cookie = signer.sign(b64encode(json.dumps({"sid": TEST_SID}).encode())).decode()
    client.cookies.set("as_session", cookie)


def test_anonymous_visitors_are_sent_to_login(client: TestClient) -> None:
    response = client.get("/styleguide", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert response.headers["cache-control"] == "no-store"


def test_users_without_config_edit_are_refused(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in(client, monkeypatch, "operator")
    response = client.get("/styleguide", follow_redirects=False)
    assert response.status_code == 403
    # Wave 4 F15: a styled page with a way back, not a plain "Forbidden"
    assert "text/html" in response.headers["content-type"] and "No access" in response.text
    assert 'href="/admin"' in response.text and response.headers["cache-control"] == "no-store"


def test_admins_see_every_flavour_and_theme(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in(client, monkeypatch, "admin")
    response = client.get("/styleguide", follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    page = response.text
    for needle in (
        "Admin (Console)", "Kiosk (Glass)", "Tokens", "scheme-light", "scheme-dark", "scheme-system",
        "surface-kiosk", "admin-shell", 'role="slider"', "data-theme-toggle", "mute-btn", "toast-error",
        "Grace Hopper", 'data-status="degraded"', "slider-lock", "lock-chip", 'class="table"',
    ):  # fmt: skip
        assert needle in page, needle
    assert page.count('id="toasts"') == 1
    assert len(re.findall(r'<div [^>]*class="sg-pane', page)) == 9  # 3 sections x 3 themes
    assert "inert" in page  # header previews cannot submit their Exit form


def test_styleguide_markup_is_csp_safe(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in(client, monkeypatch, "admin")
    page = client.get("/styleguide").text
    assert not re.search(r"\sstyle\s*=", page)
    assert not re.search(r"\son[a-z]+\s*=", page)
    for body in re.findall(r"<script\b[^>]*>(.*?)</script>", page, re.DOTALL):
        assert body.strip() == ""
    assert not re.search(r"""(?:src|href|action)=["'](?:https?:)?//""", page)
    ids = re.findall(r'\sid="([^"]+)"', page)
    assert len(ids) == len(set(ids)), "duplicate element ids"


def test_theme_cookie_applies_to_the_styleguide(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in(client, monkeypatch, "admin")
    client.cookies.set("as_theme_app", "dark")
    page = client.get("/styleguide").text
    assert 'data-theme="dark"' in page[: page.index(">", page.index("<html"))]
    topbar = page[page.index('class="topbar"') - 200 :]
    assert re.search(r'data-theme-value="dark" aria-pressed="true"', topbar)
