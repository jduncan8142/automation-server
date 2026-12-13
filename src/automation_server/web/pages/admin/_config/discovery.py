"""Cached device discovery for the admin address helpers (``DeviceManager.discover``).

Discovery can be slow (the X32 answers ~80 name queries) and the control editor asks for the same
device's points for several binding rows, so results are kept for :data:`MAX_AGE_S` per *driver
instance*: a restarted driver ("Apply", a reload after an edit) is asked again. The cache lives on the
app instance (``svc.console.discovery``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

from automation_server.drivers.base import DeviceUnavailable, DiscoveredPoint, NotSupported

__all__ = ["MAX_AGE_S", "DiscoveryError", "discover_points"]

log = logging.getLogger(__name__)

MAX_AGE_S: Final = 30.0
TIMEOUT_S: Final = 10.0


class DiscoveryError(Exception):
    """Discovery is not possible right now; the message is safe to show."""


async def discover_points(svc: Any, device_id: str, *, fresh: bool = False) -> list[DiscoveredPoint]:
    """The device's discoverable points (cached per driver instance unless ``fresh``)."""
    driver = svc.devices.get(device_id)
    if driver is None:
        raise DiscoveryError("The device is not running (disabled, or its settings have a problem).")
    cache: dict[str, tuple[float, int, list[DiscoveredPoint]]] = svc.console.discovery
    now = svc.clock.monotonic()
    cached = cache.get(device_id)
    if not fresh and cached is not None and cached[1] == id(driver) and cached[0] > now:
        return cached[2]
    try:
        points = await asyncio.wait_for(svc.devices.discover(device_id), timeout=TIMEOUT_S)
    except KeyError:
        raise DiscoveryError(
            "The device is not running (disabled, or its settings have a problem)."
        ) from None
    except NotSupported:
        raise DiscoveryError("This driver cannot list its points; type the address instead.") from None
    except DeviceUnavailable as exc:
        raise DiscoveryError(f"The device is not reachable: {exc}") from None
    except TimeoutError:
        raise DiscoveryError("The device did not answer in time.") from None
    except Exception as exc:  # a driver bug must not break the page
        log.exception("discovery failed for %s", device_id)
        raise DiscoveryError(f"Discovery failed: {exc}") from None
    if len(cache) > 256:
        cache.clear()
    cache[device_id] = (now + MAX_AGE_S, id(driver), list(points))
    return list(points)
