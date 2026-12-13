"""Authentication and authorization: users, sessions, CSRF, throttles, PIN elevation, panel pairing.

Cookie names are brand-neutral (``as_`` prefix). With ``server.https = true`` the credential cookies
take the ``__Host-`` prefix, which requires ``Secure``, ``Path=/`` and no ``Domain``; so does the
remembered-device cookie (``auth.devices``), which is not a credential but is HttpOnly all the same.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "DEVICE_COOKIE",
    "ELEVATION_COOKIE",
    "PANEL_COOKIE",
    "SESSION_COOKIE",
    "THEME_APP_COOKIE",
    "cookie_name",
]

SESSION_COOKIE: Final = "as_session"
PANEL_COOKIE: Final = "as_panel"
ELEVATION_COOKIE: Final = "as_elev"
DEVICE_COOKIE: Final = "as_device"
"""Not a credential: picks a remembered device's sign-in throttle key (``auth.devices``)."""
THEME_APP_COOKIE: Final = "as_theme_app"
"""Not a credential: read by client JS, never prefixed."""


def cookie_name(base: str, *, https: bool) -> str:
    """``base`` on plain HTTP, ``__Host-<base>`` when served over HTTPS."""
    return f"__Host-{base}" if https else base
