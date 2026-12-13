"""Live PIN elevations for Admin → Security: list them and end one (architecture §9.5).

Built on ``ElevationStore.snapshot()`` and ``ElevationStore.end_hash()``, which work under the store's
own lock; nothing here touches the store's internals.

Entries are keyed by ``sha256(elev_id)``. The page never shows that hash: rows carry an opaque
:func:`handle` (a digest of it), and :func:`end` resolves the handle back to the hash so the caller can
push ``elevation {active: false}`` to the sockets that carried it (``Hub.publish_elevation_end``).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from automation_server.auth.elevation import Elevation, ElevationStore

__all__ = ["ElevationView", "end", "handle", "snapshot"]


def handle(elev_hash: str) -> str:
    """The opaque id a page uses for one elevation (20 hex characters)."""
    return hashlib.sha256(f"elevation:{elev_hash}".encode()).hexdigest()[:20]


@dataclass(frozen=True, slots=True)
class ElevationView:
    handle: str
    panel_id: int
    holder: str
    age_s: float
    """Seconds since the PIN was accepted."""
    idle_s: float
    """Seconds since the last advanced command or activity."""
    ends_in_s: float
    """Seconds until the idle or the absolute timeout ends it, whichever comes first."""
    elev_hash: str = field(repr=False)


def snapshot(store: ElevationStore) -> list[ElevationView]:
    """Every unexpired elevation, newest first."""
    now = store.clock.monotonic()
    views = []
    for key, entry in store.snapshot():
        ends_in = min(store.idle_s - (now - entry.last), store.absolute_s - (now - entry.iat))
        if ends_in <= 0:
            continue  # expired; the 1 s sweeper removes it and notifies its sockets
        views.append(
            ElevationView(
                handle=handle(key),
                panel_id=entry.panel_id,
                holder=entry.holder,
                age_s=max(0.0, now - entry.iat),
                idle_s=max(0.0, now - entry.last),
                ends_in_s=ends_in,
                elev_hash=key,
            )
        )
    views.sort(key=lambda v: v.age_s)
    return views


def end(store: ElevationStore, elevation_handle: str) -> tuple[str, Elevation] | None:
    """End the elevation with this handle; returns ``(elev_hash, entry)`` or None when it is gone."""
    for key, _entry in store.snapshot():
        if handle(key) == elevation_handle:
            entry = store.end_hash(key)
            return (key, entry) if entry is not None else None
    return None
