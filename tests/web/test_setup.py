"""``/setup``: first-run admin creation with the one-time token (architecture §9.3)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.api.support import PASSWORD, SAME_ORIGIN, add_user, app_settings, assert_csp_clean, running, svc_of

from automation_server.settings import Settings


@pytest.fixture
def client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    with running(app_settings(make_settings)) as test_client:
        yield test_client


def _token(client: TestClient) -> str:
    token = svc_of(client).secrets.setup_token()
    assert token
    return token


def _form(token: str, **overrides: str) -> dict[str, str]:
    return {
        "token": token,
        "username": "admin",
        "display_name": "Site Admin",
        "password": PASSWORD,
        "confirm": PASSWORD,
        **overrides,
    }


def _post(client: TestClient, form: dict[str, str]) -> Any:
    return client.post("/setup", data=form, headers=SAME_ORIGIN, follow_redirects=False)


def _audit(client: TestClient, action: str) -> list[Any]:
    svc = svc_of(client)
    client.portal.call(svc.audit.flush)
    return svc.repo.query_audit(action=action)


def test_setup_page_while_no_user_exists(client: TestClient) -> None:
    page = client.get("/setup")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert 'name="token"' in page.text and 'type="password"' in page.text
    assert _token(client) not in page.text  # the token is never put into the page
    assert_csp_clean(page.text)


def test_the_token_is_required_and_checked(client: TestClient) -> None:
    missing = _post(client, _form(""))
    wrong = _post(client, _form("not-the-token"))
    assert missing.status_code == wrong.status_code == 403
    assert "not valid" in wrong.text
    assert svc_of(client).repo.count_users() == 0
    assert len(_audit(client, "setup_fail")) == 2


def test_a_token_in_the_query_string_is_ignored(client: TestClient) -> None:
    form = _form("")
    response = client.post(f"/setup?token={_token(client)}", data=form, headers=SAME_ORIGIN)
    assert response.status_code == 403


def test_setup_creates_the_admin_signs_in_and_disappears(client: TestClient, make_settings: Any) -> None:
    svc = svc_of(client)
    token = _token(client)
    response = _post(client, _form(token, username=" Admin "))
    assert response.status_code == 303 and response.headers["location"] == "/admin"
    user = svc.repo.get_user_by_username("admin")
    assert user is not None and user.role == "admin" and user.display_name == "Site Admin"
    # this browser is a remembered device for the new admin, like after a sign-in (auth.devices)
    assert svc.auth.sessions.remembered_device(client.cookies.get("as_device"), user) is not None
    assert svc.secrets.setup_token() is None  # consumed
    assert client.get("/admin").status_code == 200  # signed in
    assert client.get("/setup").status_code == 404
    assert _post(client, _form(token)).status_code == 404
    assert svc.repo.count_users() == 1
    rows = _audit(client, "setup_completed")
    assert [r.actor_id for r in rows] == ["admin"]


def test_password_policy_and_confirmation(client: TestClient) -> None:
    token = _token(client)
    short = _post(client, _form(token, password="short", confirm="short"))
    assert short.status_code == 400 and "at least 15" in short.text
    mismatch = _post(client, _form(token, confirm=PASSWORD + "!"))
    assert mismatch.status_code == 400 and "do not match" in mismatch.text
    common = _post(client, _form(token, password="password12345678", confirm="password12345678"))
    assert common.status_code == 400
    bad_name = _post(client, _form(token, username="no spaces allowed"))
    assert bad_name.status_code == 400 and "lower-case" in bad_name.text
    assert PASSWORD not in mismatch.text  # passwords are never echoed
    assert svc_of(client).repo.count_users() == 0
    assert svc_of(client).secrets.setup_token() == token  # still usable


def test_404_once_a_user_exists(client: TestClient) -> None:
    token = _token(client)
    add_user(client, "someone")
    assert client.get("/setup").status_code == 404
    assert _post(client, _form(token)).status_code == 404


def test_404_when_the_setup_page_is_off(make_settings: Callable[..., Settings]) -> None:
    with running(app_settings(make_settings, security={"setup_page": False})) as client:
        assert client.get("/setup").status_code == 404
        assert _post(client, _form("anything")).status_code == 404


def test_404_without_a_token_file(client: TestClient) -> None:
    svc_of(client).secrets.consume_setup_token()
    assert client.get("/setup").status_code == 404


def test_setup_attempts_are_throttled(client: TestClient) -> None:
    codes = [_post(client, _form("wrong")).status_code for _ in range(5)]
    assert codes == [403] * 5
    refused = _post(client, _form(_token(client)))
    assert refused.status_code == 429 and refused.headers["retry-after"] == "1"


def test_the_token_field_is_a_one_time_code_not_a_password(client: TestClient) -> None:
    """UX gate: three password fields made password managers offer to save the token."""
    import re

    html = client.get("/setup").text
    token = re.search(r'<input[^>]*name="token"[^>]*>', html)
    assert token is not None
    assert 'type="text"' in token.group(0) and 'autocomplete="one-time-code"' in token.group(0)
    assert html.count('type="password"') == 2  # password + confirm only
    assert '<code class="nowrap">automation-server user create &lt;name&gt; --role admin</code>' in html


def test_a_bad_token_shows_the_error_summary_too(client: TestClient) -> None:
    wrong = _post(client, _form("not-the-token"))
    assert wrong.status_code == 403
    assert "Please fix the following" in wrong.text and 'role="alert"' in wrong.text  # the shared wording
    assert '<a href="#f-token">This setup token is not valid.</a>' in wrong.text
    assert "not-the-token" not in wrong.text  # never echoed back


def test_field_errors_put_focus_on_the_linked_summary(client: TestClient) -> None:
    """A failed submit focuses the summary (not the token field), and each entry links to its field."""
    import re

    page = _post(client, _form(_token(client), confirm="something different entirely"))
    assert page.status_code == 400
    html = page.text
    assert re.search(r'<div[^>]*\bautofocus\b[^>]*class="error-summary"', html)
    assert '<a href="#f-confirm">' in html and 'id="f-confirm"' in html
    token = re.search(r'<input[^>]*name="token"[^>]*>', html)
    assert token is not None and "autofocus" not in token.group(0)
    assert re.search(r'<input[^>]*name="token"[^>]*autofocus', client.get("/setup").text)  # a fresh form
    assert_csp_clean(html)


def test_the_token_hint_and_log_point_at_the_file(client: TestClient) -> None:
    """Wave 4 F35: the log names the token file (never the token), so the hint must not send operators
    looking for the token in the journal; a wildcard bind is logged with a usable address."""
    from automation_server.lifespan import reachable_host

    page = client.get("/setup").text
    assert "Printed in the server log" not in page and "secrets/setup_token" in page
    wildcard = "0.0.0.0"  # noqa: S104 - a configured bind address, not a bind
    assert reachable_host(wildcard) not in (wildcard, "")
    assert reachable_host("192.168.50.10") == "192.168.50.10" and reachable_host("::1") == "[::1]"
