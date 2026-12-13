"""``DeviceManager``: build, start, stop and restart one driver per enabled device (architecture §5.2).

Runs on the event loop; only ``ControlService`` calls it (never a request handler directly), so the
service can re-send watch sets and recompute availability after every change.

- :meth:`apply` makes the running drivers match a device list: drivers of removed, disabled or changed
  devices are stopped; new and changed ones are built (:meth:`build`) and — once :meth:`start_all` has
  run — started. Before ``start_all`` (startup) it only builds. Problems (unknown driver, bad config,
  missing secret, a failed start) become per-device errors (Health ERROR) in the returned mapping, never
  exceptions; an enabled device that has no driver because of such an error is retried on every
  ``apply`` (a reload after the secret was provisioned, or after a busy port was freed, recovers it).
- :meth:`apply`, :meth:`restart`, :meth:`start_all` and :meth:`stop_all` are serialized by one lock, so
  two overlapping configuration changes can never leave a running driver the manager does not know.
- :meth:`build` validates ``config`` with the driver's ``config_model``, resolves the ``secret``
  reference through the :class:`SecretStore` and instantiates the driver with a
  :class:`~automation_server.drivers.base.DriverContext`. Driver ``__init__`` must not touch the event
  loop (``core.validate`` and ``automation-server check`` build drivers without one); the shared
  :func:`build_driver` does the work for both.
- :meth:`start_all` starts every built driver with the sink (non-blocking: drivers connect on their own).
- **Fan-in.** Every driver reports to its own sink closure, which drops the event unless that driver
  instance is still the device's current driver (and the event names that device), then forwards it to
  the service's sink and, for a :class:`HealthEvent`, notifies every other driver's
  ``sibling_health_changed`` (``health_from``). A stopped, replaced or failed instance therefore can never
  feed state. A driver is removed from the manager *before* it is stopped, so whatever it emits while
  stopping is dropped too. Siblings are also told when a device's health changes because the manager
  stopped, disabled or failed to build it.
- :meth:`restart` is the low-level stop/rebuild/start used by ``ControlService.restart_device`` (the
  admin "Apply" button); do not call it from request handlers.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Final

from pydantic import ValidationError

from automation_server.auth.secrets import InvalidSecretRef, SecretNotFound, SecretStore
from automation_server.clock import Clock, SystemClock
from automation_server.core.model import Device
from automation_server.drivers.base import (
    Capability,
    DeviceHealth,
    DiscoveredPoint,
    Driver,
    DriverConfigError,
    DriverContext,
    DriverEvent,
    Health,
    HealthEvent,
    NotSupported,
    Sink,
)
from automation_server.drivers.registry import DriverRegistry, UnknownDriver

__all__ = [
    "BadDriverConfig",
    "DeviceManager",
    "MissingSecret",
    "UnknownDriverKind",
    "build_driver",
    "config_errors",
]

log = logging.getLogger(__name__)

MAX_SIBLING_DEPTH: Final = 8
"""Bound on nested ``sibling_health_changed`` → health event → sibling chains (a ``health_from`` cycle)."""


class UnknownDriverKind(DriverConfigError):
    """No driver is registered for the device's ``driver`` kind (or it failed to import)."""


class BadDriverConfig(DriverConfigError):
    """The device's ``config`` does not validate against the driver's ``config_model``."""


class MissingSecret(DriverConfigError):
    """The device's ``secret`` reference does not resolve."""


