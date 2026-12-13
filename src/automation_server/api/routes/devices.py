"""``/api/v1/devices`` (architecture §4.4, trimmed by implementation-plan Critic R4).

- ``GET /devices`` (``status.view``): every device with its health (status, detail, last seen) and the
  running driver's capabilities.

Device discovery and "Apply" (restart) are admin-page actions (Admin → Devices) that call
``ControlService`` directly; the JSON API does not expose them.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from automation_server.api.deps import ServicesDep, require_permission
from automation_server.api.schemas import DeviceOut
from automation_server.auth.permissions import Permission
from automation_server.core.model import Device
from automation_server.drivers.base import Capability, DeviceHealth
from automation_server.services import Services

__all__ = ["capability_names", "device_out", "router"]

router = APIRouter(tags=["devices"])

_view = require_permission(Permission.STATUS_VIEW)


def capability_names(capabilities: Capability) -> list[str]:
    """``Capability.RECALL | Capability.READ`` → ``["recall", "read"]`` (declaration order)."""
    return [c.name.lower() for c in Capability if c.name and c is not Capability.NONE and c in capabilities]


def device_out(device: Device, health: DeviceHealth, svc: Services) -> DeviceOut:
    driver = svc.devices.get(device.id)
    return DeviceOut(
        id=device.id,
        name=device.name,
        driver=device.driver,
        enabled=device.enabled,
        group=device.group,
        health=health.status,
        detail=health.detail,
        last_seen=health.last_seen,
        capabilities=capability_names(driver.capabilities) if driver is not None else [],
    )


@router.get("/devices", response_model=list[DeviceOut], name="api_devices", dependencies=[Depends(_view)])
async def list_devices(svc: ServicesDep) -> list[DeviceOut]:
    health = svc.controls.health()
    return [device_out(d, health[d.id], svc) for d in svc.controls.site.devices]
