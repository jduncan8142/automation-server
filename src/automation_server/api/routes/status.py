"""``GET /api/v1/status`` (permission ``status.view``).

Build, uptime, every device's health, control counts (and how many are broken) and how many panels
have a live socket. ``async`` so the in-memory state is read on the event loop.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from automation_server.api.deps import ServicesDep, require_permission
from automation_server.api.routes.devices import device_out
from automation_server.api.schemas import StatusOut
from automation_server.auth.permissions import Permission

__all__ = ["router"]

router = APIRouter(tags=["status"])


@router.get(
    "/status",
    response_model=StatusOut,
    name="api_status",
    dependencies=[Depends(require_permission(Permission.STATUS_VIEW))],
)
async def get_status(svc: ServicesDep) -> StatusOut:
    site = svc.controls.site
    health = svc.controls.health()
    online = {c.panel_slug for c in svc.hub.connections(kind="panel")}
    return StatusOut(
        ok=True,
        build=svc.build,
        uptime_s=round(svc.uptime(), 1),
        devices=[device_out(d, health[d.id], svc) for d in site.devices],
        controls=len(site.controls),
        broken_controls=len(svc.controls.broken()),
        panels=len(site.panels),
        panels_online=sum(1 for p in site.panels if p.slug in online),
    )