def config_errors(exc: ValidationError) -> str:
    """A short, value-free summary of a ``config_model`` validation error."""
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(p) for p in err["loc"]) or "config"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def build_driver(
    registry: DriverRegistry,
    device: Device,
    *,
    secrets: SecretStore | None,
    clock: Clock | None = None,
    health_of: Callable[[str], DeviceHealth | None] | None = None,
    resolve_secret: bool = True,
) -> Driver:
    """Instantiate the driver for ``device`` without touching the event loop.

    Raises :class:`UnknownDriverKind`, :class:`BadDriverConfig` or :class:`MissingSecret` (all
    :class:`DriverConfigError`). With ``resolve_secret=False`` the secret is not read and the driver is
    built with ``secret=None`` (validation only needs ``capabilities`` and ``check_address``).
    """
    try:
        cls = registry.get(device.driver)
    except UnknownDriver as exc:
        raise UnknownDriverKind(str(exc)) from None
    try:
        config = cls.config_model.model_validate(device.config)
    except ValidationError as exc:
        raise BadDriverConfig(f"invalid {device.driver} config: {config_errors(exc)}") from None
    secret: str | None = None
    if resolve_secret and device.secret is not None:
        if secrets is None:
            raise MissingSecret(f"secret {device.secret!r} cannot be resolved here")
        try:
            secret = secrets.resolve(device.secret)
        except (InvalidSecretRef, SecretNotFound) as exc:
            raise MissingSecret(str(exc)) from None
    context = DriverContext(clock=clock or SystemClock(), secret=secret)
    if health_of is not None:
        context = dataclasses.replace(context, health_of=health_of)
    factory: Callable[..., Driver] = cls
    try:
        return factory(device.id, config, context)
    except DriverConfigError:
        raise
    except Exception as exc:  # a driver refusing its (validated) config
        raise BadDriverConfig(f"{device.driver} rejected its config: {exc}") from exc


def _runtime_key(device: Device) -> tuple[object, ...]:
    """What requires a driver rebuild when it changes (name and group are display-only)."""
    return device.driver, device.enabled, device.config, device.secret


