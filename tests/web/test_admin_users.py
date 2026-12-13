"""``/admin/users``: permission matrix (a refused page load gets the shell with an explanation), create
with the password policy, edit, guard rails (self, last active admin), password reset (your own needs
your current password), disable/enable/unlock, sign-out and delete — each ending sessions and closing
sockets where the architecture says so, a role change included (§4.2 rule 8, §9.1-§9.4) — plus ids
beyond SQLite's range and usernames with ``@``."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from tests.web.test_admin_system_support import (
    PASSWORD,
    assert_csp_safe,
    audit_actions,
    audit_rows,
    connected,
    hx_get,
    hx_post,
    login,
    make_user,
    open_socket,
    session_cookie,
    sign_in,
    svc_of,
    toast,
    triggers,
)

from automation_server.auth.sessions import UserSession
from automation_server.db.repo import UserRecord
from automation_server.web.pages.admin.users import _self_or_last_admin

NEW_PASSWORD = "seven ripe plums on a wooden table"


def create(client: TestClient, **fields: str):
    data = {
        "username": "maria",
        "display_name": "Maria Mitchell",
        "role": "operator",
        "password": NEW_PASSWORD,
        "confirm": NEW_PASSWORD,
        **fields,
    }
    return hx_post(client, "/admin/users", data)


# --------------------------------------------------------------------------- permissions
ROUTES = [
    ("get", "/admin/users"),
    ("get", "/admin/users/new"),
    ("post", "/admin/users"),
    ("post", "/admin/users/policy"),
    ("get", "/admin/users/1/edit"),
    ("post", "/admin/users/1"),
    ("get", "/admin/users/1/password"),
    ("post", "/admin/users/1/password"),
    ("post", "/admin/users/1/disable"),
    ("post", "/admin/users/1/enable"),
    ("post", "/admin/users/1/unlock"),
    ("post", "/admin/users/1/sessions"),
    ("post", "/admin/users/1/delete"),
]


@pytest.mark.parametrize(("method", "url"), ROUTES)
def test_anonymous_requests_go_to_sign_in(client: TestClient, method: str, url: str) -> None:
    headers = {"origin": "http://testserver"}
    response = client.request(method, url, headers=headers, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert response.headers["cache-control"] == "no-store"
    htmx = client.request(method, url, headers={**headers, "HX-Request": "true"}, follow_redirects=False)
    assert htmx.status_code == 401 and htmx.headers["hx-redirect"] == "/login"  # the shared admin guard


@pytest.mark.parametrize(("method", "url"), ROUTES)
def test_operators_are_refused(client: TestClient, method: str, url: str) -> None:
    login(client, "operator")
    response = client.request(method, url, headers={"HX-Request": "true"}, follow_redirects=False)
    assert response.status_code == 403


@pytest.mark.parametrize("page", ["users", "security", "settings", "brand"])
def test_a_refused_page_load_explains_itself_in_the_shell(client: TestClient, page: str) -> None:
    login(client, "operator")
    response = client.get(f"/admin/{page}", follow_redirects=False)
    assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    html = response.text
    assert "<html" in html and "have access to this page" in html and "<h1>No access</h1>" in html
    assert "Your role (operator)" in html and 'href="/admin/audit"' in html and 'class="sidebar"' in html
    assert_csp_safe(html)


def test_the_users_count_is_shown_only_to_those_who_manage_users(client: TestClient) -> None:
    login(client, "operator")
    html = client.get("/admin/audit").text
    assert 'href="/admin/users"' not in html  # operators get no Users entry at all (nor its count)
    login(client, "admin", "ada")
    html = client.get("/admin/audit").text
    users_link = html[
        html.index('href="/admin/users"') : html.index("</a>", html.index('href="/admin/users"'))
    ]
    assert 'class="nav-count"' in users_link


def test_admins_see_every_account(client: TestClient) -> None:
    me = login(client, "admin", "ada")
    make_user(client, "grace", role="operator", display_name="Grace Hopper")
    make_user(client, "linus", role="admin", active=False)
    page = client.get("/admin/users")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    html = page.text
    for needle in ("Grace Hopper", "@grace", "@linus", "Operator", "Disabled", "You", 'id="users-card"'):
        assert needle in html, needle
    assert f'popovertarget="user-menu-{me.id}"' in html
    assert 'aria-current="page"' in html and "admin-system.js" in html and 'id="confirm-dialog"' in html
    assert 'id="users-summary"' in html and "3 accounts · 2 admins · 1 disabled" in html
    assert html.count("Edit…") == 3 and "Change password…" in html  # phones use the menu's Edit
    assert 'class="sys-role-sub"' in html
    assert_csp_safe(html)


def test_row_actions_refresh_the_summary(client: TestClient) -> None:
    login(client)
    grace = make_user(client, "grace", role="operator")
    response = hx_post(client, f"/admin/users/{grace.id}/disable")
    assert re.search(r'<span hx-swap-oob="true" id="users-summary">[^<]*1 disabled</span>', response.text)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "edit"),
        ("get", "password"),
        ("post", "disable"),
        ("post", "enable"),
        ("post", "unlock"),
        ("post", "sessions"),
        ("post", "delete"),
        ("post", "password"),
    ],
)
def test_ids_beyond_sqlite_are_simply_unknown(client: TestClient, method: str, path: str) -> None:
    login(client)
    url = f"/admin/users/{10**26}/{path}"
    response = client.request(method, url, headers={"HX-Request": "true"}, follow_redirects=False)
    assert response.status_code == 200 and toast(response) == ("That user no longer exists.", "error")
    update = hx_post(client, f"/admin/users/{10**26}", {"display_name": "x", "role": "admin"})
    assert toast(update) == ("That user no longer exists.", "error")


def test_locked_and_throttled_accounts_are_marked(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    locked = make_user(client, "locky", role="operator")
    svc.repo.update_user(locked.id, active=False)
    for _ in range(100):
        svc.repo.record_login_failure(locked.id)
    make_user(client, "slow", role="operator")
    for _ in range(6):
        svc.auth.login_throttle.fail("u:slow")
    html = client.get("/admin/users").text
    assert "Locked" in html and "Disabled after 100 failed sign-ins" in html
    assert "Wait " in html and f"/admin/users/{locked.id}/unlock" in html


def test_usernames_with_at_signs_keep_their_own_throttle_state(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    bob = make_user(client, "bob", role="operator")
    make_user(client, "bob@site", role="operator")
    for _ in range(6):
        svc.auth.login_throttle.fail("u:bob@site")
    html = client.get("/admin/users").text
    assert html.count("Wait ") == 1
    row = html[html.index("@bob@site") :]
    assert "Wait " in row[: row.index("</tr>")]
    svc.repo.update_user(bob.id, active=False)
    for _ in range(100):
        svc.repo.record_login_failure(bob.id)
    hx_post(client, f"/admin/users/{bob.id}/unlock")
    assert svc.auth.login_throttle.wait("u:bob@site") > 0  # unlocking bob leaves bob@site alone


def test_usernames_ending_in_an_address_are_refused(client: TestClient) -> None:
    login(client)
    response = create(client, username="bob@10.0.0.5")
    assert "IP address" in response.text and svc_of(client).repo.get_user_by_username("bob@10.0.0.5") is None
    assert toast(create(client, username="bob@example")) == ("Created operator bob@example.", "success")


# --------------------------------------------------------------------------- create
def test_create_user_hashes_the_password_and_audits(client: TestClient) -> None:
    login(client)
    response = create(client)
    assert response.status_code == 200
    assert response.headers["hx-retarget"] == "#users-card" and response.headers["hx-reswap"] == "outerHTML"
    assert triggers(response)["sys:dialog-close"] is True
    assert toast(response) == ("Created operator maria.", "success")
    assert "Maria Mitchell" in response.text and NEW_PASSWORD not in response.text
    svc = svc_of(client)
    user = svc.repo.get_user_by_username("maria")
    assert user is not None and user.role == "operator" and user.display_name == "Maria Mitchell"
    assert user.pw_hash != NEW_PASSWORD and svc.auth.passwords.verify(NEW_PASSWORD, user.pw_hash)[0]
    rows = audit_rows(client, action="user_created")
    assert rows and rows[0].target == "maria" and rows[0].actor_id == "admin1"
    assert NEW_PASSWORD not in str(rows[0].detail)


@pytest.mark.parametrize(
    ("fields", "field", "message"),
    [
        ({"password": "short", "confirm": "short"}, "password", "at least 15"),
        ({"password": "password12345678", "confirm": "password12345678"}, "password", "too common"),
        ({"confirm": "something else entirely"}, "confirm", "don't match"),
        ({"username": "Bad Name!"}, "username", "lower-case"),
        ({"username": ""}, "username", "lower-case"),
        ({"role": "root"}, "role", "Choose a role"),
        (
            {"password": "maria maria maria maria", "confirm": "maria maria maria maria"},
            "password",
            "repeats",
        ),
    ],
)
def test_create_user_refuses_bad_input(client: TestClient, fields: dict, field: str, message: str) -> None:
    login(client)
    response = create(client, **fields)
    assert response.status_code == 200 and "hx-retarget" not in response.headers
    assert message in response.text and f'id="f-{field}-error"' in response.text
    assert "sys:dialog-close" not in triggers(response)
    assert svc_of(client).repo.get_user_by_username("maria") is None
    password = fields.get("password", NEW_PASSWORD)
    assert f'value="{password}"' not in response.text  # passwords are never echoed


def test_duplicate_usernames_are_refused(client: TestClient) -> None:
    login(client)
    make_user(client, "maria", role="operator")
    response = create(client, username="Maria")
    assert "already taken" in response.text
    assert svc_of(client).repo.count_users() == 2


def test_live_policy_feedback(client: TestClient) -> None:
    login(client)
    assert (
        "Meets the password policy" in hx_post(client, "/admin/users/policy", {"password": NEW_PASSWORD}).text
    )
    weak = hx_post(client, "/admin/users/policy", {"password": "short"}).text
    assert "at least 15" in weak and "is-bad" in weak
    named = hx_post(
        client, "/admin/users/policy", {"password": "maria-maria-2024!!", "username": "maria"}
    ).text
    assert "is-bad" in named
    assert 'id="pw-feedback"' in hx_post(client, "/admin/users/policy", {"password": ""}).text


def test_dialog_fragments_render_without_the_shell(client: TestClient) -> None:
    me = login(client)
    for url in ("/admin/users/new", f"/admin/users/{me.id}/edit", f"/admin/users/{me.id}/password"):
        fragment = hx_get(client, url).text
        assert "<html" not in fragment and 'id="sys-dialog-title"' in fragment, url
        assert_csp_safe(fragment)
    assert (
        "You can't change the role of your own account." in hx_get(client, f"/admin/users/{me.id}/edit").text
    )
    missing = hx_get(client, "/admin/users/999/edit")
    assert (
        toast(missing) == ("That user no longer exists.", "error") and missing.headers["hx-reswap"] == "none"
    )


# --------------------------------------------------------------------------- edit and guard rails
def test_edit_display_name_and_role(client: TestClient) -> None:
    login(client)
    grace = make_user(client, "grace", role="operator")
    response = hx_post(client, f"/admin/users/{grace.id}", {"display_name": "Grace H.", "role": "admin"})
    assert toast(response) == ("Saved grace.", "success")
    updated = svc_of(client).repo.get_user(grace.id)
    assert updated is not None and updated.role == "admin" and updated.display_name == "Grace H."
    row = audit_rows(client, action="user_updated")[0]
    assert row.detail["changes"]["role"] == {"from": "operator", "to": "admin"}
    again = hx_post(client, f"/admin/users/{grace.id}", {"display_name": "Grace H.", "role": "admin"})
    assert toast(again) == ("Nothing changed.", "info")


def test_a_role_change_closes_the_users_sockets(client: TestClient) -> None:
    login(client)
    grace = make_user(client, "grace", role="admin")
    _, sid = session_cookie(client, grace)
    socket, conn = open_socket(client, user_id=grace.id, session_hash=sid)
    renamed = hx_post(client, f"/admin/users/{grace.id}", {"display_name": "Grace", "role": "admin"})
    assert toast(renamed) == ("Saved grace.", "success") and socket.close_code is None
    demoted = hx_post(client, f"/admin/users/{grace.id}", {"display_name": "Grace", "role": "operator"})
    assert toast(demoted) == ("Saved grace.", "success")
    assert socket.close_code == 4401 and not connected(client, conn)
    assert svc_of(client).repo.get_session(sid) is not None  # still signed in, with the new role


def test_nobody_can_demote_disable_or_delete_themselves(client: TestClient) -> None:
    me = login(client)
    make_user(client, "second", role="admin")  # another admin exists: only the self rule applies
    demote = hx_post(client, f"/admin/users/{me.id}", {"display_name": "", "role": "operator"})
    assert "You can't change the role of your own account." in demote.text
    disable = hx_post(client, f"/admin/users/{me.id}/disable")
    assert toast(disable) == ("You can't disable your own account.", "error")
    assert disable.headers["hx-reswap"] == "none"
    delete = hx_post(client, f"/admin/users/{me.id}/delete")
    assert toast(delete) == ("You can't delete your own account.", "error")
    record = svc_of(client).repo.get_user(me.id)
    assert record is not None and record.active and record.role == "admin"
    assert "user_disabled" not in audit_actions(client)


def _session(user: UserRecord) -> UserSession:
    now = datetime.now(UTC)
    return UserSession("h", user.id, user.username, user.role, None, now, now + timedelta(hours=1))


def _record(uid: int, role: str = "admin", active: bool = True) -> UserRecord:
    now = datetime.now(UTC)
    return UserRecord(uid, f"user{uid}", None, role, "x", active, 0, now, now, None, None)


def test_the_last_active_admin_is_protected() -> None:
    me = _session(_record(1))
    other_admin = _record(2)
    assert _self_or_last_admin(other_admin, me, 1, "disable") == (
        "user2 is the last active admin; make another admin first."
    )
    assert _self_or_last_admin(other_admin, me, 2, "disable") is None
    assert _self_or_last_admin(_record(3, role="operator"), me, 1, "delete") is None
    assert _self_or_last_admin(_record(4, active=False), me, 1, "delete") is None
    assert _self_or_last_admin(_record(1), me, 2, "delete") == "You can't delete your own account."


def test_the_last_active_admin_cannot_be_demoted_through_the_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    target = make_user(client, "boss", role="admin")
    repo = svc_of(client).repo
    real = repo.list_users
    monkeypatch.setattr(repo, "list_users", lambda: [u for u in real() if u.id == target.id])  # boss alone
    response = hx_post(client, f"/admin/users/{target.id}", {"display_name": "", "role": "operator"})
    assert "boss is the last active admin" in response.text
    disable = hx_post(client, f"/admin/users/{target.id}/disable")
    assert toast(disable) == ("boss is the last active admin; make another admin first.", "error")
    record = repo.get_user(target.id)
    assert record is not None and record.role == "admin" and record.active


# --------------------------------------------------------------------------- credentials end at once
def test_disable_ends_sessions_and_closes_sockets(client: TestClient) -> None:
    login(client)
    grace = make_user(client, "grace", role="operator")
    _, grace_sid = session_cookie(client, grace)
    socket, conn = open_socket(client, user_id=grace.id, session_hash=grace_sid)
    response = hx_post(client, f"/admin/users/{grace.id}/disable")
    assert toast(response) == ("Disabled grace.", "success") and 'id="users-card"' in response.text
    svc = svc_of(client)
    record = svc.repo.get_user(grace.id)
    assert record is not None and not record.active
    assert svc.repo.list_sessions(grace.id) == []
    assert socket.close_code == 4401 and not connected(client, conn)
    row = audit_rows(client, action="user_disabled")[0]
    assert row.target == "grace" and row.detail["sessions_ended"] == 1
    again = hx_post(client, f"/admin/users/{grace.id}/disable")
    assert toast(again) == ("grace is already disabled.", "error")


def test_enable_and_unlock(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    grace = make_user(client, "grace", role="operator", active=False)
    hx_post(client, f"/admin/users/{grace.id}/enable")
    record = svc.repo.get_user(grace.id)
    assert record is not None and record.active
    locky = make_user(client, "locky", role="operator")
    for _ in range(100):
        svc.repo.record_login_failure(locky.id)
    svc.repo.update_user(locky.id, active=False)
    for _ in range(8):
        svc.auth.login_throttle.fail("u:locky")
    assert svc.auth.login_throttle.wait("u:locky") > 0
    response = hx_post(client, f"/admin/users/{locky.id}/unlock")
    assert toast(response) == ("Unlocked locky.", "success")
    record = svc.repo.get_user(locky.id)
    assert record is not None and record.active and record.consecutive_failures == 0
    assert svc.auth.login_throttle.wait("u:locky") == 0
    assert {"user_enabled", "user_unlocked"} <= set(audit_actions(client))


def test_password_reset_enforces_the_policy_and_signs_the_user_out(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    grace = make_user(client, "grace", role="operator")
    _, grace_sid = session_cookie(client, grace)
    socket, conn = open_socket(client, user_id=grace.id, session_hash=grace_sid)
    weak = hx_post(client, f"/admin/users/{grace.id}/password", {"password": "short", "confirm": "short"})
    assert (
        "at least 15" in weak.text
        and svc.auth.passwords.verify(PASSWORD, svc.repo.get_user(grace.id).pw_hash)[0]
    )
    assert socket.close_code is None
    response = hx_post(
        client, f"/admin/users/{grace.id}/password", {"password": NEW_PASSWORD, "confirm": NEW_PASSWORD}
    )
    assert toast(response) == ("New password set for grace.", "success")
    assert triggers(response)["sys:dialog-close"] is True
    record = svc.repo.get_user(grace.id)
    assert record is not None and svc.auth.passwords.verify(NEW_PASSWORD, record.pw_hash)[0]
    assert svc.repo.list_sessions(grace.id) == []
    assert socket.close_code == 4401 and not connected(client, conn)
    row = audit_rows(client, action="user_password_reset")[0]
    assert row.target == "grace" and NEW_PASSWORD not in str(row.detail)


def test_resetting_your_own_password_keeps_this_session(client: TestClient) -> None:
    me = login(client)
    svc = svc_of(client)
    mine = svc.repo.list_sessions(me.id)[0].sid_hash
    _, other = session_cookie(client, me)
    form = hx_get(client, f"/admin/users/{me.id}/password").text
    assert 'name="current"' in form and "Change your password" in form
    response = hx_post(
        client,
        f"/admin/users/{me.id}/password",
        {"current": PASSWORD, "password": NEW_PASSWORD, "confirm": NEW_PASSWORD},
    )
    assert toast(response) == ("Your password was changed.", "success")
    assert [s.sid_hash for s in svc.repo.list_sessions(me.id)] == [mine]
    assert other != mine
    assert client.get("/admin/users", follow_redirects=False).status_code == 200


def test_your_own_password_needs_the_current_one(client: TestClient) -> None:
    me = login(client)
    svc = svc_of(client)
    before = svc.repo.get_user(me.id)
    assert before is not None
    _, other = session_cookie(client, me)
    data = {"current": "not my password at all", "password": NEW_PASSWORD, "confirm": NEW_PASSWORD}
    response = hx_post(client, f"/admin/users/{me.id}/password", data)
    assert "That is not your current password." in response.text and toast(response) is None
    assert svc.repo.get_user(me.id).pw_hash == before.pw_hash  # type: ignore[union-attr]
    assert svc.repo.get_session(other) is not None  # nothing was signed out
    row = audit_rows(client, action="login_fail")[0]
    assert row.detail == {"reason": "bad_password", "context": "password_change"}
    for _ in range(6):
        hx_post(client, f"/admin/users/{me.id}/password", data)
    throttled = hx_post(client, f"/admin/users/{me.id}/password", {**data, "current": PASSWORD})
    assert "Too many wrong passwords" in throttled.text  # the sign-in throttle applies
    assert svc.repo.get_user(me.id).pw_hash == before.pw_hash  # type: ignore[union-attr]
    other_admin = make_user(client, "grace", role="operator")
    reset = hx_get(client, f"/admin/users/{other_admin.id}/password").text
    assert 'name="current"' not in reset  # resetting someone else's needs no current password


def test_sign_out_everywhere_closes_every_session(client: TestClient) -> None:
    me = login(client)
    svc = svc_of(client)
    grace = make_user(client, "grace", role="operator")
    sids = [session_cookie(client, grace)[1] for _ in range(2)]
    sockets = [open_socket(client, user_id=grace.id, session_hash=s) for s in sids]
    response = hx_post(client, f"/admin/users/{grace.id}/sessions")
    assert toast(response) == ("Ended 2 sessions of grace.", "success")
    assert svc.repo.list_sessions(grace.id) == []
    assert all(sock.close_code == 4401 for sock, _ in sockets)
    assert audit_rows(client, action="session_revoked")[0].detail["count"] == 2
    _, extra = session_cookie(client, me)
    mine = hx_post(client, f"/admin/users/{me.id}/sessions")
    assert toast(mine) == ("Ended 1 session of admin1.", "success")
    assert len(svc.repo.list_sessions(me.id)) == 1  # the one in use stays
    assert svc.repo.get_session(extra) is None


def test_delete_user(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    grace = make_user(client, "grace", role="operator")
    _, sid = session_cookie(client, grace)
    socket, _ = open_socket(client, user_id=grace.id, session_hash=sid)
    response = hx_post(client, f"/admin/users/{grace.id}/delete")
    assert toast(response) == ("Deleted grace.", "success") and "@grace" not in response.text
    assert svc.repo.get_user(grace.id) is None and svc.repo.list_sessions(grace.id) == []
    assert socket.close_code == 4401
    assert audit_rows(client, action="user_deleted")[0].target == "grace"
    gone = hx_post(client, f"/admin/users/{grace.id}/delete")
    assert toast(gone) == ("That user no longer exists.", "error")


def test_without_htmx_actions_redirect_back(client: TestClient) -> None:
    login(client)
    grace = make_user(client, "grace", role="operator", active=False)
    response = client.post(
        f"/admin/users/{grace.id}/enable", headers={"origin": "http://testserver"}, follow_redirects=False
    )
    assert response.status_code == 303 and response.headers["location"] == "/admin/users"


def test_a_disabled_session_cannot_use_the_page(client: TestClient) -> None:
    user = login(client)
    svc_of(client).repo.update_user(user.id, active=False)
    response = client.get("/admin/users", follow_redirects=False)
    assert response.status_code == 303
    sign_in(client, make_user(client, "fresh", role="admin"))
    assert client.get("/admin/users", follow_redirects=False).status_code == 200
