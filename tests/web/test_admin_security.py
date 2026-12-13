"""``/admin/security``: permission matrix, site PIN set/rotate (hash only, length bounds and length set
with the PIN, elevations end), panel access mode (open confirmed first; sockets of a tighter mode
closed), elevation timeouts (stale forms never undo other saves), sessions, elevations, pairing codes,
lockouts and the read-only admin networks (architecture §4.2 rule 8, §9.2, §9.5, §9.6)."""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient
from fasthtml.common import to_xml
from tests.web.test_admin_system_support import (
    assert_csp_safe,
    audit_rows,
    connected,
    hx_get,
    hx_post,
    login,
    make_user,
    open_panel_socket,
    open_socket,
    plain,
    session_cookie,
    svc_of,
    toast,
)

from automation_server.auth.pin import pepper_pin
from automation_server.auth.sessions import UserSession
from automation_server.db.repo import UserRecord
from automation_server.web.components.format import user_agent_label
from automation_server.web.pages.admin import security
from automation_server.web.pages.admin.security import (
    NetworksCard,
    load_model,
    session_handle,
)

ROUTES = [
    ("get", "/admin/security"),
    ("get", "/admin/security/cards/lockouts"),
    ("post", "/admin/security/pin"),
    ("post", "/admin/security/panel-mode"),
    ("post", "/admin/security/elevation"),
    ("post", "/admin/security/sessions/0123456789abcdef0123/revoke"),
    ("post", "/admin/security/elevations/0123456789abcdef0123/end"),
    ("post", "/admin/security/pairing/main/cancel"),
    ("post", "/admin/security/lockouts/clear"),
]


@pytest.mark.parametrize(("method", "url"), ROUTES)
def test_permission_matrix(client: TestClient, method: str, url: str) -> None:
    anonymous = client.request(method, url, headers={"HX-Request": "true"}, follow_redirects=False)
    assert anonymous.headers.get("hx-redirect") == "/login"
    login(client, "operator")
    assert (
        client.request(method, url, headers={"HX-Request": "true"}, follow_redirects=False).status_code == 403
    )


def test_page_renders_every_card(client: TestClient) -> None:
    login(client)
    response = client.get("/admin/security")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    html = response.text
    cards = ("pin", "access", "elevation", "lockouts", "elevations", "pairing", "networks", "sessions")
    for card in (*(f"{c}-card" for c in cards), "security-stats"):
        assert f'id="{card}"' in html, card
    assert "No site PIN yet" in html and "This session" in html and "Unrestricted" in html
    assert_csp_safe(html)


def test_card_refresh(client: TestClient) -> None:
    login(client)
    for card in security.CARDS:
        fragment = hx_get(client, f"/admin/security/cards/{card}").text
        assert (
            f'id="{card}-card"' in fragment and 'hx-swap-oob="true"' in fragment and "<html" not in fragment
        )
    assert hx_get(client, "/admin/security/cards/nope").status_code == 404
    assert hx_get(client, "/admin/security/cards/").status_code == 404  # fasthtml lets {card} be empty


def test_empty_path_segments_are_refused(client: TestClient) -> None:
    login(client)
    for url in (
        "/admin/security/sessions//revoke",
        "/admin/security/elevations//end",
        "/admin/security/pairing//cancel",
    ):
        response = hx_post(client, url)
        assert response.status_code == 200 and toast(response)[1] == "error", url  # type: ignore[index]


# --------------------------------------------------------------------------- PIN
def set_pin(client: TestClient, pin: str, again: str | None = None):
    return hx_post(
        client, "/admin/security/pin", {"pin": pin, "pin_confirm": pin if again is None else again}
    )


def test_set_pin_stores_only_a_peppered_hash(client: TestClient) -> None:
    login(client)
    response = set_pin(client, "482915")
    assert toast(response) == ("PIN set.", "success")
    assert "482915" not in response.text and 'id="security-stats"' in response.text
    svc = svc_of(client)
    record = svc.repo.get_site_pin()
    assert record is not None and "482915" not in record.pin_hash
    assert pepper_pin(svc.secrets.pin_pepper, "482915") not in record.pin_hash
    assert svc.auth.pins.verify("482915") and not svc.auth.pins.verify("482916")
    row = audit_rows(client, action="pin_changed")[0]
    assert row.target == "site" and row.detail["rotated"] is False and "482915" not in str(row.detail)


