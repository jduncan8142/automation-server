"""Remembered-device cookies (``auth.devices``): parsing, tags bound to the account and the server key,
the per-browser cap, and the cookie flags."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime

import pytest
from starlette.responses import Response

from automation_server.auth.devices import (
    DEVICE_COOKIE_MAX_AGE,
    MAX_REMEMBERED,
    DeviceCookie,
    RememberedDevices,
    device_cookie_name,
    set_device_cookie,
)


@dataclass(frozen=True)
class Account:
    id: int
    username: str
    password_changed_at: datetime | None = datetime(2026, 10, 1, tzinfo=UTC)


ALICE = Account(1, "alice")
DEVICES = RememberedDevices(b"k" * 32)


def test_a_new_browser_gets_a_device_id_and_one_tag() -> None:
    value = DEVICES.remember(None, ALICE)
    cookie = DEVICES.parse(value)
    assert cookie is not None and len(cookie.device_id) == 22 and len(cookie.tags) == 1
    assert DEVICES.device_for(cookie, ALICE) == cookie.device_id
    assert DEVICES.remember(cookie, ALICE) == value  # signing in again changes nothing


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "short",
        "A" * 22 + ".",
        "A" * 22 + ".abc",
        "A" * 22 + "." + "B" * 16 + ".",
        "A" * 22 + ".Bx/" + "B" * 12,
        "A" * 21 + "!",
        "A" * 22 + ("." + "B" * 16) * (MAX_REMEMBERED + 1),  # longer than any cookie we issue
    ],
)
def test_malformed_cookies_are_ignored(raw: str | None) -> None:
    assert DEVICES.parse(raw) is None


def test_a_tag_is_bound_to_the_account_the_device_and_the_key() -> None:
    cookie = DEVICES.parse(DEVICES.remember(None, ALICE))
    assert cookie is not None
    assert DEVICES.device_for(cookie, Account(2, "alice")) is None  # re-created account (new id)
    assert DEVICES.device_for(cookie, Account(1, "bob")) is None
    assert DEVICES.device_for(cookie, replace(ALICE, password_changed_at=datetime.now(UTC))) is None
    assert DEVICES.device_for(DeviceCookie("Z" * 22, cookie.tags), ALICE) is None  # tag moved to a new id
    assert RememberedDevices(b"x" * 32).device_for(cookie, ALICE) is None  # another server's key
    assert DEVICES.device_for(None, ALICE) is None
    with pytest.raises(ValueError, match="16 bytes"):
        RememberedDevices(b"short")


def test_a_shared_browser_remembers_the_most_recent_accounts() -> None:
    value: str | None = None
    for n in range(MAX_REMEMBERED + 3):
        value = DEVICES.remember(DEVICES.parse(value), Account(n + 1, f"user{n}"))
    cookie = DEVICES.parse(value)
    assert cookie is not None and len(cookie.tags) == MAX_REMEMBERED
    newest = [Account(n + 1, f"user{n}") for n in range(3, MAX_REMEMBERED + 3)]
    assert all(DEVICES.device_for(cookie, account) == cookie.device_id for account in newest)
    assert DEVICES.device_for(cookie, Account(1, "user0")) is None  # the oldest were dropped
    again = DEVICES.parse(DEVICES.remember(cookie, newest[0]))  # signing in again moves it to the front
    assert again is not None and again.device_id == cookie.device_id and len(again.tags) == MAX_REMEMBERED
    assert DEVICES.device_for(DeviceCookie(again.device_id, again.tags[:1]), newest[0]) == again.device_id


@pytest.mark.parametrize(("https", "name"), [(False, "as_device"), (True, "__Host-as_device")])
def test_cookie_flags(https: bool, name: str) -> None:
    response = Response()
    set_device_cookie(response, DEVICES.remember(None, ALICE), https=https)
    header = response.headers["set-cookie"]
    assert device_cookie_name(https=https) == name and header.startswith(f"{name}=")
    assert "HttpOnly" in header and "SameSite=strict" in header and "Path=/" in header
    assert f"Max-Age={DEVICE_COOKIE_MAX_AGE}" in header and ("Secure" in header) is https
