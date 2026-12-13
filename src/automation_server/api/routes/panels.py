"""``GET /api/v1/panels`` including presence (``status.view``).

Each panel with its theme, its effective authorization mode (the panel's override, else the site
setting ``panel.auth_mode``) and the sockets connected for it right now (hub presence).
"""

from __future__ import annotations

import anyio
from fastapi import APIRouter, Depends

from automation_server.api.deps import ServicesDep, require_permission
from automation_server.api.schemas import ConnectionOut, PanelOut
from automation_server.auth.permissions import Permission
from automation_server.core.model import PanelAuthMode

__all__ = ["router"]

router = APIRouter(tags=["panels"])

_view = require_permission(Permission.STATUS_VIEW)


@router.get("/panels", response_model=list[PanelOut], name="api_panels", dependencies=[Depends(_view)])
async def list_panels(svc: ServicesDep) -> list[PanelOut]:
    default = PanelAuthMode(await anyio.to_thread.run_sync(svc.repo.get_setting, "panel.auth_mode"))
    out = []
    for panel in svc.controls.site.panels:
        conns = sorted(svc.hub.connections(kind="panel", panel_slug=panel.slug), key=lambda c: c.connected_at)
        out.append(
            PanelOut(
                slug=panel.slug,
                name=panel.name,
                theme=panel.theme,
                auth_mode=panel.auth_mode or default,
                online=len(conns),
                connections=[
                    ConnectionOut(
                        conn=c.id,
                        ip=c.ip,
                        build=c.build,
                        section=c.section,
                        user_agent=c.user_agent,
                        connected_at=c.connected_at,
                        last_seen=c.last_seen,
                    )
                    for c in conns
                ],
            )
        )
    return out