@pytest.mark.parametrize(
    ("pin", "again", "message"),
    [
        ("482", None, "exactly 6 digits"),
        ("482915739", None, "exactly 6 digits"),
        ("4829", None, "exactly 6 digits"),
        ("48a915", None, "digits only"),
        ("", None, "digits only"),
        ("111111", None, "Too easy to guess"),
        ("123456", None, "Too easy to guess"),
        ("987654", None, "Too easy to guess"),
        ("482915", "482916", "don't match"),
    ],
)
def test_pin_bounds_and_confirmation(client: TestClient, pin: str, again: str | None, message: str) -> None:
    login(client)
    response = set_pin(client, pin, again)
    assert message in response.text and toast(response) is None
    assert svc_of(client).repo.get_site_pin() is None


def test_length_changes_together_with_the_pin(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client)
    svc = svc_of(client)
    reloads: list[object] = []
    monkeypatch.setattr(svc.hub, "publish_reload", lambda slug=None: reloads.append(slug))
    page = client.get("/admin/security").text
    assert 'name="length"' in page and '<option value="6" selected' in page
    wrong = hx_post(client, "/admin/security/pin", {"length": "4", "pin": "482915", "pin_confirm": "482915"})
    assert "exactly 4 digits" in wrong.text and svc.repo.get_setting("pin.length") == 6
    bad = hx_post(client, "/admin/security/pin", {"length": "9", "pin": "4829", "pin_confirm": "4829"})
    assert "Choose 4 to 8 digits." in bad.text and svc.repo.get_site_pin() is None
    response = hx_post(client, "/admin/security/pin", {"length": "4", "pin": "4829", "pin_confirm": "4829"})
    assert toast(response) == ("PIN set (4 digits).", "success")
    assert svc.repo.get_setting("pin.length") == 4 and svc.auth.pins.verify("4829")
    assert reloads == [None]  # kiosks render their PIN pad for the new length
    row = audit_rows(client, action="pin_changed")[0]
    assert row.detail["length"] == 4 and row.detail["length_from"] == 6
    same = hx_post(client, "/admin/security/pin", {"length": "4", "pin": "7391", "pin_confirm": "7391"})
    assert toast(same) == ("PIN rotated.", "success") and reloads == [None]


