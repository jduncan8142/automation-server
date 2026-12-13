"""The admin *Simulate* actions on ``sim`` devices (architecture §5.5, §11), behind ``ControlService``.

One implementation for every surface (the dashboard's device cards and Admin → Devices): the web layer
calls :meth:`ControlService.simulate <automation_server.core.controls.ControlService.simulate>` and
never a driver (architecture §3: "web layers call core.ControlService and Repo, never a driver").

Actions:

- ``online`` / ``offline``: the device answers (or stops answering) like a real one would.
- ``tune``: ``latency_ms`` (0-10000) and ``drop_rate`` (0-1) of the simulated link.
- ``inject``: a change made *at the device*, as if someone used the desk. With ``point`` and ``value``
  that watched point is set; without them a random control bound to the device is changed (a scene
  group switches to another option that reads back, a mute flips, a level moves).

Every successful action returns an audit ``detail`` with ``action`` (the caller records it as
``device_simulated``, target ``device:<id>``).
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

from automation_server.core.model import Control, ControlKind
from automation_server.drivers.base import AddressKind, Simulation, simulation_of

if TYPE_CHECKING:
    from automation_server.core.controls import ControlService

__all__ = ["MAX_SIM_LATENCY_MS", "SIM_ACTIONS", "SimulateResult", "simulate"]

SIM_ACTIONS: Final = ("online", "offline", "tune", "inject")
MAX_SIM_LATENCY_MS: Final = 10_000

Kind = Literal["success", "info", "warning", "error"]


@dataclass(frozen=True, slots=True)
class SimulateResult:
    """What a simulate action did: ``ok`` means it changed something (audit ``detail``)."""

    ok: bool
    message: str
    kind: Kind = "success"
    detail: Mapping[str, Any] = field(default_factory=dict)


def _fail(message: str, kind: Kind = "error") -> SimulateResult:
    return SimulateResult(False, message, kind)


def simulate(
    service: ControlService,
    device_id: str,
    action: str,
    *,
    latency_ms: int | None = None,
    drop_rate: float | None = None,
    point: str | None = None,
    value: Any = None,
) -> SimulateResult | None:
    """Run one simulate action; None when ``device_id`` is not a running simulated device (its driver
    offers no ``drivers.base.Simulation``)."""
    driver = simulation_of(service.devices.get(device_id))
    device = service.site.device(device_id)
    if driver is None or device is None:
        return None
    if action in ("online", "offline"):
        driver.set_online(action == "online")
        return SimulateResult(True, f"{device.name} is now simulated {action}.", "info", {"action": action})
    if action == "tune":
        if (
            latency_ms is None
            or drop_rate is None
            or not 0 <= latency_ms <= MAX_SIM_LATENCY_MS
            or not 0.0 <= drop_rate <= 1.0
        ):
            return _fail(f"Latency 0–{MAX_SIM_LATENCY_MS} ms, drop rate 0–100 %")
        driver.set_latency(latency_ms)
        driver.set_drop_rate(drop_rate)
        detail = {"action": "tune", "latency_ms": latency_ms, "drop_rate": drop_rate}
        return SimulateResult(
            True, f"Latency {latency_ms} ms · drop rate {drop_rate * 100:g} %", detail=detail
        )
    if action == "inject":
        if not driver.online:
            return _fail("The device is simulated offline: switch it online first.", "warning")
        if point is None:
            return _inject_random(service, device_id, driver)
        kind = driver.watched.get(point)
        if kind is None or value is None:
            return _fail("Pick a point and a value (0–100, or on/off)")
        if kind is AddressKind.LEVEL:
            if isinstance(value, bool) or not isinstance(value, int | float):
                return _fail("Pick a point and a value (0–100, or on/off)")
            value = max(0.0, min(1.0, float(value)))
        elif not isinstance(value, bool):
            return _fail("Pick a point and a value (0–100, or on/off)")
        driver.inject_external(point, value)
        return SimulateResult(
            True, f"Injected {point}", detail={"action": "inject", "point": point, "value": value}
        )
    return _fail("Unknown simulate action")


def _inject_random(service: ControlService, device_id: str, driver: Simulation) -> SimulateResult:
    picked = _pick_injection(service, device_id, driver)
    if picked is None:
        return _fail("No control reads its state from this device.", "warning")
    control, changes = picked
    for address, value in changes:
        driver.inject_external(address, value)
    detail = {"action": "inject", "control": control.id, "point": changes[0][0]}
    return SimulateResult(True, f"Simulated a change at the device: {control.label}.", "info", detail)


def _pick_injection(
    service: ControlService, device_id: str, driver: Simulation
) -> tuple[Control, list[tuple[str, Any]]] | None:
    """A random control bound to the device and the device-side values a desk change would report."""
    candidates: list[tuple[Control, list[tuple[str, Any]]]] = []
    for control in service.site.controls:
        if control.kind is ControlKind.SCENE_GROUP:
            readable = [
                (option.key, b.address)
                for option in control.options
                for b in option.bindings
                if b.device == device_id and b.reads
            ]
            if len({key for key, _ in readable}) < 2:  # a change needs two options that read back
                continue
            current = service.store.get(control.id)
            choices = [(k, a) for k, a in readable if current is None or current.value != k]
            if not choices:
                continue
            _key, address = secrets.choice(choices)
            changes = [(address, True)] + [
                (a, False) for k, a in readable if a != address and driver.value(a)
            ]
            candidates.append((control, changes))
        else:
            bindings = [b for b in control.bindings if b.device == device_id and b.reads]
            if not bindings:
                continue
            address = bindings[0].address
            if control.kind is ControlKind.MUTE:
                candidates.append((control, [(address, not bool(driver.value(address)))]))
            else:
                level = round(0.25 + secrets.randbelow(56) / 100, 2)
                candidates.append((control, [(address, level)]))
    return secrets.choice(candidates) if candidates else None
