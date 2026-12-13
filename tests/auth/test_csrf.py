"""CSRF and cross-site WebSocket hijacking (architecture §9.7): the decision function and the
middleware inside the real app."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocket, WebSocketDisconnect

from automation_server.app import create_app
from automation_server.auth.csrf import (
    CREDENTIAL_COOKIES,
    has_credential_cookie,
    normalize_origin,
    origin_allowed,
)
from automation_server.settings import Settings

HOST = {"host": "control.local:8000"}
COOKIE = {"cookie": "as_session=abc"}


# --------------------------------------------------------------------------- decision function
@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "get"])
def test_safe_methods_pass(method: str) -> None:
    assert origin_allowed(method, {"origin": "http://evil.example", **HOST, **COOKIE})


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ({"sec-fetch-site": "same-origin"}, True),
        ({"sec-fetch-site": "none"}, True),  # typed URL / bookmark
        ({"sec-fetch-site": "cross-site"}, False),
        ({"sec-fetch-site": "same-site"}, False),  # e.g. another port on the same host
        ({"sec-fetch-site": "cross-site", "origin": "http://control.local:8000"}, False),
        ({"origin": "http://control.local:8000"}, True),
        ({"origin": "http://CONTROL.local:8000"}, True),
        ({"origin": "http://control.local:9000"}, False),
        ({"origin": "http://evil.example"}, False),
        ({"origin": "null"}, False),
        ({"origin": ""}, False),
        ({}, False),  # cookie-authenticated, no Origin, no htmx/JSON signal
        ({"hx-request": "true"}, True),
        ({"content-type": "application/json; charset=utf-8"}, True),
        ({"content-type": "application/x-www-form-urlencoded"}, False),
        ({"content-type": "text/plain"}, False),
    ],
)
def test_unsafe_requests_with_a_session_cookie(headers: dict[str, str], allowed: bool) -> None:
    assert origin_allowed("POST", {**HOST, **COOKIE, **headers}) is allowed


def test_no_origin_without_credential_cookies_is_a_non_browser_client() -> None:
    assert origin_allowed("POST", dict(HOST))
    assert origin_allowed("POST", {**HOST, "cookie": "as_theme_app=dark"})  # not a credential
    assert not origin_allowed("POST", {**HOST, "cookie": "as_theme_app=dark; as_panel=t.s"})
    assert not origin_allowed("DELETE", {**HOST, "cookie": "__Host-as_elev=x"})


def test_trusted_origins() -> None:
    trusted = frozenset({"http://admin.example:8443"})
    headers = {**HOST, **COOKIE, "origin": "http://admin.example:8443/"}
    assert origin_allowed("POST", headers, trusted_origins=trusted)
    assert origin_allowed("POST", {**headers, "sec-fetch-site": "cross-site"}, trusted_origins=trusted)
    assert not origin_allowed("POST", headers)


def test_trusted_origins_match_case_insensitively() -> None:
    """Settings keep the case an admin typed; browsers send scheme and host lower-case."""
    headers = {**HOST, **COOKIE, "origin": "http://admin.example:8443"}
    assert origin_allowed("POST", headers, trusted_origins=["http://Admin.Example:8443"])
    assert origin_allowed(
        "POST",
        {**headers, "origin": "HTTP://ADMIN.EXAMPLE:8443"},
        trusted_origins=["http://admin.example:8443"],
    )
    assert origin_allowed(
        "POST", {**headers, "origin": "https://admin.example"}, trusted_origins=["https://Admin.example:443/"]
    )
    assert not origin_allowed(
        "POST",
        {**headers, "origin": "http://admin.example:8444"},
        trusted_origins=["http://admin.example:8443"],
    )
    assert normalize_origin("http://Admin.Example:80/") == "http://admin.example"
    assert normalize_origin("http://[FD00::1]:8000") == "http://[fd00::1]:8000"
    assert normalize_origin("null") == "null"


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ({"origin": "http://control.local:8000"}, True),
        ({"origin": "http://evil.example"}, False),
        ({"origin": "null"}, False),
        ({"sec-fetch-site": "cross-site", "origin": "http://evil.example"}, False),
        ({}, True),  # browsers always send Origin on a handshake: none means a non-browser client
        (dict(COOKIE), True),
    ],
)
def test_websocket_handshakes(headers: dict[str, str], allowed: bool) -> None:
    assert origin_allowed("GET", {**HOST, **headers}, websocket=True) is allowed


def test_credential_cookie_names() -> None:
    assert {
        "as_session",
        "as_panel",
        "as_elev",
        "__Host-as_session",
        "__Host-as_panel",
        "__Host-as_elev",
    } == set(CREDENTIAL_COOKIES)
    assert has_credential_cookie("a=1; as_elev=xyz")
    assert not has_credential_cookie("as_session=")  # empty value is no credential
    assert not has_credential_cookie(None)


# --------------------------------------------------------------------------- middleware in the app
async def _mutate(request: Request) -> Response:
    return PlainTextResponse("done")


async def _socket(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_text("hello")
    await websocket.close()


@pytest.fixture
def csrf_client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    settings = make_settings(server={"trusted_origins": ["http://admin.example:8443"]})
    app = create_app(settings)
    app.router.routes[0:0] = [Route("/t/mutate", _mutate, methods=["POST"]), WebSocketRoute("/t/ws", _socket)]
    with TestClient(app) as client:
        yield client


def test_cross_site_fetch_metadata_is_refused(csrf_client: TestClient) -> None:
    response = csrf_client.post("/t/mutate", headers={"sec-fetch-site": "cross-site"})
    assert response.status_code == 403
    assert response.headers["content-security-policy"]  # refusals still carry the security headers


def test_foreign_origin_is_refused_same_origin_allowed(csrf_client: TestClient) -> None:
    assert csrf_client.post("/t/mutate", headers={"origin": "http://evil.example"}).status_code == 403
    assert csrf_client.post("/t/mutate", headers={"origin": "http://testserver"}).status_code == 200
    assert csrf_client.post("/t/mutate", headers={"origin": "http://admin.example:8443"}).status_code == 200
    assert csrf_client.post("/t/mutate", headers={"origin": "http://ADMIN.example:8443"}).status_code == 200


def test_cookie_form_post_without_origin_needs_htmx_or_json(csrf_client: TestClient) -> None:
    csrf_client.cookies.set("as_session", "x")
    assert csrf_client.post("/t/mutate", data={"a": "1"}).status_code == 403
    assert csrf_client.post("/t/mutate", data={"a": "1"}, headers={"hx-request": "true"}).status_code == 200
    assert csrf_client.post("/t/mutate", json={"a": 1}).status_code == 200
    csrf_client.cookies.clear()
    assert csrf_client.post("/t/mutate", data={"a": "1"}).status_code == 200  # no ambient credential


def test_safe_methods_and_real_pages_are_untouched(csrf_client: TestClient) -> None:
    assert csrf_client.get("/login", headers={"origin": "http://evil.example"}).status_code == 200
    assert csrf_client.post("/login", headers={"origin": "http://evil.example"}).status_code == 403


def test_websocket_origin_checks(csrf_client: TestClient) -> None:
    with csrf_client.websocket_connect("/t/ws", headers={"origin": "http://testserver"}) as ws:
        assert ws.receive_text() == "hello"
    with csrf_client.websocket_connect("/t/ws") as ws:  # non-browser client
        assert ws.receive_text() == "hello"
    with (
        pytest.raises(WebSocketDenialResponse) as denied,
        csrf_client.websocket_connect("/t/ws", headers={"origin": "http://evil.example"}),
    ):
        pass
    assert denied.value.status_code == 403
    with (
        pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)),
        csrf_client.websocket_connect("/ws/admin", headers={"origin": "null"}),
    ):
        pass
