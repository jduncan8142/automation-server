"""Request/response models for ``/api/v1`` (architecture §4.4).

Responses are frozen models built by the route modules from ``ControlService``, the hub and the repo;
the field names follow the live protocol (``live.protocol``) wherever the two describe the same thing,
so a client can share its handling of ``state``/``health`` between the socket and the API.

Mutations require ``Content-Type: application/json`` (``api.deps.require_json``).
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictStr

from automation_server.core.model import (
    CommandCode,
    CommandOp,
    ControlKind,
    DisplayLaw,
    PanelAuthMode,
    Section,
    Theme,
)
from automation_server.core.state import Status
from automation_server.drivers.base import Health

__all__ = [
    "ActionIn",
    "ActionOut",
    "ConnectionOut",
    "ControlOut",
    "ControlStateOut",
    "DeviceOut",
    "OptionOut",
    "PanelOut",
    "StatusOut",
]

Value = Annotated[StrictBool | StrictFloat | StrictStr | None, Field(union_mode="left_to_right")]


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True)


class ControlStateOut(_Out):
    value: Value = None
    status: Status
    available: bool
    origin: str | None = None
    error: str | None = None
    seq: int
    ts: float = 0.0
    """Wall-clock epoch seconds of the last change."""


class OptionOut(_Out):
    key: str
    label: str
    icon: str | None = None


class ControlOut(_Out):
    id: str
    kind: ControlKind
    label: str
    icon: str | None = None
    display: DisplayLaw
    step: float = 0.01
    hard_max: float
    options: list[OptionOut] = Field(default_factory=list)
    devices: list[str] = Field(default_factory=list)
    """Devices this control is bound to (command or feedback)."""
    broken: str | None = None
    """Why the control is disabled ("Needs setup"), or None."""
    state: ControlStateOut | None = None


class DeviceOut(_Out):
    id: str
    name: str
    driver: str
    enabled: bool
    group: str | None = None
    health: Health
    detail: str = ""
    last_seen: float | None = None
    """Wall-clock epoch seconds of the last message from the device, when the driver knows it."""
    capabilities: list[str] = Field(default_factory=list)
    """Lower-case ``Capability`` names of the running driver (empty when it is not running)."""


class ConnectionOut(_Out):
    """One live panel socket (hub presence)."""

    conn: str
    ip: str | None = None
    build: str = ""
    section: Section = Section.MAIN
    user_agent: str = ""
    connected_at: float
    last_seen: float


class PanelOut(_Out):
    slug: str
    name: str
    theme: Theme
    auth_mode: PanelAuthMode
    """Effective mode: the panel's override, else the site default."""
    online: int = 0
    """Connected sockets for this panel right now."""
    connections: list[ConnectionOut] = Field(default_factory=list)


class StatusOut(_Out):
    ok: bool
    build: str
    uptime_s: float
    devices: list[DeviceOut] = Field(default_factory=list)
    controls: int = 0
    broken_controls: int = 0
    panels: int = 0
    panels_online: int = 0
    """Configured panels with at least one connected socket."""


class ActionIn(BaseModel):
    """``POST /controls/{id}/actions``: the same ops and values as a live ``cmd``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    op: CommandOp
    value: Value = None


class ActionOut(_Out):
    ok: bool
    applied: Value = None
    noop: bool = False
    error: str | None = None
    code: CommandCode | None = None
    """Machine-readable failure code (same values as the live ``ack``)."""
    state: ControlStateOut | None = None

    def body(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
