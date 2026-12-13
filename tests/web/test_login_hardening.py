"""Sign-in hardening found by the gates: correct logins from a shared address never build a backoff
(``Throttle.refund``), oversized forms are refused before they are processed, a sign-in over an
existing session closes that session's sockets, and ``next`` refuses percent-encoded dot segments."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tests.api.support import (
    OTHER_PASSWORD,
    PASSWORD,
    SAME_ORIGIN,
    add_user,
    app_settings,
    login,
    running,
    signed_in,
    svc_of,
)

from automation_server.auth.throttle import Throttle
from automation_server.clock import FakeClock
from automation_server.live.protocol import CLOSE_UNAUTHORIZED
from automation_server.settings import Settings
from automation_server.web.pages.login import MAX_FORM_BYTES, safe_next


@pytest.fixture
def client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    with running(app_settings(make_settings)) as test_client:
        yield test_client


# --------------------------------------------------------------------------- shared addresses
def test_correct_logins_from_a_shared_address_never_build_a_backoff(client: TestClient) -> None:
    """Security gate (high): once two usernames were tried from one address, every *successful* login
    used to leave one more failure on ``ip:<addr>``, until correct passwords got 429 for minutes."""
    add_user(client, "alice")
    add_user(client, "bob")
    assert login(client, "alice").status_code == 303
    assert login(client, "bob").status_code == 303
    assert login(client, "alcie").status_code == 401  # one typo: the address now has mixed subjects
    codes = [login(client, name).status_code for name in ["alice", "bob"] * 6]
    assert codes == [303] * 12
    throttle = svc_of(client).auth.login_throttle
    assert throttle.failures("ip:testclient") == 1  # only the typo stays (until forgotten)
    assert throttle.wait("ip:testclient") == 0


def test_refund_takes_back_exactly_the_advance_failure() -> None:
    clock = FakeClock()
    throttle = Throttle(clock, free=1, base_s=1.0)
    throttle.attempt("ip:a", subject="x")  # a real failure for x
    charge = throttle.attempt("ip:a", subject="y")  # y's attempt: counted in advance, armed a wait
    assert throttle.failures("ip:a") == 2 and throttle.wait("ip:a") > 0
    throttle.ok("ip:a", subject="y")  # mixed subjects: not reset
    throttle.refund("ip:a", at=charge.stamp)  # y succeeded: as if the attempt was never made
    assert throttle.failures("ip:a") == 1 and throttle.wait("ip:a") == 0


def test_refund_keeps_the_wait_of_a_failure_that_came_in_between() -> None:
    clock = FakeClock()
    throttle = Throttle(clock, free=1, base_s=1.0)
    throttle.attempt("ip:a", subject="x")
    mine = throttle.attempt("ip:a", subject="y")  # in flight (the slow verify)...
    asyncio.run(clock.advance(0.25))
    throttle.fail("ip:a")  # ...while another attempt fails on the same key
    throttle.refund("ip:a", at=mine.stamp)
    assert throttle.failures("ip:a") == 2
    assert throttle.wait("ip:a") == pytest.approx(1.0)  # the later failure's wait, for 2 failures


def test_refund_of_the_only_failure_forgets_the_key() -> None:
    throttle = Throttle(FakeClock())
    charge = throttle.attempt("ip:a", subject="x")
    throttle.refund("ip:a", at=charge.stamp)
    assert throttle.failures("ip:a") == 0 and len(throttle) == 0


# --------------------------------------------------------------------------- body size
def test_sign_in_works_with_multipart_forms(client: TestClient) -> None:
    """FastHTML's ``Form`` posts ``multipart/form-data`` (and FastHTML parses it before the handler)."""
    add_user(client, "alice")
    response = client.post(
        "/login",
        files={"username": (None, "alice"), "password": (None, PASSWORD)},
        headers=SAME_ORIGIN,
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.request.headers["content-type"].startswith("multipart/")
    wrong = client.post(
        "/login", files={"username": (None, "alice"), "password": (None, "nope")}, headers=SAME_ORIGIN
    )
    assert wrong.status_code == 401


def test_oversized_sign_in_forms_are_refused(client: TestClient) -> None:
    add_user(client, "alice")
    big = b"username=alice&password=" + b"x" * MAX_FORM_BYTES
    response = client.post(
        "/login",
        content=big,
        headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert response.status_code == 413
    chunked = client.post(
        "/login",
        content=iter([b"username=alice&password=", b"x" * MAX_FORM_BYTES, b"x"]),
        headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert chunked.status_code == 413
    bogus = client.post(
        "/login",
        content=b"username=alice",
        headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded", "content-length": "x"},
        follow_redirects=False,
    )
    assert bogus.status_code in (400, 413)
    assert svc_of(client).auth.login_throttle.failures("u:alice") == 0  # nothing was charged
    assert login(client, "alice").status_code == 303  # a normal form still works


def test_setup_reads_no_body_once_setup_is_done(client: TestClient) -> None:
    add_user(client, "alice")  # setup is over: the route is gone
    form = {**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"}
    assert client.post("/setup", content=b"token=x", headers=form).status_code == 404
    # An oversized body never reaches the app at all (Wave 4 F01: BodyLimitMiddleware answers first).
    response = client.post("/setup", content=b"token=" + b"x" * (MAX_FORM_BYTES * 4), headers=form)
    assert response.status_code == 413


def test_oversized_setup_forms_are_refused(client: TestClient) -> None:
    response = client.post(
        "/setup",
        content=b"token=" + b"x" * MAX_FORM_BYTES,
        headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 413


# --------------------------------------------------------------------------- session switch
def test_signing_in_again_closes_the_replaced_sessions_sockets(client: TestClient) -> None:
    signed_in(client, "alice")
    add_user(client, "bob", password=OTHER_PASSWORD)
    with client.websocket_connect("/ws/admin") as ws:
        ws.send_json({"type": "hello", "build": "test"})
        assert ws.receive_json()["type"] in ("snapshot", "presence")
        assert login(client, "bob", OTHER_PASSWORD).status_code == 303
        frames = []
        with pytest.raises(WebSocketDisconnect) as info:
            for _ in range(100):
                frames.append(ws.receive_json())
    assert info.value.code == CLOSE_UNAUTHORIZED


# --------------------------------------------------------------------------- next
@pytest.mark.parametrize(
    "raw",
    [
        "/admin/%2e%2e/%2e%2e/setup",
        "/admin/%2E%2E/kiosk",
        "/admin/.%2e/pair",
        "/admin/%2e/../x",
        "/panel/main/%2e%2e/%2e%2e/setup",
        "/admin/%2e",
    ],
)
def test_next_refuses_percent_encoded_dot_segments(raw: str) -> None:
    assert safe_next(raw) is None


def test_next_keeps_ordinary_encoded_paths() -> None:
    assert safe_next("/admin/users?q=a%20b") == "/admin/users?q=a%20b"
    assert safe_next("/admin/controls/room.lights") == "/admin/controls/room.lights"


def test_sign_in_alert_and_cli_hint_markup(client: TestClient) -> None:
    add_user(client, "alice")
    html = login(client, "alice", "wrong password here").text
    assert '<div class="error-summary-title">' in html  # full card width (no paragraph measure)
    assert '<code class="nowrap">automation-server user passwd &lt;name&gt;</code>' in html
