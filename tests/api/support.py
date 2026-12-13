"""Helpers shared by the admin-core tests (``tests/api`` and ``tests/web/test_{login,setup,home,admin_*}``).

Apps run against a copy of ``examples/demo`` (``make_settings`` from ``tests/conftest.py``) with the
cheaper OWASP Argon2 profile so sign-in tests stay fast.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from fastapi.testclient import TestClient
from httpx import Response

from automation_server.app import create_app
from automation_server.clock import Clock
from automation_server.db.repo import UserRecord
from automation_server.services import Services
from automation_server.settings import Settings

PASSWORD = "the river runs deep at midnight"
OTHER_PASSWORD = "a quiet harbor under winter stars"
SAME_ORIGIN = {"origin": "http://testserver"}
HX = {"hx-request": "true", "origin": "http://testserver"}
"""Headers of an htmx request from the page itself."""
JSON_ORIGIN = {"origin": "http://testserver"}

_STYLE_ATTR = re.compile(r"<[^>]+\sstyle\s*=", re.IGNORECASE)
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.IGNORECASE | re.DOTALL)


def app_settings(make_settings: Callable[..., Settings], **overrides: Any) -> Settings:
    security = {"argon2_profile": "owasp", **overrides.pop("security", {})}
    return make_settings(security=security, **overrides)


@contextmanager
def running(settings: Settings, *, clock: Clock | None = None) -> Iterator[TestClient]:
    """``TestClient(create_app(settings))`` as a context manager (the lifespan runs)."""
    with TestClient(create_app(settings, clock=clock)) as client:
        yield client


def svc_of(client: TestClient) -> Services:
    return client.app_state["services"]


def add_user(
    client: TestClient,
    username: str,
    *,
    role: str = "admin",
    password: str = PASSWORD,
    display_name: str | None = None,
) -> UserRecord:
    svc = svc_of(client)
    return svc.repo.create_user(
        username, role=role, pw_hash=svc.auth.passwords.hash(password), display_name=display_name
    )


def login(client: TestClient, username: str, password: str = PASSWORD, **form: str) -> Response:
    """POST the sign-in form (same-origin) without following the redirect."""
    return client.post(
        "/login",
        data={"username": username, "password": password, **form},
        headers=SAME_ORIGIN,
        follow_redirects=False,
    )


def signed_in(client: TestClient, username: str, *, role: str = "admin") -> UserRecord:
    """Create a user and sign the client in as them."""
    user = add_user(client, username, role=role)
    response = login(client, username)
    assert response.status_code == 303, response.text
    return user


def assert_csp_clean(html: str) -> None:
    """No ``style=`` attributes and no executable inline scripts (JSON data blocks are fine)."""
    assert not _STYLE_ATTR.search(html), "style= attribute found"
    for attrs, body in _SCRIPT.findall(html):
        if body.strip():
            assert 'type="application/json"' in attrs, f"inline script body: {body[:80]!r}"
