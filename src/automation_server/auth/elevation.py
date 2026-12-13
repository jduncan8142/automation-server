"""PIN elevation bound to one panel **and one browser** (architecture §9.5).

A correct PIN creates a random ``elev_id`` sent as cookie ``as_elev`` (HttpOnly, SameSite=Strict,
``Path=/``, session cookie; ``__Host-`` + Secure with HTTPS — :func:`set_elevation_cookie`). The store
keeps ``sha256(elev_id) → Elevation(panel_id, holder, iat, last)`` in memory. A request or socket command
is elevated only when the entry exists, is unexpired (2 min idle, 15 min absolute — settings
``elevation.idle_s`` / ``elevation.absolute_s``), names this panel, **and** its holder matches the
request's current credential (panel token id, or client IP in ``allowlist``/``open`` mode). So a second
browser on the same slug — another kiosk on the wall, or a phone on the Wi-Fi in ``open`` mode — is
never elevated by somebody else's PIN.

Every advanced command and every ``activity`` message touches the entry (``check(..., touch=True)``).
Expired entries stay in the store until :meth:`ElevationStore.sweep` removes them, so the 1 s sweeper
can push ``{"type": "elevation", "active": false}`` to the sockets that carried each one; ``end`` /
``end_panel`` / ``end_holder`` return the hashes they removed so the caller can push the same.
A server restart drops all elevations (acceptable).

**Thread-safe.** ``start``/``check``/``end`` are called from sync PIN and page handlers (threadpool)
while WebSocket commands and the sweeper run on the loop: the dict is guarded by ``self._lock`` (a
``threading.Lock``). Timeouts are live: ``configure`` is called when the settings change
(``Services.auth.apply_settings``).
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import threading
from dataclasses import dataclass
from typing import Final, Protocol

from starlette.responses import Response

from automation_server.auth import ELEVATION_COOKIE, cookie_name
from automation_server.clock import Clock

__all__ = [
    "Elevation",
    "ElevationListener",
    "ElevationStore",
    "clear_elevation_cookie",
    "elevation_cookie_name",
    "elevation_sweeper",
    "hash_elev_id",
    "set_elevation_cookie",
]

log = logging.getLogger(__name__)

MAX_ELEV_ID_LENGTH: Final = 128


def hash_elev_id(elev_id: str) -> str:
    return hashlib.sha256(elev_id.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class Elevation:
    panel_id: int
    holder: str
    """``token:<panel_token_id>`` or ``ip:<addr>``."""
    iat: float
    """Monotonic time the PIN was accepted."""
    last: float
    """Monotonic time of the last advanced command / activity."""


class ElevationListener(Protocol):
    """Receives expired elevations (implemented by ``live.hub.Hub``)."""

    def publish_elevation_end(self, elev_hash: str) -> None: ...


class ElevationStore:
    """In-memory elevations keyed by ``sha256(elev_id)``."""

    def __init__(self, clock: Clock, *, idle_s: float = 120.0, absolute_s: float = 900.0) -> None:
        self.clock = clock
        self.idle_s = idle_s
        self.absolute_s = absolute_s
        self._lock = threading.Lock()
        self._entries: dict[str, Elevation] = {}

    def configure(self, *, idle_s: float, absolute_s: float) -> None:
        """Apply changed timeouts (Admin → Security); live elevations use them from now on."""
        with self._lock:
            self.idle_s = idle_s
            self.absolute_s = absolute_s

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    # ------------------------------------------------------------------ lifecycle
    def start(self, panel_id: int, holder: str) -> str:
        """Create an elevation; returns the raw ``elev_id`` for the cookie."""
        if not holder:
            raise ValueError("an elevation needs a holder")
        elev_id = secrets.token_urlsafe(32)
        now = self.clock.monotonic()
        with self._lock:
            self._entries[hash_elev_id(elev_id)] = Elevation(panel_id, holder, iat=now, last=now)
        return elev_id

    def check(
        self, elev_id: str | None, *, panel_id: int, holder: str, touch: bool = True
    ) -> Elevation | None:
        """The live elevation for this cookie, panel and holder, or None.

        ``touch`` (default) records activity, restarting the idle timer. A mismatch (other panel, other
        holder) never touches or removes the entry."""
        key = self._key(elev_id)
        if key is None:
            return None
        with self._lock:
            entry = self._entries.get(key)
            now = self.clock.monotonic()
            if entry is None or self._expired(entry, now):
                return None
            if entry.panel_id != panel_id or entry.holder != holder:
                return None
            if touch:
                entry.last = now
            return Elevation(entry.panel_id, entry.holder, entry.iat, entry.last)

    def touch(self, elev_id: str | None, *, panel_id: int, holder: str) -> bool:
        """Record activity (an advanced command or an ``activity`` message); False when not elevated."""
        return self.check(elev_id, panel_id=panel_id, holder=holder, touch=True) is not None

    def expires_in(self, elev_id: str | None) -> float | None:
        """Seconds until the elevation ends (idle or absolute), or None when not elevated."""
        key = self._key(elev_id)
        if key is None:
            return None
        with self._lock:
            entry = self._entries.get(key)
            now = self.clock.monotonic()
            if entry is None or self._expired(entry, now):
                return None
            return min(self.idle_s - (now - entry.last), self.absolute_s - (now - entry.iat))

    def end(self, elev_id: str | None) -> bool:
        """Exit / lock: delete the elevation."""
        key = self._key(elev_id)
        if key is None:
            return False
        with self._lock:
            return self._entries.pop(key, None) is not None

    def end_panel(self, panel_id: int) -> list[str]:
        """End every elevation of a panel (e.g. PIN rotated); returns the ended hashes."""
        with self._lock:
            ended = [k for k, e in self._entries.items() if e.panel_id == panel_id]
            for k in ended:
                del self._entries[k]
            return ended

    def end_holder(self, holder: str) -> list[str]:
        """End every elevation of one holder (e.g. its panel token was revoked)."""
        with self._lock:
            ended = [k for k, e in self._entries.items() if e.holder == holder]
            for k in ended:
                del self._entries[k]
            return ended

    def snapshot(self) -> list[tuple[str, Elevation]]:
        """``(elev_hash, entry)`` for every stored elevation (copies; expired ones until the sweeper
        removes them). For listings such as Admin → Security."""
        with self._lock:
            return [(k, Elevation(e.panel_id, e.holder, e.iat, e.last)) for k, e in self._entries.items()]

    def end_hash(self, elev_hash: str) -> Elevation | None:
        """End the elevation stored under ``elev_hash`` (an admin's "Lock now"); returns it, or None
        when it is already gone."""
        with self._lock:
            return self._entries.pop(elev_hash, None)

    def is_active_hash(self, elev_hash: str) -> bool:
        """True while the elevation stored under ``elev_hash`` exists and has not expired."""
        with self._lock:
            entry = self._entries.get(elev_hash)
            return entry is not None and not self._expired(entry, self.clock.monotonic())

    def sweep(self) -> list[str]:
        """Remove expired entries; returns their hashes so the hub can notify sockets."""
        with self._lock:
            now = self.clock.monotonic()
            expired = [k for k, e in self._entries.items() if self._expired(e, now)]
            for k in expired:
                del self._entries[k]
            return expired

    # ------------------------------------------------------------------ internals
    def _expired(self, entry: Elevation, now: float) -> bool:
        return now - entry.last >= self.idle_s or now - entry.iat >= self.absolute_s

    @staticmethod
    def _key(elev_id: str | None) -> str | None:
        if not elev_id or len(elev_id) > MAX_ELEV_ID_LENGTH:
            return None
        return hash_elev_id(elev_id)


async def elevation_sweeper(
    store: ElevationStore, listener: ElevationListener, clock: Clock, *, interval_s: float = 1.0
) -> None:
    """Background task: every ``interval_s`` sweep the store and notify the hub of expirations.

    Never stops on an error: a failing listener (or sweep) is logged and the loop carries on, and the
    other expired elevations of the same sweep are still published."""
    while True:
        try:
            expired = store.sweep()
        except Exception:
            log.exception("elevation sweep failed")
            expired = []
        for elev_hash in expired:
            try:
                listener.publish_elevation_end(elev_hash)
            except Exception:
                log.exception("elevation end listener failed")
        await clock.sleep(interval_s)


# --------------------------------------------------------------------------- cookie
def elevation_cookie_name(*, https: bool) -> str:
    """``as_elev`` on plain HTTP, ``__Host-as_elev`` over HTTPS."""
    return cookie_name(ELEVATION_COOKIE, https=https)


def set_elevation_cookie(response: Response, elev_id: str, *, https: bool) -> None:
    """Set ``as_elev``: HttpOnly, SameSite=Strict, ``Path=/``, no Max-Age (browser-session cookie)."""
    response.set_cookie(
        elevation_cookie_name(https=https),
        elev_id,
        path="/",
        httponly=True,
        samesite="strict",
        secure=https,
    )


def clear_elevation_cookie(response: Response, *, https: bool) -> None:
    """Expire ``as_elev`` (the Exit / lock handler)."""
    response.delete_cookie(
        elevation_cookie_name(https=https), path="/", httponly=True, samesite="strict", secure=https
    )
