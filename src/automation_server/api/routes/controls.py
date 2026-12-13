"""``/api/v1/controls`` (architecture §4.4).

- ``GET /controls``, ``GET /controls/{control_id}`` — definitions plus current state (``status.view``).
- ``POST /controls/{control_id}/actions`` ``{op, value}`` — the same path as panel and dashboard
  commands (``ControlService.command`` as a user actor; ``controls.operate``; JSON body required).
  Answers the ack plus the control's state: ``200`` when it was applied, otherwise the ack with the
  status that fits its ``code`` (``403`` forbidden, ``404`` unknown control, ``422`` invalid op/value,
  ``409`` broken or unavailable, ``429`` rate, ``502`` device error).

The handlers are ``async`` so they read the in-memory control state on the event loop, where
``ControlService`` mutates it; only the session check (a dependency) touches the DB, in a thread.
"""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from fastapi.responses import JSONResponse

from automation_server.api.deps import JsonBody, ServicesDep, json_model, require_permission
from automation_server.api.schemas import ActionIn, ActionOut, ControlOut, ControlStateOut, OptionOut
from automation_server.auth.guards import NO_STORE, client_ip
from automation_server.auth.permissions import Permission, permissions_for
from automation_server.auth.sessions import UserSession
from automation_server.core.controls import Actor, ActorKind
from automation_server.core.model import CommandCode, Control
from automation_server.core.state import ControlState
from automation_server.services import Services

__all__ = ["ACTION_STATUS", "control_out", "router", "state_out"]

router = APIRouter(tags=["controls"])

ControlIdPath = Annotated[str, Path(description="Control id")]
"""Not pattern-checked: any id that names no control is a JSON ``404`` (never a ``422`` echoing it)."""

_view = require_permission(Permission.STATUS_VIEW)
_operate = require_permission(Permission.CONTROLS_OPERATE)

ACTION_STATUS: Final[dict[CommandCode, int]] = {
    "forbidden": status.HTTP_403_FORBIDDEN,
    "unknown_control": status.HTTP_404_NOT_FOUND,
    "invalid": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "broken": status.HTTP_409_CONFLICT,
    "unavailable": status.HTTP_409_CONFLICT,
    "rate": status.HTTP_429_TOO_MANY_REQUESTS,
    "device_error": status.HTTP_502_BAD_GATEWAY,
}
"""HTTP status of a refused action, by ack code."""


def state_out(state: ControlState | None) -> ControlStateOut | None:
    if state is None:
        return None
    return ControlStateOut(
        value=state.value,
        status=state.status,
        available=state.available,
        origin=state.origin,
        error=state.error,
        seq=state.seq,
        ts=state.ts,
    )


def control_out(control: Control, svc: Services, broken: dict[str, str]) -> ControlOut:
    return ControlOut(
        id=control.id,
        kind=control.kind,
        label=control.label,
        icon=control.icon,
        display=control.params.display,
        step=control.params.step,
        hard_max=control.params.hard_max,
        options=[OptionOut(key=o.key, label=o.label, icon=o.icon) for o in control.options],
        devices=sorted(control.device_ids()),
        broken=broken.get(control.id),
        state=state_out(svc.store.get(control.id)),
    )


def _no_such_control() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "No such control", headers=dict(NO_STORE))


@router.get("/controls", response_model=list[ControlOut], name="api_controls", dependencies=[Depends(_view)])
async def list_controls(svc: ServicesDep) -> list[ControlOut]:
    broken = svc.controls.broken()
    return [control_out(c, svc, broken) for c in svc.controls.site.controls]


@router.get(
    "/controls/{control_id}", response_model=ControlOut, name="api_control", dependencies=[Depends(_view)]
)
async def get_control(control_id: ControlIdPath, svc: ServicesDep) -> ControlOut:
    control = svc.controls.site.control(control_id)
    if control is None:
        raise _no_such_control()
    return control_out(control, svc, svc.controls.broken())


@router.post(
    "/controls/{control_id}/actions",
    response_model=ActionOut,
    name="api_control_action",
    dependencies=[Depends(_operate), JsonBody],
    responses={code: {"model": ActionOut} for code in sorted(set(ACTION_STATUS.values()))},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ActionIn.model_json_schema()}},
        }
    },
)
async def control_action(
    request: Request,
    body: Annotated[ActionIn, Depends(json_model(ActionIn))],
    control_id: ControlIdPath,
    user: Annotated[UserSession, Depends(_operate)],
    svc: ServicesDep,
) -> ActionOut | JSONResponse:
    if svc.controls.site.control(control_id) is None:
        raise _no_such_control()
    actor = Actor(
        ActorKind.USER,
        conn_id="api",
        user_id=user.user_id,
        username=user.username,
        permissions=frozenset(p.value for p in permissions_for(user.role)),
        ip=client_ip(request),
    )
    result = await svc.controls.command(actor, control_id, body.op, body.value)
    out = ActionOut(
        ok=result.ok,
        applied=result.applied,
        noop=result.noop,
        error=result.error,
        code=result.code,
        state=state_out(result.state or svc.store.get(control_id)),
    )
    if result.ok:
        return out
    code = (
        ACTION_STATUS.get(result.code, status.HTTP_409_CONFLICT) if result.code else status.HTTP_409_CONFLICT
    )
    return JSONResponse(out.body(), status_code=code, headers=dict(NO_STORE))
