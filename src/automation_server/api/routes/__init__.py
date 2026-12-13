"""``/api/v1`` route modules; each exposes a module-level FastAPI ``router``.

:data:`ROUTERS` is what ``api/__init__.py`` includes under ``/api/v1``: add a module here (F2 owns this
file), never in ``api/__init__.py``.
"""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter

from automation_server.api.routes import controls, devices, panels, status

__all__ = ["ROUTERS"]

ROUTERS: Final[tuple[APIRouter, ...]] = (status.router, controls.router, devices.router, panels.router)
