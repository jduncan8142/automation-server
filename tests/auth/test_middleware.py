"""Security headers, ``no-store``, HSTS, ``security.admin_cidrs`` and TrustedHost (architecture §9.7)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from automation_server.app import create_app
from automation_server.settings import Settings
from automation_server.web.middleware import (
    DEFAULT_CSP,
    HSTS_VALUE,
    REFERRER_POLICY,
    AdminNetworkMiddleware,
    SecurityHeadersMiddleware,
    matches_prefix,
)


# --------------------------------------------------------------------------- headers
def test_security_headers_on_html_json_and_errors(client: TestClient) -> None:
    for path in ("/login", "/healthz", "/panel/main", "/no/such/page", "/api/v1/status"):
        response = client.get(path)
        assert response.headers["content-security-policy"] == DEFAULT_CSP, path
        assert response.headers["x-content-type-options"] == "nosniff", path
        assert response.headers["referrer-policy"] == REFERRER_POLICY == "same-origin", path
        assert "strict-transport-security" not in response.headers, path  # plain HTTP


async def _form_target(request: Request) -> Response:
    return PlainTextResponse("posted")


def test_plain_form_post_on_a_lan_http_host(make_settings: Callable[..., Settings]) -> None:
    """Regression: a native ``<form method=post>`` on ``http://<lan-ip>:8000`` (the default deployment).

    Browsers send no ``Sec-Fetch-Site`` on a non-secure origin. Under ``Referrer-Policy: same-origin``
    they send the real ``Origin`` on a same-origin form post, which must pass; under ``no-referrer``
    they would send ``Origin: null``, which must (and does) fail — that is why the policy changed.
    Verified in Chromium against uvicorn on a non-loopback address (M2 browser check: submit /login
    from http://<lan-ip>:8000 and expect no 403)."""
    settings = make_settings(server={"allowed_hosts": ["192.168.1.10"]})
    app = create_app(settings)
    app.router.routes[0:0] = [Route("/t/submit", _form_target, methods=["POST"])]
    with TestClient(app, base_url="http://192.168.1.10:8000") as lan:
        page = lan.get("/login")
        assert page.headers["referrer-policy"] == "same-origin"
        lan.cookies.set("as_session", "x")  # with or without credential cookies
        same_origin = {"origin": "http://192.168.1.10:8000"}
        assert lan.post("/t/submit", data={"a": "1"}, headers=same_origin).status_code == 200
        assert lan.post("/t/submit", data={"a": "1"}, headers={"origin": "null"}).status_code == 403
        lan.cookies.clear()
        assert lan.post("/t/submit", data={"a": "1"}, headers=same_origin).status_code == 200


def test_csp_is_exactly_the_architecture_policy() -> None:
    assert DEFAULT_CSP == (
        "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
        "font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )


def test_no_store_only_on_authenticated_surfaces(client: TestClient) -> None:
    for path in ("/login", "/setup", "/admin", "/admin/users", "/api/v1/status", "/api/openapi.json"):
        assert client.get(path).headers.get("cache-control") == "no-store", path
    assert (
        client.post("/logout", headers={"origin": "http://testserver"}).headers["cache-control"] == "no-store"
    )
    for path in ("/healthz", "/pair", "/brand/theme.css"):
        assert client.get(path).headers.get("cache-control") != "no-store", path


def test_hsts_only_with_https(make_settings: Callable[..., Settings]) -> None:
    with TestClient(
        create_app(make_settings(server={"https": True})), base_url="https://testserver"
    ) as client:
        response = client.get("/healthz")
        assert response.headers["strict-transport-security"] == HSTS_VALUE


def _app_with_own_csp() -> Starlette:
    async def docs(request: Request) -> Response:
        return PlainTextResponse("docs", headers={"Content-Security-Policy": "default-src 'none'"})

    app = Starlette(routes=[Route("/api/docs", docs)])
    app.add_middleware(SecurityHeadersMiddleware, hsts=True)
    return app


def test_a_route_may_send_its_own_csp() -> None:
    response = TestClient(_app_with_own_csp()).get("/api/docs")
    assert response.headers["content-security-policy"] == "default-src 'none'"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["strict-transport-security"] == HSTS_VALUE


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/admin", True),
        ("/admin/", True),
        ("/admin/users", True),
        ("/ADMIN/users", True),
        ("//admin", True),
        ("/panel/../admin", True),
        ("/admin/..", True),  # the router dispatches the raw path: still below /admin
        ("/admin/users/../..", True),
        ("/ws/admin/..", True),
        ("/login/..", True),
        ("//admin/../kiosk", True),
        ("/administer", False),
        ("/logout", False),
        ("/ws/admin", True),
        ("/ws/panel/main", False),
        ("/api", True),
        ("/apiary", False),
        ("/", False),
        ("", False),
    ],
)
def test_prefix_matching(path: str, expected: bool) -> None:
    assert matches_prefix(path, ("/login", "/setup", "/admin", "/api", "/ws/admin")) is expected


