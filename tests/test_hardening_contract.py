"""Request-hardening contract (architecture §9.7). The middleware is ticket D's; these tests are its
definition of done.

They were **strict xfail** while the middleware stubs were pass-through; ticket D implemented each
behaviour and removed the markers. The detailed matrices live in ``tests/auth/``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from automation_server.app import create_app
from automation_server.settings import Settings
from automation_server.web.middleware import DEFAULT_CSP


def test_security_headers_on_every_html_page(client: TestClient) -> None:
    response = client.get("/login")
    assert response.headers["content-security-policy"] == DEFAULT_CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    # same-origin, not the §9.7 draft's no-referrer: under no-referrer browsers send ``Origin: null`` on
    # same-origin form posts, which the origin check (rightly) refuses on plain-HTTP LAN hosts.
    assert response.headers["referrer-policy"] == "same-origin"


def test_no_store_on_authenticated_surfaces(client: TestClient) -> None:
    for path in ("/login", "/admin", "/api/v1/status"):
        assert client.get(path).headers.get("cache-control") == "no-store", path


def test_hsts_when_served_over_https(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(server={"https": True})
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        assert client.get("/login").headers["strict-transport-security"].startswith("max-age=")


def test_cross_origin_post_is_refused(client: TestClient) -> None:
    response = client.post("/login", data={"username": "a"}, headers={"origin": "http://evil.example"})
    assert response.status_code == 403


def test_cookie_mutation_without_origin_needs_htmx_or_json(client: TestClient) -> None:
    client.cookies.set("as_session", "x")
    assert client.post("/logout").status_code == 403


def test_websocket_with_a_foreign_origin_is_refused(client: TestClient) -> None:
    """Cross-site WebSocket hijacking: the handshake itself is refused (never accepted)."""
    with (
        pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)),
        client.websocket_connect("/ws/panel/main", headers={"origin": "http://evil.example"}),
    ):
        pass


def test_admin_paths_refused_outside_admin_cidrs(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(security={"admin_cidrs": ["10.99.0.0/16"]})  # TestClient is 'testclient'
    with TestClient(create_app(settings)) as client:
        for path in ("/login", "/admin", "/api/v1/status"):
            assert client.get(path).status_code == 403, path
        assert client.get("/healthz").status_code == 200
