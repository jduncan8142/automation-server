"""Remembered devices for the sign-in throttle (architecture §9.1; NIST SP 800-63B-4 §3.2.2).

A successful sign-in sets ``as_device`` (``__Host-as_device`` with HTTPS): HttpOnly, SameSite=Strict,
``Path=/``, 400 days, re-issued on every sign-in so its lifetime slides (:func:`set_device_cookie`).
Its value is ``<device id>.<tag>[.<tag>…]``: a random device id and one tag per account that signed in
from this browser, most recent first, at most :data:`MAX_REMEMBERED` (a shared admin laptop). A tag is
``HMAC-SHA256(key, device id | user id | username | password_changed_at)`` cut to 96 bits, so:

- it cannot be forged, or moved to another browser or account, without the server key (derived from
  ``secrets/session_key``, :attr:`SecretStore.login_key`);
- it survives a restart and a new DHCP address: nothing is kept in memory or in the database;
- a password change, or deleting and re-creating the account, invalidates every tag of that account.

The cookie is **not a credential**: it never signs anyone in and is not a CSRF credential cookie. It
only picks the throttle key. An attempt for an account this browser remembers is throttled on
``u:<name>@device:<id>`` (``auth.throttle.login_keys``) instead of the shared ``u:<name>``, so an
attacker elsewhere who holds ``u:<name>`` locked cannot lock the real user out. NIST allows exactly
this: attempts from devices the subscriber authenticated from before may be treated apart.

Failures from a remembered device still count towards the hard disable (``users.consecutive_failures``).
NIST caps consecutive failures on the account whoever makes them, and a copied cookie must not buy
unlimited guesses. A success resets that counter, so a user who signs in from a remembered device undoes
an attacker's progress towards the disable.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from starlette.responses import Response

from automation_server.auth import DEVICE_COOKIE, cookie_name

__all__ = [
    "DEVICE_COOKIE_MAX_AGE",
    "MAX_REMEMBERED",
    "DeviceCookie",
    "RememberedDevices",
    "device_cookie_name",
    "set_device_cookie",
]

DEVICE_COOKIE_MAX_AGE: Final = 400 * 24 * 3600
"""400 days, the browser cap (RFC 6265bis §5.5); re-issued on every sign-in."""
MAX_REMEMBERED: Final = 8
"""Accounts one browser remembers (the oldest is dropped)."""
DEVICE_ID_LENGTH: Final = 22
"""``secrets.token_urlsafe(16)``."""
TAG_LENGTH: Final = 16
"""96 bits of HMAC, base64url without padding."""
_ID_RE: Final = re.compile(rf"[A-Za-z0-9_-]{{{DEVICE_ID_LENGTH}}}")
_TAG_RE: Final = re.compile(rf"[A-Za-z0-9_-]{{{TAG_LENGTH}}}")
_MAX_COOKIE_LENGTH: Final = DEVICE_ID_LENGTH + MAX_REMEMBERED * (TAG_LENGTH + 1)


class Account(Protocol):
    """The parts of :class:`automation_server.db.repo.UserRecord` a tag binds."""

    @property
    def id(self) -> int: ...
    @property
    def username(self) -> str: ...
    @property
    def password_changed_at(self) -> datetime | None: ...


@dataclass(frozen=True, slots=True)
class DeviceCookie:
    """A well-formed ``as_device`` value (its tags are checked by :meth:`RememberedDevices.device_for`)."""

    device_id: str
    tags: tuple[str, ...] = ()


class RememberedDevices:
    """Issue and check remembered-device cookies (see the module docstring). Stateless."""

    def __init__(self, key: bytes) -> None:
        if len(key) < 16:
            raise ValueError("the remembered-device key must be at least 16 bytes")
        self._key = key

    @staticmethod
    def parse(raw: str | None) -> DeviceCookie | None:
        """The cookie's device id and tags, or None when absent or malformed."""
        if not raw or len(raw) > _MAX_COOKIE_LENGTH:
            return None
        device_id, *tags = raw.split(".")
        if not _ID_RE.fullmatch(device_id) or not all(_TAG_RE.fullmatch(tag) for tag in tags):
            return None
        return DeviceCookie(device_id, tuple(tags))

    def device_for(self, cookie: DeviceCookie | None, user: Account) -> str | None:
        """The device id when ``cookie`` remembers ``user`` (a valid tag for this account), else None."""
        if cookie is None:
            return None
        expected = self._tag(cookie.device_id, user)
        found = False
        for tag in cookie.tags:  # compare every tag: the time taken says nothing about which matched
            found |= hmac.compare_digest(tag, expected)
        return cookie.device_id if found else None

    def remember(self, cookie: DeviceCookie | None, user: Account) -> str:
        """The new cookie value after ``user`` signed in from this browser (a fresh device id when the
        browser had none): this account's tag first, then the other still-valid-looking tags."""
        device_id = cookie.device_id if cookie is not None else secrets.token_urlsafe(16)
        tag = self._tag(device_id, user)
        others = [t for t in (cookie.tags if cookie is not None else ()) if t != tag]
        return ".".join((device_id, tag, *others[: MAX_REMEMBERED - 1]))

    def _tag(self, device_id: str, user: Account) -> str:
        changed = user.password_changed_at.isoformat() if user.password_changed_at is not None else ""
        message = "\x1f".join(("v1", device_id, str(user.id), user.username, changed)).encode("utf-8")
        digest = hmac.new(self._key, message, hashlib.sha256).digest()[:12]
        return base64.urlsafe_b64encode(digest).decode("ascii")


def device_cookie_name(*, https: bool) -> str:
    """``as_device`` on plain HTTP, ``__Host-as_device`` over HTTPS."""
    return cookie_name(DEVICE_COOKIE, https=https)


def set_device_cookie(response: Response, value: str, *, https: bool) -> None:
    """Set (or re-issue, sliding the 400-day lifetime) the ``as_device`` cookie."""
    response.set_cookie(
        device_cookie_name(https=https),
        value,
        max_age=DEVICE_COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="strict",
        secure=https,
    )