# --------------------------------------------------------------------------- admin networks
def test_admin_paths_from_inside_the_network(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(security={"admin_cidrs": ["10.99.0.0/16", "fd00::/8"]})
    app = create_app(settings)
    with TestClient(app, client=("10.99.4.2", 50000)) as inside:
        assert inside.get("/login").status_code == 200
        assert inside.get("/api/v1/status").status_code == 401  # reaches the API (no session)
    with TestClient(app, client=("::ffff:10.99.4.2", 50000)) as mapped:
        assert mapped.get("/login").status_code == 200  # IPv4-mapped IPv6 counts as IPv4
    with TestClient(app, client=("fd00::17", 50000)) as v6:
        assert v6.get("/admin").status_code == 200


def test_admin_paths_from_outside_the_network(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(security={"admin_cidrs": ["10.99.0.0/16"]})
    with TestClient(create_app(settings), client=("192.168.1.50", 50000)) as outside:
        for path in (
            "/login",
            "/setup",
            "/admin",
            "/admin/users",
            "//admin",
            "/api/v1/status",
            "/api/nope",
        ):
            response = outside.get(path)
            assert response.status_code == 403, path
            assert response.headers["cache-control"] == "no-store", path
        for path in ("/healthz", "/panel/main", "/pair", "/kiosk"):
            assert outside.get(path, follow_redirects=False).status_code in (200, 303, 307), path
        with (
            pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)),
            outside.websocket_connect("/ws/admin"),
        ):
            pass
        with outside.websocket_connect("/ws/panel/main") as ws:  # panel sockets are not admin paths
            assert ws.receive_json()["type"] == "error"


def test_dot_segment_paths_stay_restricted() -> None:
    """The router dispatches the raw path (uvicorn and Starlette keep dot segments; ``curl --path-as-is``
    sends them), so ``/admin/..`` must not escape the restriction (httpx would normalize it away, hence
    a raw ASGI call)."""
    reached: list[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["path"])
        await PlainTextResponse("reached")(scope, receive, send)

    middleware = AdminNetworkMiddleware(inner, admin_cidrs=["10.99.0.0/16"])

    async def call(path: str) -> int:
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "client": ("192.168.1.50", 50000),
        }
        await middleware(scope, receive, send)
        return int(sent[0]["status"])

    for path in ("/admin/..", "/admin/../kiosk", "/admin/users/../..", "/ws/admin/..", "/panel/../admin"):
        assert asyncio.run(call(path)) == 403, path
    assert reached == []
    assert asyncio.run(call("/kiosk")) == 200 and reached == ["/kiosk"]


def test_empty_admin_cidrs_means_unrestricted(client: TestClient) -> None:
    assert client.get("/login").status_code == 200  # TestClient's peer is not even an IP


def test_admin_network_middleware_refuses_a_bad_network() -> None:
    with pytest.raises(ValueError):
        AdminNetworkMiddleware(lambda *a: None, admin_cidrs=["not-a-network"])  # type: ignore[arg-type]


# --------------------------------------------------------------------------- trusted host
def test_trusted_host_rejects_foreign_hosts(client: TestClient) -> None:
    assert client.get("/login", headers={"host": "evil.example"}).status_code == 400
    assert client.get("/login", headers={"host": "localhost"}).status_code == 200
    with (
        pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)),
        client.websocket_connect("/ws/panel/main", headers={"host": "evil.example"}),
    ):
        pass