def test_pin_length_follows_the_setting(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    svc.repo.set_setting("pin.length", 4)
    assert "exactly 4 digits" in set_pin(client, "482915").text
    assert toast(set_pin(client, "4829")) == ("PIN set.", "success")
    svc.repo.set_setting("pin.length", 8)
    assert toast(set_pin(client, "48291573")) == ("PIN rotated.", "success")
    assert svc.auth.pins.verify("48291573")


def test_rotating_the_pin_ends_elevations(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client)
    svc = svc_of(client)
    set_pin(client, "482915")
    panel = svc.repo.get_panel_record("main")
    assert panel is not None
    svc.auth.elevations.start(panel.id, "ip:10.0.0.9")
    ended: list[str] = []
    monkeypatch.setattr(svc.hub, "publish_elevation_end", ended.append)
    response = set_pin(client, "739104")
    assert toast(response) == ("PIN rotated; 1 unlocked panel locked again.", "success")
    assert len(svc.auth.elevations) == 0 and len(ended) == 1
    record = svc.repo.get_site_pin()
    assert record is not None and record.rotated_at is not None
    assert audit_rows(client, action="pin_changed")[0].detail == {
        "scope": "site",
        "rotated": True,
        "length": 6,
        "elevations_ended": 1,
    }


# --------------------------------------------------------------------------- panel access, timeouts
def test_panel_access_mode(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client)
    svc = svc_of(client)
    reloads: list[object] = []
    monkeypatch.setattr(svc.hub, "publish_reload", lambda slug=None: reloads.append(slug))
    ask = hx_post(client, "/admin/security/panel-mode", {"mode": "open"})
    assert toast(ask) is None and "Turn on open mode?" in ask.text and 'name="confirm_open"' in ask.text
    assert svc.repo.get_setting("panel.auth_mode") == "pairing" and reloads == []  # nothing saved yet
    keep = hx_get(client, "/admin/security/cards/access")
    assert "Turn on open mode?" not in keep.text and "Save panel access" in keep.text
    response = hx_post(client, "/admin/security/panel-mode", {"mode": "open", "confirm_open": "1"})
    assert toast(response) == ("Panels are open: anyone on the network can use them.", "warning")
    assert "Open mode is on" in response.text and svc.repo.get_setting("panel.auth_mode") == "open"
    following = [p.slug for p in svc.repo.list_panel_records() if p.auth_mode is None]
    assert reloads == following and following
    detail = audit_rows(client, action="config_changed")[0].detail
    assert detail["changes"] == {"panel.auth_mode": {"from": "pairing", "to": "open"}}
    assert detail["sockets_closed"] == 0
    same = hx_post(client, "/admin/security/panel-mode", {"mode": "open"})
    assert toast(same) == ("Panel access unchanged.", "info")
    bad = hx_post(client, "/admin/security/panel-mode", {"mode": "anyone"})
    assert "Choose how kiosks get access." in bad.text and svc.repo.get_setting("panel.auth_mode") == "open"


def test_a_stricter_mode_closes_kiosk_sockets_and_ends_elevations(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    svc = svc_of(client)
    svc.repo.set_setting("panel.auth_mode", "open")
    panel = svc.repo.get_panel_record("main")
    assert panel is not None and panel.auth_mode is None
    socket, conn = open_panel_socket(client, "main", ip="10.0.0.9")  # no credential: open mode
    admin_socket, admin = open_socket(client, user_id=1)
    elev_id = svc.auth.elevations.start(panel.id, "ip:10.0.0.9")
    ended: list[str] = []
    monkeypatch.setattr(svc.hub, "publish_elevation_end", ended.append)
    response = hx_post(client, "/admin/security/panel-mode", {"mode": "pairing"})
    assert toast(response) == ("Panel access is now pairing.", "success")
    assert socket.close_code == 1012 and not connected(client, conn)  # it must re-authorize to come back
    assert admin_socket.close_code is None and connected(client, admin)
    assert svc.auth.elevations.check(elev_id, panel_id=panel.id, holder="ip:10.0.0.9") is None
    assert len(ended) == 1
    detail = audit_rows(client, action="config_changed")[0].detail
    assert detail["sockets_closed"] == 1 and detail["elevations_ended"] == 1


def test_elevation_timeouts_are_bounded_and_applied(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    bad = hx_post(
        client,
        "/admin/security/elevation",
        {"set-elevation-idle-s": "1200", "set-elevation-absolute-s": "600"},
    )
    assert "Must not be longer than the hard lock" in bad.text
    assert svc.repo.get_setting("elevation.idle_s") == 120
    low = hx_post(
        client, "/admin/security/elevation", {"set-elevation-idle-s": "5", "set-elevation-absolute-s": "900"}
    )
    assert "Use 10 s" in plain(low.text)
    ok = hx_post(
        client, "/admin/security/elevation", {"set-elevation-idle-s": "60", "set-elevation-absolute-s": "600"}
    )
    assert toast(ok) == ("Elevation timeouts saved.", "success")
    assert svc.repo.get_setting("elevation.idle_s") == 60
    assert (svc.auth.elevations.idle_s, svc.auth.elevations.absolute_s) == (60.0, 600.0)


def test_a_stale_timeout_form_never_undoes_another_save(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    html = client.get("/admin/security").text
    assert 'name="base"' in html
    base = '{"elevation.idle_s":120,"elevation.absolute_s":900}'
    svc.repo.set_setting("elevation.absolute_s", 600)  # saved elsewhere after the page was opened
    only_idle = hx_post(
        client,
        "/admin/security/elevation",
        {"set-elevation-idle-s": "60", "set-elevation-absolute-s": "900", "base": base},
    )
    assert toast(only_idle) == ("Elevation timeouts saved.", "success")
    assert svc.repo.get_setting("elevation.idle_s") == 60
    assert svc.repo.get_setting("elevation.absolute_s") == 600  # untouched by the stale form
    clash = hx_post(
        client,
        "/admin/security/elevation",
        {"set-elevation-idle-s": "60", "set-elevation-absolute-s": "1200", "base": base},
    )
    assert "elsewhere since you opened this page" in clash.text and toast(clash) is None
    assert svc.repo.get_setting("elevation.absolute_s") == 600
    too_long = hx_post(
        client,
        "/admin/security/elevation",
        {
            "set-elevation-idle-s": "700",
            "set-elevation-absolute-s": "900",
            "base": '{"elevation.idle_s":60,"elevation.absolute_s":900}',
        },
    )
    assert "Must not be longer than the hard lock" in too_long.text  # checked against what is stored
    assert svc.repo.get_setting("elevation.idle_s") == 60


# --------------------------------------------------------------------------- live state
def test_sessions_can_be_revoked(client: TestClient) -> None:
    me = login(client)
    svc = svc_of(client)
    grace = make_user(client, "grace", role="operator", display_name="Grace Hopper")
    _, sid = session_cookie(client, grace)
    socket, _ = open_socket(client, user_id=grace.id, session_hash=sid)
    page = client.get("/admin/security").text
    assert "Grace Hopper" in page and session_handle(sid) in page and sid not in page
    assert 'aria-label="Sign out Grace Hopper"' in page and 'aria-label="Sign yourself out"' in page
    response = hx_post(client, f"/admin/security/sessions/{session_handle(sid)}/revoke")
    assert toast(response) == ("Signed grace out.", "success")
    assert svc.repo.get_session(sid) is None and socket.close_code == 4401
    row = audit_rows(client, action="session_revoked")[0]
    assert row.target == "grace" and row.detail["scope"] == "session"
    gone = hx_post(client, f"/admin/security/sessions/{session_handle(sid)}/revoke")
    assert toast(gone) == ("That session already ended.", "error")
    assert toast(hx_post(client, "/admin/security/sessions/not-a-handle/revoke"))[1] == "error"
    mine = svc.repo.list_sessions(me.id)[0].sid_hash
    own = hx_post(client, f"/admin/security/sessions/{session_handle(mine)}/revoke")
    assert own.headers["hx-redirect"] == "/login" and svc.repo.get_session(mine) is None


def test_elevations_are_listed_and_can_be_ended(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    me = login(client)
    svc = svc_of(client)
    panel = svc.repo.get_panel_record("main")
    assert panel is not None
    svc.auth.elevations.start(panel.id, "token:abcdefgh1234")
    model = load_model(svc, _me(client, me), None)
    assert len(model.elevations) == 1
    handle = model.elevations[0].handle
    page = client.get("/admin/security").text
    assert "kiosk abcdefgh" in page and handle in page
    ended: list[str] = []
    monkeypatch.setattr(svc.hub, "publish_elevation_end", ended.append)
    response = hx_post(client, f"/admin/security/elevations/{handle}/end")
    assert toast(response) == (f"{panel.name} is locked again.", "success")
    assert len(svc.auth.elevations) == 0 and len(ended) == 1
    row = audit_rows(client, action="elevation_end")[0]
    assert row.target == "panel:main" and row.detail == {"holder": "token:abcdefgh1234", "reason": "admin"}
    assert toast(hx_post(client, f"/admin/security/elevations/{handle}/end")) == (
        "That panel is already locked.",
        "error",
    )


def _me(client: TestClient, user: UserRecord) -> UserSession:
    svc = svc_of(client)
    live = svc.auth.sessions.resolve_hash(svc.repo.list_sessions(user.id)[0].sid_hash)
    assert live is not None
    return live


def test_pairing_codes_are_listed_never_shown_and_can_be_cancelled(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    code, _ = svc.auth.panels.issue_pairing_code("main")
    page = client.get("/admin/security").text
    assert "Main Room" in page and code not in page and "/admin/security/pairing/main/cancel" in page
    assert 'data-confirm-no="Keep code"' in page
    response = hx_post(client, "/admin/security/pairing/main/cancel")
    assert toast(response) == ("Pairing code for Main Room cancelled.", "success")
    assert svc.repo.list_pairing_codes(outstanding_only=True) == []
    # Wave 4 F21: the same row as cancelling on Admin → Panels (not the automatic "burned")
    row = audit_rows(client, action="pairing_code_cancelled")[0]
    assert row.target == "panel:main" and row.detail == {"codes": 1}
    assert audit_rows(client, action="pairing_codes_burned") == []
    assert toast(hx_post(client, "/admin/security/pairing/main/cancel"))[1] == "info"
    assert toast(hx_post(client, "/admin/security/pairing/nope/cancel"))[1] == "error"


def test_lockouts_alerts_and_clearing(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    for _ in range(6):
        svc.auth.login_throttle.fail("u:mallory")
        svc.auth.pair_throttle.fail("pair:ip:10.0.0.66")
    for _ in range(12):
        svc.auth.pin_failures.hit()
    html = client.get("/admin/security").text
    assert "user mallory" in html and "address 10.0.0.66" in html and "PIN guessing alert" in html
    stale = hx_post(client, "/admin/security/lockouts/clear", {"throttle": "login", "key": "u:nobody"})
    assert toast(stale) == ("That lockout already ended.", "info")
    wrong = hx_post(client, "/admin/security/lockouts/clear", {"throttle": "magic", "key": "u:mallory"})
    assert toast(wrong) == ("That lockout already ended.", "info")
    response = hx_post(client, "/admin/security/lockouts/clear", {"throttle": "login", "key": "u:mallory"})
    assert toast(response) == ("Lockout cleared.", "success") and "user mallory" not in response.text
    assert svc.auth.login_throttle.wait("u:mallory") == 0
    assert svc.auth.pair_throttle.wait("pair:ip:10.0.0.66") > 0
    row = audit_rows(client, action="lockout_cleared")[0]
    assert row.target == "u:mallory" and row.detail == {"throttle": "login"}


def test_locked_accounts_are_flagged(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    locky = make_user(client, "locky", role="operator")
    for _ in range(100):
        svc.repo.record_login_failure(locky.id)
    svc.repo.update_user(locky.id, active=False)
    html = client.get("/admin/security").text
    assert "locky was disabled after 100 failed sign-ins" in html
    assert "1 account locked · 0 throttled" in html and "Nothing is throttled right now" in html
    assert "No lockouts" not in html


def test_usernames_with_at_signs_keep_their_own_lockouts(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    make_user(client, "bob", role="operator")
    make_user(client, "bob@site", role="operator")
    for _ in range(6):
        svc.auth.login_throttle.fail("u:bob@site")
        svc.auth.login_throttle.fail("u:bob@10.0.0.7")
        svc.auth.login_throttle.fail("u:bob@device:" + "d" * 22)
    html = client.get("/admin/security").text
    assert "user bob@site" in html and "user bob from 10.0.0.7" in html and "bob from site" not in html
    assert "user bob on a remembered device" in html


def test_admin_networks_are_read_only(client: TestClient) -> None:
    me = login(client)
    svc = svc_of(client)
    model = load_model(svc, _me(client, me), "192.0.2.50")
    restricted = dataclasses.replace(model, admin_cidrs=("192.0.2.0/24", "192.168.1.0/24"))
    html = to_xml(NetworksCard(restricted))
    assert "192.0.2.0/24" in html and "2 networks" in html and "<form" not in html
    assert "Unrestricted" in to_xml(NetworksCard(model)) and "192.0.2.50" in to_xml(NetworksCard(model))


def test_the_elevation_store_internals_read_here_still_exist(client: TestClient) -> None:
    """``_system.elevations`` reads ``ElevationStore._lock`` / ``_entries`` until the store has a listing
    API (a promotion candidate): fail loudly here if they are renamed."""
    store = svc_of(client).auth.elevations
    assert hasattr(store, "_lock") and isinstance(store._entries, dict)
    assert hasattr(store, "idle_s") and hasattr(store, "absolute_s") and hasattr(store, "clock")


def test_user_agent_summary() -> None:
    chrome = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
    )
    assert user_agent_label(chrome) == "Chrome on Linux"
    safari = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605 Version/18.0 Safari/604.1"
    )
    assert user_agent_label(safari) == "Safari on iOS"
    assert user_agent_label("curl/8.5") == "Script or tool"
    assert user_agent_label(None) == "Unknown device"
