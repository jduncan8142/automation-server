"""One way to write the same thing on every page (Wave 4 F60): times, durations, browsers, people and
devices. Pages import these instead of keeping their own copies, so "Chromium on Linux", "5 min ago" or
"2 min 30 s" read the same on the dashboard, Security, Panels, Devices and System.

- :func:`ago` / :func:`ago_seconds` — relative time: ``just now``, ``5 min ago``, ``3 h ago``,
  ``2 d ago`` (``precise`` adds ``12 s ago`` under a minute, for event logs); a date after 30 days.
- :func:`span_text` / :func:`ahead` — a span in its largest unit (``5 min``, ``in 4 min``).
- :func:`duration_text` — a duration with two units at most (``admin-system.js`` ``formatDuration``
  mirrors it); :func:`uptime_text` is the same words for "up …".
- :func:`user_agent_label` — ``Chromium on Linux``, ``Safari on iOS``, ``Script or tool``,
  ``Unknown device``.
- :func:`initials` — ``Ada Lovelace`` → ``AL``, ``mary-jane`` → ``MJ``.
- :func:`device_address` / :func:`device_icon` — where a device lives and its icon, from the driver's
  ``describe_endpoint`` / ``icon`` (``drivers.base.Driver``) with config-key fallbacks for drivers that
  do not say.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from automation_server.core.model import Device

__all__ = [
    "ago",
    "ago_seconds",
    "ahead",
    "device_address",
    "device_icon",
    "duration_text",
    "initials",
    "span_text",
    "uptime_text",
    "user_agent_label",
]


# --------------------------------------------------------------------------- time
def ago_seconds(seconds: float, *, precise: bool = False) -> str:
    """``just now``, ``5 min ago``, ``3 h ago``, ``2 d ago``. ``precise``: ``12 s ago`` under a minute
    (``just now`` under 5 s), for logs of things seconds apart."""
    total = max(0, int(seconds)) if math.isfinite(seconds) else 0
    if precise and total < 60:
        return "just now" if total < 5 else f"{total} s ago"
    if total < 60:
        return "just now"
    if total < 3600:
        return f"{total // 60} min ago"
    if total < 86400:
        return f"{total // 3600} h ago"
    return f"{total // 86400} d ago"


def ago(then: datetime | None, now: datetime) -> str:
    """:func:`ago_seconds` between two datetimes; ``never`` for None; the local date after 30 days."""
    if then is None:
        return "never"
    delta = (now - then).total_seconds()
    if delta >= 30 * 86400:
        return then.astimezone().strftime("%Y-%m-%d")
    return ago_seconds(delta)


def span_text(seconds: float) -> str:
    """A compact span with its largest unit only: ``45 s``, ``5 min``, ``3 h``, ``2 d``."""
    total = max(0, int(seconds)) if math.isfinite(seconds) else 0
    if total < 60:
        return f"{total} s"
    if total < 3600:
        return f"{total // 60} min"
    if total < 86400:
        return f"{total // 3600} h"
    return f"{total // 86400} d"


def ahead(then: datetime, now: datetime) -> str:
    """``in 4 min`` (``now`` when it has passed)."""
    delta = (then - now).total_seconds()
    return "now" if delta < 1 else f"in {span_text(delta)}"


def duration_text(seconds: float) -> str:
    """A duration with two units at most: ``45 s``, ``2 min``, ``2 min 30 s``, ``1 h 30 min``, ``3 d 4 h``
    (``admin-system.js`` ``formatDuration`` mirrors it); "" when negative or not a number."""
    if not math.isfinite(seconds) or seconds < 0:
        return ""
    total = round(seconds)
    if total < 60:
        return f"{total} s"
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{minutes} min {secs} s" if secs else f"{minutes} min"


def uptime_text(seconds: float) -> str:
    """How long the server has been up, in :func:`duration_text`'s words."""
    return duration_text(max(0.0, seconds)) or "0 s"


# --------------------------------------------------------------------------- browsers and people
_BROWSERS: Final = (
    ("Edg/", "Edge"),
    ("OPR/", "Opera"),
    ("Firefox/", "Firefox"),
    ("Chromium/", "Chromium"),
    ("Chrome/", "Chrome"),
)
_SYSTEMS: Final = (
    ("CrOS", "ChromeOS"),
    ("Android", "Android"),
    ("iPad", "iPadOS"),
    ("iPhone", "iOS"),
    ("Windows", "Windows"),
    ("Mac OS X", "macOS"),
    ("Macintosh", "macOS"),
    ("Linux", "Linux"),
)


def user_agent_label(user_agent: str | None) -> str:
    """``Chromium on Linux`` from a User-Agent header; ``Script or tool`` for one that names no browser
    or system (curl, a monitor); ``Unknown device`` when there is none."""
    ua = user_agent or ""
    browser = next((name for token, name in _BROWSERS if token in ua), None)
    if browser is None and "Safari/" in ua:
        browser = "Safari"
    system = next((name for token, name in _SYSTEMS if token in ua), None)
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or ("Script or tool" if ua else "Unknown device")


def initials(name: str) -> str:
    """``Ada Lovelace`` → ``AL``; ``grace.h`` → ``GH``; ``mary-jane`` → ``MJ``."""
    parts = [p for p in name.replace(".", " ").replace("_", " ").replace("-", " ").split() if p]
    return ("".join(p[0] for p in parts[:2]) or name[:1] or "?").upper()


# --------------------------------------------------------------------------- devices
def device_address(device: Device, driver: Any = None) -> str:
    """Where a device lives (``192.0.2.10:10023``, ``ws://…/qlcplusWS``, ``in-process``): the running
    driver's ``describe_endpoint()`` when it has one, else the ``url`` / ``host``:``port`` config keys."""
    described = getattr(driver, "describe_endpoint", None)
    if callable(described):
        text = described()
        if isinstance(text, str) and text:
            return text
    config = device.config
    if device.driver == "sim":
        latency = config.get("latency_ms")
        return f"in-process · {latency} ms latency" if isinstance(latency, int) and latency else "in-process"
    url = config.get("url")
    if isinstance(url, str) and url:
        return url
    host = config.get("host")
    port = config.get("port")
    if isinstance(host, str) and host:
        return f"{host}:{port}" if isinstance(port, int) else host
    return ""


_DRIVER_ICONS: Final = {
    "x32.osc": "sliders-vertical",
    "qlcplus.ws": "lightbulb",
    "qlcplus.osc": "lightbulb",
    "shelly.rpc": "power",
}


def device_icon(device: Device, driver: Any = None) -> str:
    """The icon for a device: the driver class's ``icon`` when it declares one, else a guess from the
    driver kind, then from the group and name."""
    declared = getattr(driver, "icon", None)
    if isinstance(declared, str) and declared:
        return declared
    if device.driver in _DRIVER_ICONS:
        return _DRIVER_ICONS[device.driver]
    words = f"{device.group or ''} {device.name} {device.driver}".lower()
    if any(w in words for w in ("light", "dmx", "qlc")):
        return "lightbulb"
    if any(w in words for w in ("sound", "audio", "x32", "mixer", "speaker")):
        return "sliders-vertical"
    if any(w in words for w in ("video", "projector", "display")):
        return "projector"
    return "server"
