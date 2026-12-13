"""``GET /kiosk``: the kiosk autostart URL routes a device to its panel or to ``/pair``
(architecture §4.3, §9.6, §14.3) — once per auth mode."""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient
from tests.web.test_kiosk_support import (
    add_panel,
    as_browser,
    kiosk_client,
    new_jar,
    pair,
    set_panel_auth,
    set_site_mode,
    svc_of,
)

from automation_server.core.model import PanelAuthMode
from automation_server.settings import Settings


def _location(client: TestClient, path: str = "/kiosk") -> str:
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["cache-control"] == "no-store"  # depends on cookies and the address
    return response.headers["location"]


def test_unpaired_device_goes_to_pair(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        assert _location(client) == "/pair"
        assert _location(client, "/kiosk?panel=main") == "/pair"  # a slug is not a credential


def test_pairing_cookie_goes_to_its_panel(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        add_panel(client, "lobby", "Lobby")
        lobby, main = new_jar(client), new_jar(client)
        with as_browser(client, lobby):
            pair(client, "lobby")
            assert _location(client) == "/panel/lobby"
            assert _location(client, "/kiosk?panel=main") == "/panel/lobby"  # the cookie wins
        with as_browser(client, main):
            pair(client, "main")
            assert _location(client) == "/panel/main"


def test_revoked_cookie_goes_back_to_pair(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        token_id = (client.cookies.get("as_panel") or "").split(".")[0]
        assert svc_of(client).auth.panels.revoke_token(token_id)
        assert _location(client) == "/pair"


def test_allowlisted_address_goes_to_its_panel(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings, client_addr=("192.0.2.31", 40000)) as client:
        set_panel_auth(client, "main", PanelAuthMode.ALLOWLIST, ("192.0.2.0/24",))
        assert _location(client) == "/panel/main"
    with kiosk_client(make_settings, client_addr=("10.9.9.9", 40000)) as other:
        set_panel_auth(other, "main", PanelAuthMode.ALLOWLIST, ("192.0.2.0/24",))
        assert _location(other) == "/pair"


def test_open_mode_uses_the_query_or_the_only_panel(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        set_site_mode(client, PanelAuthMode.OPEN)
        assert _location(client) == "/panel/main"  # the only panel
        assert _location(client, "/kiosk?panel=main") == "/panel/main"
        add_panel(client, "lobby", "Lobby")
        assert _location(client) == "/pair"  # two panels: which one is ambiguous
        assert _location(client, "/kiosk?panel=lobby") == "/panel/lobby"
        assert _location(client, "/kiosk?panel=nope") == "/pair"
        assert _location(client, "/kiosk?panel=Not_A_Slug") == "/pair"  # malformed: ignored


def test_open_query_never_opens_a_pairing_panel(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        add_panel(client, "lobby", "Lobby", auth_mode=PanelAuthMode.OPEN)
        assert _location(client, "/kiosk?panel=main") == "/pair"  # main still needs pairing
        assert _location(client, "/kiosk?panel=lobby") == "/panel/lobby"