class DeviceManager:
    def __init__(self, registry: DriverRegistry, secrets: SecretStore, clock: Clock) -> None:
        self.registry = registry
        self.secrets = secrets
        self.clock = clock
        self._devices: dict[str, Device] = {}
        self._drivers: dict[str, Driver] = {}
        self._errors: dict[str, str] = {}
        self._sink: Sink | None = None
        self._started = False
        self._depth = 0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ configuration
    async def apply(self, devices: Sequence[Device]) -> dict[str, str]:
        """Make the drivers match ``devices`` (see module docstring); returns errors by device id."""
        async with self._lock:
            wanted = {d.id: d for d in devices}
            changed: set[str] = set()
            for device_id, old in list(self._devices.items()):
                new = wanted.get(device_id)
                if new is None or _runtime_key(new) != _runtime_key(old):
                    await self._drop(device_id)
                    changed.add(device_id)
            self._devices = wanted
            for device in devices:
                if not device.enabled or device.id in self._drivers:
                    continue  # devices in error have no driver: they are rebuilt (retried) here
                await self._build_and_start(device)
                changed.add(device.id)
            self._notify_siblings(changed)
            return dict(self._errors)

    def build(self, device: Device) -> Driver:
        """Validate config, resolve the secret and instantiate the driver (raises DriverConfigError).
        Sync and loop-free, so ``core.validate`` can use it offline."""
        return build_driver(
            self.registry, device, secrets=self.secrets, clock=self.clock, health_of=self._sibling_health
        )

    async def start_all(self, *, sink: Sink) -> None:
        """Start every built driver. Returns at once; drivers connect and reconnect by themselves."""
        async with self._lock:
            self._sink = sink
            self._started = True
            for device_id, driver in list(self._drivers.items()):
                await self._start(device_id, driver)

    async def stop_all(self) -> None:
        async with self._lock:
            self._started = False
            for device_id, driver in list(self._drivers.items()):
                await self._stop(device_id, driver)
            self._sink = None

    async def restart(self, device: Device) -> None:
        """Stop the old driver (if any), rebuild from ``device`` and start it. Low level: use
        ``ControlService.restart_device`` so watches and availability are redone."""
        async with self._lock:
            await self._drop(device.id)
            self._devices[device.id] = device
            if device.enabled:
                await self._build_and_start(device)
            self._notify_siblings({device.id})

    # ------------------------------------------------------------------ queries
    def get(self, device_id: str) -> Driver | None:
        return self._drivers.get(device_id)

    def drivers(self) -> Mapping[str, Driver]:
        return dict(self._drivers)

    def errors(self) -> dict[str, str]:
        """Device id → configuration error (unknown driver, bad config, missing secret)."""
        return dict(self._errors)

    def health(self, device_id: str) -> DeviceHealth:
        device = self._devices.get(device_id)
        if device is not None and not device.enabled:
            return DeviceHealth(Health.DISABLED)
        if device_id in self._errors:
            return DeviceHealth(Health.ERROR, self._errors[device_id])
        driver = self._drivers.get(device_id)
        return driver.health() if driver is not None else DeviceHealth(Health.UNKNOWN)

    def health_all(self) -> dict[str, DeviceHealth]:
        return {device_id: self.health(device_id) for device_id in self._devices}

    async def discover(self, device_id: str) -> list[DiscoveredPoint]:
        """Admin helper: the driver's discoverable points (NotSupported when it cannot discover).
        Raises ``KeyError`` when the device has no running driver (unknown, disabled or misconfigured)."""
        driver = self._drivers.get(device_id)
        if driver is None:
            raise KeyError(device_id)
        if Capability.DISCOVER not in driver.capabilities:
            raise NotSupported(f"{driver.kind}: discover")
        return await driver.discover()

    # ------------------------------------------------------------------ internals
    async def _build_and_start(self, device: Device) -> None:
        self._errors.pop(device.id, None)
        try:
            driver = self.build(device)
        except DriverConfigError as exc:
            log.error("device %s: %s", device.id, exc)
            self._errors[device.id] = str(exc)
            return
        self._drivers[device.id] = driver
        if self._started:
            await self._start(device.id, driver)

    async def _start(self, device_id: str, driver: Driver) -> None:
        try:
            await driver.start(self._sink_for(device_id, driver))
        except Exception as exc:
            log.exception("device %s: start failed", device_id)
            if self._drivers.get(device_id) is driver:
                del self._drivers[device_id]
            self._errors[device_id] = f"start failed: {exc}"
            await self._stop(device_id, driver)  # it may have spawned tasks before raising

    @staticmethod
    async def _stop(device_id: str, driver: Driver) -> None:
        try:
            await driver.stop()
        except Exception:
            log.exception("stopping %s failed", device_id)

    async def _drop(self, device_id: str) -> None:
        """Forget the device's driver first (its events are dropped from now on), then stop it."""
        driver = self._drivers.pop(device_id, None)
        self._errors.pop(device_id, None)
        if driver is not None:
            await self._stop(device_id, driver)

    def _sink_for(self, device_id: str, driver: Driver) -> Sink:
        """The sink one driver instance reports to: ignores it once it is no longer the device's driver."""

        def sink(event: DriverEvent) -> None:
            if self._drivers.get(device_id) is not driver:
                return  # stopped, replaced or failed instance
            if event.device_id != device_id:
                log.warning("device %s: dropped an event for %r", device_id, event.device_id)
                return
            self._fan_in(event)

        return sink

    def _sibling_health(self, device_id: str) -> DeviceHealth | None:
        """``DriverContext.health_of``: a sibling's current health (None for an unknown device)."""
        return self.health(device_id) if device_id in self._devices else None

    def _fan_in(self, event: DriverEvent) -> None:
        """Forward a current driver's event to the service, then tell siblings about health changes."""
        sink = self._sink
        if sink is not None:
            try:
                sink(event)
            except Exception:
                log.exception("the event sink raised for %s", event.device_id)
        if isinstance(event, HealthEvent):
            self._tell_siblings(event.device_id, event.health)

    def _notify_siblings(self, device_ids: set[str]) -> None:
        for device_id in device_ids:
            self._tell_siblings(device_id, self.health(device_id))

    def _tell_siblings(self, device_id: str, health: DeviceHealth) -> None:
        if self._depth >= MAX_SIBLING_DEPTH:
            log.warning("health_from chain too deep at %s; not propagating further", device_id)
            return
        self._depth += 1
        try:
            for other_id, driver in list(self._drivers.items()):
                if other_id == device_id:
                    continue
                try:
                    driver.sibling_health_changed(device_id, health)
                except Exception:
                    log.exception("device %s: sibling_health_changed raised", other_id)
        finally:
            self._depth -= 1
