"""``/login`` and ``/logout`` through the real pages (architecture §9.1-9.2): generic errors, throttle
401 → 429 with ``Retry-After``, the dummy-hash path, hard disable, session rotation, safe ``next``,
logout revoking the session and closing its sockets."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.api.support import (
    OTHER_PASSWORD,
    PASSWORD,
    SAME_ORIGIN,
    add_user,
    app_settings,
    assert_csp_clean,
    login,
    running,
    svc_of,
)
from tests.web.test_admin_system_support import cheap_passwords

from automation_server.auth.devices import DEVICE_COOKIE_MAX_AGE
from automation_server.clock import FakeClock
from automation_server.live.protocol import CLOSE_UNAUTHORIZED
from automation_server.settings import Settings
from automation_server.web.pages.login import GENERIC_ERROR, safe_next


@pytest.fixture
def client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    with running(app_settings(make_settings)) as test_client:
        add_user(test_client, "alice")
        yield test_client


def _sid_hash(client: TestClient) -> str | None:
    me = svc_of(client)
    sessions = me.repo.list_sessions()
    return sessions[0].sid_hash if len(sessions) == 1 else None


def _audit(client: TestClient, action: str) -> list[Any]:
    svc = svc_of(client)
    client.portal.call(svc.audit.flush)
    return svc.repo.query_audit(action=action)


# --------------------------------------------------------------------------- page
def test_sign_in_page_renders_the_form(client: TestClient) -> None:
    page = client.get("/login")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    html = page.text
    assert 'action="/login"' in html and 'name="username"' in html and 'type="password"' in html
    assert 'data-theme="system"' in html  # app pages default to the system theme
    assert_csp_clean(html)


def test_success_rotates_the_session_and_goes_to_admin(client: TestClient) -> None:
    first = login(client, "alice")
    assert first.status_code == 303 and first.headers["location"] == "/admin"
    old_hash = _sid_hash(client)
    assert old_hash is not None
    again = login(client, "ALICE ")  # usernames are case-insensitive and trimmed
    assert again.status_code == 303
    svc = svc_of(client)
    assert svc.repo.get_session(old_hash) is None  # the pre-login session row is gone
    assert len(svc.repo.list_sessions()) == 1
    assert client.get("/admin").status_code == 200
    assert [r.actor_id for r in _audit(client, "login_ok")] == ["alice", "alice"]


def test_signed_in_users_skip_the_form(client: TestClient) -> None:
    login(client, "alice")
    response = client.get("/login", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/admin"
    nxt = client.get("/login?next=/admin/devices", follow_redirects=False)
    assert nxt.headers["location"] == "/admin/devices"


def test_unknown_user_and_wrong_password_look_the_same(client: TestClient) -> None:
    wrong = login(client, "alice", "definitely not the password")
    unknown = login(client, "mallory", "definitely not the password")
    assert wrong.status_code == unknown.status_code == 401
    assert GENERIC_ERROR in wrong.text and GENERIC_ERROR in unknown.text
    assert "definitely not the password" not in wrong.text  # the password is never echoed
    assert 'value="alice"' in wrong.text  # the username is kept
    reasons = sorted(r.detail["reason"] for r in _audit(client, "login_fail"))
    assert reasons == ["bad_password", "unknown_user"]


def test_unknown_users_are_verified_against_the_dummy_hash(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    passwords = svc_of(client).auth.passwords
    seen: list[str | None] = []
    original = passwords.verify

    def spy(password: str, pw_hash: str | None) -> tuple[bool, str | None]:
        seen.append(pw_hash)
        return original(password, pw_hash)

    monkeypatch.setattr(passwords, "verify", spy)
    assert login(client, "nobody-here", PASSWORD).status_code == 401
    assert seen == [None]  # verified (against the dummy hash), not skipped


def test_throttle_401_then_429_with_retry_after(client: TestClient) -> None:
    codes = [login(client, "alice", "nope, not this one either").status_code for _ in range(5)]
    assert codes == [401] * 5  # four free failures, the fifth starts a 1 s wait
    refused = login(client, "alice", PASSWORD)
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "1"
    assert "Too many sign-in attempts" in refused.text


def test_busy_verifier_sheds_with_429(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc_of(client).auth.passwords, "busy", lambda: True)
    response = login(client, "alice")
    assert response.status_code == 429 and response.headers["retry-after"] == "1"


def test_form_fields_come_from_the_body_only(client: TestClient) -> None:
    """A password in the query string (or a cookie) is never used (architecture §4.2 rule 5)."""
    client.cookies.set("password", PASSWORD)
    response = client.post(
        f"/login?password={PASSWORD.replace(' ', '+')}",
        data={"username": "alice"},
        headers=SAME_ORIGIN,
        follow_redirects=False,
    )
    assert response.status_code == 401


def test_cross_site_sign_in_is_refused(client: TestClient) -> None:
    response = login(client, "alice")
    assert response.status_code == 303
    evil = client.post(
        "/login", data={"username": "alice", "password": PASSWORD}, headers={"origin": "http://evil.example"}
    )
    assert evil.status_code == 403


def test_hard_disable_at_the_limit(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with running(app_settings(make_settings), clock=clock) as client:
        cheap_passwords(client)  # 100 real verifies, with a tiny Argon2 profile
        user = add_user(client, "bob")
        svc = svc_of(client)
        assert svc.settings.security.hard_disable_after == 100  # fixed at NIST's cap
        for _ in range(100):
            response = login(client, "bob", "this is the wrong password")
            assert response.status_code == 401
            client.portal.call(clock.advance, 1000.0)  # past every backoff
        assert svc.repo.get_user(user.id).active is False  # type: ignore[union-attr]
        assert login(client, "bob", PASSWORD).status_code == 401  # the right password no longer works
        assert [r.detail["reason"] for r in _audit(client, "user_disabled")] == ["failed_logins"]


def test_a_remembered_browser_signs_in_while_someone_else_holds_the_account_locked(
    make_settings: Callable[..., Settings],
) -> None:
    """Wave 4 F05: the clients that had signed in were remembered in memory, so after a restart (or
    from a new address) an attacker's wrong guesses locked the real admin's own browser out too."""
    settings = app_settings(make_settings)
    with running(settings) as client:
        add_user(client, "alice")
        first = login(client, "alice")
        assert first.status_code == 303
        cookie = next(c for c in first.headers.get_list("set-cookie") if c.startswith("as_device="))
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
        assert f"Max-Age={DEVICE_COOKIE_MAX_AGE}" in cookie and "Secure" not in cookie
        device = client.cookies.get("as_device")
        assert device
    with running(settings) as client:  # a restart: the same data dir, so the same secrets
        svc = svc_of(client)
        for n in range(9):  # an attacker elsewhere fails as alice; that charges the shared u: key
            svc.auth.login_throttle.attempt("u:alice", f"ip:10.66.0.{n}")
        assert login(client, "alice").status_code == 429  # a browser that never signed in waits
        client.cookies.set("as_device", device)
        again = login(client, "alice")
        assert again.status_code == 303  # her own browser has its own key, so it does not
        assert svc.auth.login_throttle.wait("u:alice") > 0  # and the attacker gained no free guesses
        renewed = next(c for c in again.headers.get_list("set-cookie") if c.startswith("as_device="))
        assert renewed.startswith(f"as_device={device.split('.')[0]}.")  # same device, re-issued


def test_https_names_the_device_cookie_with_the_host_prefix(make_settings: Callable[..., Settings]) -> None:
    with running(app_settings(make_settings, server={"https": True})) as client:
        client.base_url = "https://testserver"  # type: ignore[assignment]
        add_user(client, "alice")
        response = client.post(
            "/login",
            data={"username": "alice", "password": PASSWORD},
            headers={"origin": "https://testserver"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        cookie = next(c for c in response.headers.get_list("set-cookie") if "as_device=" in c)
        assert cookie.startswith("__Host-as_device=") and "Secure" in cookie and "Path=/" in cookie


def test_failed_sign_ins_under_unknown_names_are_masked_in_the_audit(client: TestClient) -> None:
    """Wave 4 F25: a password typed into the username box was stored verbatim as the audit actor."""
    login(client, "correct-horse-battery-typo-in-username", "whatever was in the box")
    login(client, "alice", "not her password at all")
    actors = sorted(r.actor_id or "" for r in _audit(client, "login_fail"))
    assert actors[0] == "alice"
    assert actors[1].startswith("unknown user #") and "correct-horse" not in actors[1]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/admin/devices", "/admin/devices"),
        ("/admin", "/admin"),
        ("/admin/audit?action=login_ok", "/admin/audit?action=login_ok"),
        ("/panel/main", "/panel/main"),
        ("//evil.example/admin", None),
        ("https://evil.example/admin", None),
        ("/\\evil.example", None),
        ("/admin/\t/evil.example", None),
        ("/admin/../..//evil.example", None),
        ("/admin/./x", None),
        ("/login", None),
        ("/api/v1/status", None),
        ("javascript:alert(1)", None),
        ("", None),
        (None, None),
        ("/admin/" + "x" * 600, None),
    ],
)
def test_safe_next(raw: object, expected: str | None) -> None:
    assert safe_next(raw) == expected


def test_next_is_followed_only_when_safe(client: TestClient) -> None:
    page = client.get("/login?next=/admin/users")
    assert 'name="next" value="/admin/users"' in page.text
    ok = login(client, "alice", next="/admin/users")
    assert ok.headers["location"] == "/admin/users"
    for bad in ("//evil.example", "https://evil.example/", "/\\evil.example"):
        response = login(client, "alice", next=bad)
        assert response.status_code == 303 and response.headers["location"] == "/admin", bad
    assert 'name="next"' not in client.get("/login?next=//evil.example").text


# --------------------------------------------------------------------------- logout
def test_logout_deletes_the_session_and_closes_its_sockets(client: TestClient) -> None:
    assert login(client, "alice").status_code == 303
    sid_hash = _sid_hash(client)
    assert sid_hash is not None
    with client.websocket_connect("/ws/admin") as ws:
        ws.send_json({"type": "hello", "build": ""})
        while ws.receive_json()["type"] != "snapshot":
            pass
        response = client.post("/logout", headers=SAME_ORIGIN, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
        frames = []
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                frames.append(ws.receive_json())
        assert closed.value.code == CLOSE_UNAUTHORIZED
        assert frames[-1] == {"type": "error", "code": "unauthorized", "message": ""}
    svc = svc_of(client)
    assert svc.repo.get_session(sid_hash) is None
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/login"
    assert [r.actor_id for r in _audit(client, "logout")] == ["alice"]


def test_logout_needs_a_same_origin_post(client: TestClient) -> None:
    login(client, "alice")
    assert client.post("/logout").status_code == 403  # cookie-authenticated, no Origin, no HX-Request
    assert client.get("/logout").status_code in (404, 405)
    assert client.get("/admin", follow_redirects=False).status_code == 200


def test_logout_without_a_session_just_redirects(client: TestClient) -> None:
    response = client.post("/logout", headers=SAME_ORIGIN, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_htmx_logout_uses_hx_redirect(client: TestClient) -> None:
    login(client, "alice")
    response = client.post("/logout", headers={"hx-request": "true", **SAME_ORIGIN}, follow_redirects=False)
    assert response.status_code == 204 and response.headers["hx-redirect"] == "/login"


def test_other_users_keep_their_sessions(client: TestClient) -> None:
    add_user(client, "carol", password=OTHER_PASSWORD, role="operator")
    assert login(client, "carol", OTHER_PASSWORD).status_code == 303
    carol = client.cookies.get("as_session")
    client.cookies.clear()
    assert login(client, "alice").status_code == 303
    client.post("/logout", headers=SAME_ORIGIN)
    client.cookies.clear()
    client.cookies.set("as_session", carol or "")
    assert client.get("/admin", follow_redirects=False).status_code == 200
    assert len(svc_of(client).repo.list_sessions()) == 1
