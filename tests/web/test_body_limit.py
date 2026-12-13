"""Request-body limit (Wave 4 F01): an oversized body is refused before FastHTML (or anything) reads it."""

from __future__ import annotations

import asyncio
import resource
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from automation_server.web.middleware import (
    BODY_LIMIT_DEFAULT,
    BODY_LIMIT_SEED,
    BODY_LIMIT_SMALL,
    BodyLimitMiddleware,
    body_limit_for,
)

TWO_MB = 2 * 1024 * 1024
ORIGIN = {"origin": "http://testserver"}


def test_limits_by_path() -> None:
    assert body_limit_for("GET", "/login") == body_limit_for("HEAD", "/admin") == 0
    for path in ("/login", "/setup", "/pair", "/panel/main", "/panel/main/pin", "/kiosk", "/logout"):
        assert body_limit_for("POST", path) == BODY_LIMIT_SMALL, path
    assert body_limit_for("POST", "/admin/system/seed/preview") == BODY_LIMIT_SEED
    assert body_limit_for("POST", "/admin/users/new") == BODY_LIMIT_DEFAULT
    assert body_limit_for("POST", "/api/v1/controls/room.mute/actions") == BODY_LIMIT_DEFAULT
    assert body_limit_for("POST", "/panel/../admin/system/seed/import") == BODY_LIMIT_SMALL  # strictest wins


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/pair"), ("POST", "/login"), ("POST", "/setup"), ("GET", "/panel/x"), ("GET", "/login")],
)
def test_oversized_bodies_are_refused(client: TestClient, method: str, path: str) -> None:
    response = client.request(
        method,
        path,
        content=b"a" * TWO_MB,
        headers={**ORIGIN, "content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 413, response.text
    assert response.text == "Request body too large"
    assert response.headers["x-content-type-options"] == "nosniff"  # still leaves through the headers


def test_a_get_with_any_body_is_refused_but_an_empty_one_is_not(client: TestClient) -> None:
    assert client.request("GET", "/login", content=b"x=1").status_code == 413
    assert client.request("GET", "/login", headers={"content-length": "0"}).status_code == 200


def test_small_forms_still_work(client: TestClient) -> None:
    response = client.post("/pair", data={"code": "000000"}, headers=ORIGIN)
    assert response.status_code in (401, 429)  # a wrong code, not a size refusal


def test_streamed_body_is_cut_off(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(64):
            yield b"a" * 65536  # 4 MiB in total, no Content-Length

    response = client.post(
        "/login",
        content=chunks(),
        headers={**ORIGIN, "content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 413


def _run(app: Any, scope: Scope, bodies: list[bytes]) -> list[Message]:
    sent: list[Message] = []
    queue = [
        {"type": "http.request", "body": b, "more_body": i < len(bodies) - 1} for i, b in enumerate(bodies)
    ]

    async def receive() -> Message:
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def _scope(method: str, path: str, headers: list[tuple[bytes, bytes]]) -> Scope:
    return {"type": "http", "method": method, "path": path, "headers": headers, "query_string": b""}


def test_declared_length_is_refused_without_calling_the_app() -> None:
    called = False

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal called
        called = True

    sent = _run(BodyLimitMiddleware(app), _scope("POST", "/pair", [(b"content-length", b"300000000")]), [b""])
    assert not called
    assert sent[0]["status"] == 413


def test_streamed_overflow_replaces_the_apps_error_response() -> None:
    """The app's own reaction to the aborted read (here a 500 from an error middleware) never reaches
    the client; the 413 does, and the exception does not escape."""
    read = 0

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal read
        try:
            while True:
                message = await receive()
                read += len(message.get("body", b""))
                if not message.get("more_body"):
                    break
        except Exception:
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b"boom"})
            raise

    sent = _run(BodyLimitMiddleware(app), _scope("POST", "/login", []), [b"a" * 8192] * 8)
    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [413]
    assert read <= BODY_LIMIT_SMALL


def test_oversized_post_does_not_grow_memory(client: TestClient) -> None:
    """Regression for the measured case: a 300 MB POST /pair used to raise peak RSS by ~250 MB."""
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    body = b"a" * (64 * 1024 * 1024)
    response = client.post(
        "/pair", content=body, headers={**ORIGIN, "content-type": "application/x-www-form-urlencoded"}
    )
    del body
    assert response.status_code == 413
    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # The test client itself holds the 64 MiB body once; parsing it would add at least as much again.
    assert after - before < 100 * 1024, (before, after)
