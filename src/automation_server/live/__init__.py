"""The realtime layer shared by panels, admin and future clients: JSON protocol, hub, socket routes.

``live_router`` must be included in the FastAPI app **before** the FastHTML mount at ``/``
(WebSocket routes added after the mount are shadowed).
"""

from __future__ import annotations

from fastapi import APIRouter

from automation_server.live import admin_ws, panel_ws

__all__ = ["live_router"]

live_router = APIRouter()
live_router.include_router(panel_ws.router)
live_router.include_router(admin_ws.router)
