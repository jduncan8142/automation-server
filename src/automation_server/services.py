"""The services container shared by every layer through lifespan state (architecture §4.2 rule 4).

The lifespan yields ``{"services": Services(...)}``; Starlette copies it into every request and
WebSocket scope, so handlers on both sides of the mount read it as ``conn.state.services``. Inside the
FastHTML mount ``req.app`` is the FastHTML app, so **never** share services through ``app.state``:
always use :func:`services`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from starlette.requests import HTTPConnection

if TYPE_CHECKING:
    from automation_server.audit import AuditLog
    from automation_server.auth.elevation import ElevationStore
    from automation_server.auth.panels import PanelAuth
    from automation_server.auth.passwords import Passwords
    from automation_server.auth.pin import PinService
    from automation_server.auth.secrets import SecretStore
    from automation_server.auth.sessions import SessionService
    from automation_server.auth.throttle import Throttle, WindowCounter
    from automation_server.clock import Clock
    from automation_server.core.controls import ControlService
    from automation_server.core.schedules import Scheduler
    from automation_server.core.state import StateStore
    from automation_server.db.engine import Database
    from automation_server.db.repo import Repo
    from automation_server.drivers.manager import DeviceManager
    from automation_server.live.hub import Hub
    from automation_server.settings import Settings

__all__ = ["AuthServices", "Services", "ServicesUnavailable", "services"]


@dataclass(frozen=True, slots=True)
class AuthServices:
    passwords: Passwords
    sessions: SessionService
    login_throttle: Throttle
    """Keys ``u:<username>`` and ``ip:<addr>``."""
    pin_throttle: Throttle
    """Key ``pin:<panel_id>:<holder>``."""
    pair_throttle: Throttle
    """Keys ``ip:<addr>`` and ``global``."""
    pin_failures: WindowCounter
    """Site-wide PIN failures per hour (alert at 10, 30 s floor above 30)."""
    pins: PinService
    elevations: ElevationStore
    panels: PanelAuth

    def apply_settings(self, site_settings: Mapping[str, Any]) -> None:
        """Push DB site settings into the live services (startup, and after every save in Admin →
        Security/Settings: ``svc.auth.apply_settings(repo.get_settings())``). DB settings are live
        (architecture §8.1); only ``config.toml`` needs a restart."""
        self.pin_throttle.configure(free=int(site_settings["pin.free_attempts"]))
        self.elevations.configure(
            idle_s=float(site_settings["elevation.idle_s"]),
            absolute_s=float(site_settings["elevation.absolute_s"]),
        )


@dataclass(slots=True)
class ConsoleState:
    """Process-local, informational state of the admin console (never persisted), one per app instance:
    the dashboard's recent-health bars (``live.admin_ws.HealthHistory``), the last read-only validation
    run and the moment a new configuration was first seen live (``web.pages.admin._validation``), and
    recent device discovery results. It
    lives on :class:`Services` rather than in module globals keyed by service objects."""

    health_history: Any = None
    last_check: Any = None
    site_seen: tuple[Any, float | None] | None = None
    discovery: dict[str, Any] = field(default_factory=dict)
    """Device id → cached discovery result (``web.pages.admin._config.discovery``)."""


@dataclass(frozen=True, slots=True)
class Services:
    settings: Settings
    secrets: SecretStore
    clock: Clock
    db: Database
    repo: Repo
    store: StateStore
    hub: Hub
    devices: DeviceManager
    controls: ControlService
    audit: AuditLog
    auth: AuthServices
    build: str
    """Build id reported by ``/healthz`` and live snapshots; clients reload when it changes."""
    started_at: float
    """Wall-clock start time (epoch seconds)."""
    started_monotonic: float
    console: ConsoleState = field(default_factory=ConsoleState)
    scheduler: Scheduler | None = None
    """Timed looks and on/off actions (``core.schedules``); None only in hand-built test services."""

    def uptime(self) -> float:
        return max(0.0, self.clock.monotonic() - self.started_monotonic)


class ServicesUnavailable(RuntimeError):
    """The app lifespan is not running (e.g. a TestClient used without ``with``)."""


def services(conn: HTTPConnection) -> Services:
    """The :class:`Services` for this request or WebSocket."""
    svc = getattr(conn.state, "services", None)
    if svc is None:
        raise ServicesUnavailable("services are not available: the application lifespan is not running")
    return svc
