"""``GET /``: to ``/admin`` with a live session, otherwise ``/login`` — or ``/setup`` on first run; the
sign-in card says where the first admin is created while no user exists."""

from __future__ import annotations

from collections.abc import Callable

from tests.api.support import SAME_ORIGIN, app_settings, running, signed_in, svc_of

from automation_server.settings import Settings


def test_home_redirects_by_session(make_settings: Callable[..., Settings]) -> None:
    with running(app_settings(make_settings)) as client:
        first = client.get("/", follow_redirects=False)
        assert first.status_code == 303 and first.headers["location"] == "/setup"  # no user yet
        signed_in(client, "alice")
        known = client.get("/", follow_redirects=False)
        assert known.status_code == 303 and known.headers["location"] == "/admin"
        client.post("/logout", headers=SAME_ORIGIN)
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_home_treats_a_revoked_session_as_signed_out(make_settings: Callable[..., Settings]) -> None:
    with running(app_settings(make_settings)) as client:
        signed_in(client, "alice")
        svc = svc_of(client)
        for session in svc.repo.list_sessions():
            svc.auth.sessions.revoke_hash(session.sid_hash)
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_first_run_sign_in_points_to_setup(make_settings: Callable[..., Settings]) -> None:
    """Someone browsing to a new server (no user yet) is told where the first admin is created."""
    with running(app_settings(make_settings)) as client:
        page = client.get("/login").text
        assert "No admin account yet" in page and 'href="/setup"' in page
        assert client.get("/setup").status_code == 200  # and the link works
        refused = client.post("/login", data={"username": "nobody", "password": "wrong"}, headers=SAME_ORIGIN)
        assert refused.status_code == 401 and 'href="/setup"' in refused.text
        signed_in(client, "alice")
        client.post("/logout", headers=SAME_ORIGIN)
        page = client.get("/login").text
        assert "No admin account yet" not in page and 'href="/setup"' not in page


def test_first_run_without_the_setup_page_names_the_command(make_settings: Callable[..., Settings]) -> None:
    with running(app_settings(make_settings, security={"setup_page": False})) as client:
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"
        page = client.get("/login").text
        assert "No admin account yet" in page and "automation-server user create" in page
        assert 'href="/setup"' not in page
