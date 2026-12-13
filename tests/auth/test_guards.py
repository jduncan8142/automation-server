"""Shared guards (pages, API, sockets) and the §9.4 permission matrix."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from automation_server.app import create_app
from automation_server.auth.guards import (
    client_ip,
    current_user,
    current_user_async,
    kiosk_credential,
    panel_credential,
    require_api_user,
    require_page_user,
    session_hash,
)
from automation_server.auth.permissions import (
    ELEVATED_PANEL_PERMISSIONS,
    PANEL_PERMISSIONS,
    ROLE_PERMISSIONS,
    Permission,
    Role,
    has_permission,
    panel_permissions,
    permissions_for,
)
from automation_server.auth.sessions import UserSession, hash_sid
from automation_server.core.model import PanelAuthMode
from automation_server.services import Services
from automation_server.settings import Settings

P = Permission


# --------------------------------------------------------------------------- permission matrix
def test_permission_matrix_matches_the_architecture() -> None:
    assert permissions_for(Role.ADMIN) == frozenset(Permission)
    assert permissions_for("operator") == {P.PANEL_USE, P.PANEL_ADVANCED, P.STATUS_VIEW, P.CONTROLS_OPERATE}
    for perm in (P.CONFIG_EDIT, P.USERS_MANAGE, P.SECURITY_MANAGE):
        assert has_permission("admin", perm) and not has_permission("operator", perm)
    assert {P.PANEL_USE} == PANEL_PERMISSIONS
    assert {P.PANEL_USE, P.PANEL_ADVANCED} == ELEVATED_PANEL_PERMISSIONS
    assert panel_permissions(elevated=False) == PANEL_PERMISSIONS
    assert P.STATUS_VIEW not in panel_permissions(elevated=True)  # panels are devices, not users
    assert set(ROLE_PERMISSIONS) == set(Role)


def test_unknown_roles_and_permissions_get_nothing() -> None:
    assert permissions_for(None) == frozenset() and permissions_for("root") == frozenset()
    assert not has_permission("admin", "everything")


# --------------------------------------------------------------------------- page / API guards
def _user(role: str) -> UserSession:
    now = datetime.now(UTC)
    return UserSession("h", 1, "pat", role, None, now, now)


def _request(
    sessions: Any, session: dict[str, Any] | None = None, client: tuple[str, int] | None = None
) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/admin",
        "headers": [],
        "query_string": b"",
        "state": {"services": SimpleNamespace(auth=SimpleNamespace(sessions=sessions))},
        "session": session or {},
        "client": client,
    }
    return Request(scope)


def _sessions(role: str) -> Any:
    return SimpleNamespace(resolve=lambda sid: _user(role) if sid == "good" else None)


def test_page_guard_policy() -> None:
    anonymous = require_page_user(_request(_sessions("operator")), P.STATUS_VIEW)
    assert isinstance(anonymous, Response) and anonymous.status_code == 303
    assert anonymous.headers["location"] == "/login" and anonymous.headers["cache-control"] == "no-store"
    forbidden = require_page_user(_request(_sessions("operator"), {"sid": "good"}), P.CONFIG_EDIT)
    assert isinstance(forbidden, Response) and forbidden.status_code == 403
    assert forbidden.headers["cache-control"] == "no-store"
    allowed = require_page_user(_request(_sessions("operator"), {"sid": "good"}), P.STATUS_VIEW)
    assert isinstance(allowed, UserSession) and allowed.username == "pat"
    stale = require_page_user(_request(_sessions("admin"), {"sid": "revoked"}), P.STATUS_VIEW)
    assert isinstance(stale, Response) and stale.status_code == 303


def test_api_guard_policy() -> None:
    with pytest.raises(HTTPException) as unauth:
        require_api_user(_request(_sessions("operator")), P.STATUS_VIEW)
    assert unauth.value.status_code == 401 and unauth.value.headers == {"Cache-Control": "no-store"}
    with pytest.raises(HTTPException) as forbidden:
        require_api_user(_request(_sessions("operator"), {"sid": "good"}), P.USERS_MANAGE)
    assert forbidden.value.status_code == 403
    assert require_api_user(_request(_sessions("admin"), {"sid": "good"}), P.USERS_MANAGE).role == "admin"


async def test_current_user_variants() -> None:
    request = _request(_sessions("admin"), {"sid": "good"})
    assert current_user(request) is not None
    assert (await current_user_async(request)) is not None
    assert current_user(_request(_sessions("admin"), {"sid": 42})) is None  # malformed cookie payload
    assert session_hash(request) == hash_sid("good")
    assert session_hash(_request(_sessions("admin"))) is None


def test_client_ip_never_reads_forwarded_headers() -> None:
    request = _request(None, client=("::ffff:10.0.0.9", 1234))
    assert client_ip(request) == "10.0.0.9"
    assert client_ip(_request(None, client=("testclient", 1))) == "testclient"
    assert client_ip(_request(None)) is None
    spoofed = Request(
        {
            "type": "http",
            "headers": [(b"x-forwarded-for", b"10.66.66.66")],
            "client": ("192.168.1.5", 1),
            "state": {},
        }
    )
    assert client_ip(spoofed) == "192.168.1.5"


# --------------------------------------------------------------------------- panel credentials in the app
def _whoami(request: Request) -> Response:
    slug = request.query_params.get("slug")
    cred = (
        panel_credential(request, slug)
        if slug
        else kiosk_credential(request, request.query_params.get("panel"))
    )
    if cred is None:
        return JSONResponse({"panel": None}, 401)
    return JSONResponse({"panel": cred.slug, "mode": cred.mode.value, "holder": cred.holder})


@pytest.fixture
def make_app(make_settings: Callable[..., Settings]) -> Callable[..., Any]:
    def factory(**settings: Any) -> Any:
        app = create_app(make_settings(**settings))
        app.router.routes[0:0] = [Route("/t/whoami", _whoami)]
        return app

    return factory


def test_panel_credential_through_the_app(make_app: Callable[..., Any]) -> None:
    app = make_app()
    with TestClient(app, client=("192.0.2.31", 40000)) as client:
        svc: Services = client.app_state["services"]
        assert client.get("/t/whoami", params={"slug": "main"}).status_code == 401  # pairing, no cookie
        code, _ = svc.auth.panels.issue_pairing_code("main")
        result = svc.auth.panels.redeem_pairing_code(code, client_ip="192.0.2.31", user_agent=None)
        assert result is not None
        client.cookies.set("as_panel", result.cookie_value)
        body = client.get("/t/whoami", params={"slug": "main"}).json()
        assert body == {"panel": "main", "mode": "pairing", "holder": result.credential.holder}
        assert client.get("/t/whoami").json()["panel"] == "main"  # /kiosk resolution by cookie
        client.cookies.clear()
        panel = svc.repo.get_panel("main")
        assert panel is not None
        svc.repo.upsert_panel(
            panel.model_copy(
                update={"auth_mode": PanelAuthMode.ALLOWLIST, "allowed_cidrs": ("192.0.2.0/24",)}
            )
        )
        body = client.get("/t/whoami").json()
        assert body == {"panel": "main", "mode": "allowlist", "holder": "ip:192.0.2.31"}
        svc.repo.upsert_panel(panel.model_copy(update={"auth_mode": PanelAuthMode.OPEN}))
        assert client.get("/t/whoami", params={"panel": "main"}).json()["mode"] == "open"


def test_panel_cookie_uses_the_host_prefix_with_https(make_app: Callable[..., Any]) -> None:
    app = make_app(server={"https": True})
    with TestClient(app, base_url="https://testserver") as client:
        svc: Services = client.app_state["services"]
        code, _ = svc.auth.panels.issue_pairing_code("main")
        result = svc.auth.panels.redeem_pairing_code(code, client_ip=None, user_agent=None)
        assert result is not None
        client.cookies.set("as_panel", result.cookie_value)
        assert client.get("/t/whoami", params={"slug": "main"}).status_code == 401  # plain name ignored
        client.cookies.clear()
        client.cookies.set("__Host-as_panel", result.cookie_value)
        assert client.get("/t/whoami", params={"slug": "main"}).status_code == 200
