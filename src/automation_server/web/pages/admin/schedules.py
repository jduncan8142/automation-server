"""``/admin/schedules``: timed looks and on/off actions (``core.schedules``; v1.1, OD 13).

Anyone with ``status.view`` sees the list; ``config.edit`` adds, edits, enables, disables and deletes;
``controls.operate`` may "Run now" (sent as the signed-in user, like the dashboard's controls).

=====================================================  ===========================  ==================
Route                                                  Name                         Does
=====================================================  ===========================  ==================
``GET  /admin/schedules``                              ``admin_schedules``          the page
``GET  /admin/schedules/new``                          ``admin_schedules_new``      create dialog
``POST /admin/schedules``                              ``admin_schedules_create``   create
``GET  /admin/schedules/{id}/edit``                    ``admin_schedules_edit``     edit dialog
``POST /admin/schedules/{id}``                         ``admin_schedules_update``   save
``POST /admin/schedules/{id}/enable`` / ``disable``    ``admin_schedules_enable``…  switch on/off
``POST /admin/schedules/{id}/delete``                  ``admin_schedules_delete``   delete
``POST /admin/schedules/{id}/run``                     ``admin_schedules_run``      run now
=====================================================  ===========================  ==================

Times are wall-clock times in the site time zone (``core.schedules.site_zone``), shown on the page.
Saving, enabling or editing re-arms a schedule from now, so a time already past never fires late.
Every change is audited as ``schedule_changed`` (``detail.change``: created, updated, enabled,
disabled, deleted) and reloads the scheduler.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from functools import partial
from typing import Any, Final

import anyio
from fasthtml.common import Div, Fieldset, Input, Label, Legend, P, Span
from fasthtml.core import APIRouter as UIRouter
from starlette.datastructures import FormData
from starlette.requests import Request

from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.sessions import UserSession
from automation_server.core.schedules import (
    DAY_NAMES,
    Schedule,
    ScheduleAction,
    action_label,
    actions_for,
    describe_when,
    parse_action_key,
    site_zone,
    zone_name,
)
from automation_server.db.repo import ScheduleFields
from automation_server.services import Services, services
from automation_server.web.components.forms import Checkbox, Select, TextInput
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card, StatusPill
from automation_server.web.components.tables import DataTable
from automation_server.web.pages.admin._common import user_actor
from automation_server.web.pages.admin._system.common import (
    DIALOG_BODY,
    When,
    audit,
    guard,
    guard_async,
    hx_done,
    hx_refuse,
    shell,
    valid_id,
)
from automation_server.web.pages.admin._system.ui import Callout, DialogForm, MenuItem, RowMenu, confirm

__all__ = ["parse_form", "router"]

router = UIRouter()

PAGE: Final = "/admin/schedules"
CARD_ID: Final = "schedules-card"
MAX_NAME: Final = 80
REPEATS: Final = (("weekly", "Weekly, on chosen days"), ("once", "Once, on one date"))
GONE: Final = "That schedule no longer exists."


# --------------------------------------------------------------------------- form parsing
def _date(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def parse_form(
    form: Mapping[str, Any] | FormData,
    actions: Sequence[ScheduleAction],
    *,
    now: datetime,
    zone: Any,
) -> tuple[ScheduleFields | None, dict[str, Any], dict[str, str]]:
    """Validate the dialog: ``(fields or None, values to re-render, errors by field name)``."""
    getlist = form.getlist if isinstance(form, FormData) else (lambda k: form.get(k) or [])
    name = str(form.get("name", "")).strip()
    action_key = str(form.get("action", ""))
    repeat = str(form.get("repeat", ""))
    on_date_raw = str(form.get("on_date", "")).strip()
    at_raw = str(form.get("at_time", "")).strip()
    start_raw = str(form.get("start_date", "")).strip()
    end_raw = str(form.get("end_date", "")).strip()
    raw_days = [str(d) for d in getlist("days")]
    enabled = form.get("enabled") in ("on", "true", "1")
    values: dict[str, Any] = {
        "name": name,
        "action": action_key,
        "repeat": repeat,
        "on_date": on_date_raw,
        "at_time": at_raw,
        "start_date": start_raw,
        "end_date": end_raw,
        "days": raw_days,
        "enabled": enabled,
    }
    errors: dict[str, str] = {}
    if not name:
        errors["name"] = "Give the schedule a name."
    elif len(name) > MAX_NAME:
        errors["name"] = f"Use at most {MAX_NAME} characters."
    parsed = parse_action_key(action_key)
    if parsed is None or action_key not in {a.key for a in actions}:
        errors["action"] = "Choose what to do."
    if repeat not in dict(REPEATS):
        errors["repeat"] = "Choose once or weekly."
    try:
        at = time.fromisoformat(at_raw).replace(second=0, microsecond=0, tzinfo=None) if at_raw else None
    except ValueError:
        at = None
    if at is None:
        errors["at_time"] = "Enter a time, e.g. 08:30."
    on_date = _date(on_date_raw)
    days = frozenset(int(d) for d in raw_days if d.isdigit() and 0 <= int(d) <= 6)
    start, end = _date(start_raw), _date(end_raw)
    if repeat == "once":
        if on_date is None:
            errors["on_date"] = "Enter the date."
        elif at is not None and datetime.combine(on_date, at, tzinfo=zone) <= now.astimezone(zone):
            errors["on_date"] = "That date and time has already passed."
    elif repeat == "weekly":
        if not days:
            errors["days"] = "Tick at least one day."
        if start_raw and start is None:
            errors["start_date"] = "Enter a valid date or leave it empty."
        if end_raw and end is None:
            errors["end_date"] = "Enter a valid date or leave it empty."
        if start and end and end < start:
            errors["end_date"] = "The last day is before the first day."
    if errors or parsed is None or at is None:
        return None, values, errors
    control_id, value = parsed
    weekly = repeat == "weekly"
    fields = ScheduleFields(
        name=name,
        enabled=enabled,
        control_id=control_id,
        value=value,
        repeat=repeat,
        at_time=at,
        on_date=None if weekly else on_date,
        days=days if weekly else frozenset(),
        start_date=start if weekly else None,
        end_date=end if weekly else None,
    )
    return fields, values, errors


def _values_of(schedule: Schedule) -> dict[str, Any]:
    action = ScheduleAction(schedule.control_id, schedule.value, "")
    return {
        "name": schedule.name,
        "action": action.key,
        "repeat": schedule.repeat,
        "on_date": schedule.on_date.isoformat() if schedule.on_date else "",
        "at_time": schedule.at_time.strftime("%H:%M"),
        "start_date": schedule.start_date.isoformat() if schedule.start_date else "",
        "end_date": schedule.end_date.isoformat() if schedule.end_date else "",
        "days": [str(d) for d in sorted(schedule.days)],
        "enabled": schedule.enabled,
    }


# --------------------------------------------------------------------------- dialog
def _days_field(values: Mapping[str, Any], error: str | None) -> Any:
    chosen = set(values.get("days") or [])
    boxes = [
        Label(
            Input(type="checkbox", name="days", value=str(i), checked=str(i) in chosen, cls="check-input"),
            Span(day),
            cls="check sched-day",
        )
        for i, day in enumerate(DAY_NAMES)
    ]
    return Fieldset(
        Legend("Days", cls="label"),
        Div(*boxes, cls="sched-days"),
        P(Icon("alert-circle"), Span(error), cls="field-error") if error else "",
        cls="field has-error sched-days-field" if error else "field sched-days-field",
    )


def ScheduleForm(
    actions: Sequence[ScheduleAction],
    zone: Any,
    *,
    schedule_id: int | None = None,
    values: Mapping[str, Any] | None = None,
    errors: Mapping[str, str] | None = None,
) -> Any:
    values = values or {"repeat": "weekly", "enabled": True}
    errors = errors or {}
    choices = [("", "Choose…"), *((a.key, a.label) for a in actions)]
    action = PAGE if schedule_id is None else f"{PAGE}/{schedule_id}"
    return DialogForm(
        "New schedule" if schedule_id is None else "Edit schedule",
        TextInput(
            "name",
            label="Name",
            value=values.get("name"),
            required=True,
            maxlength=str(MAX_NAME),
            autofocus=schedule_id is None,
            hint="E.g. “Sunday worship lights” or “Tree lights off”.",
            error=errors.get("name"),
        ),
        Select(
            "action",
            label="Do this",
            options=choices,
            value=values.get("action"),
            required=True,
            hint="Any look of a scene group (lights, smart plugs On/Off) or a mute.",
            error=errors.get("action"),
        ),
        Div(
            Select(
                "repeat",
                label="Repeat",
                options=REPEATS,
                value=values.get("repeat"),
                error=errors.get("repeat"),
            ),
            TextInput(
                "at_time",
                label="Time",
                type="time",
                value=values.get("at_time"),
                required=True,
                hint=zone_name(zone),
                error=errors.get("at_time"),
            ),
            cls="form-grid sys-form-pair",
        ),
        Div(
            TextInput(
                "on_date",
                label="Date",
                type="date",
                value=values.get("on_date"),
                error=errors.get("on_date"),
            ),
            cls="sched-once",
        ),
        Div(
            _days_field(values, errors.get("days")),
            Div(
                TextInput(
                    "start_date",
                    label="From (optional)",
                    type="date",
                    value=values.get("start_date"),
                    error=errors.get("start_date"),
                ),
                TextInput(
                    "end_date",
                    label="Until (optional)",
                    type="date",
                    value=values.get("end_date"),
                    hint="Inclusive; e.g. a holiday season.",
                    error=errors.get("end_date"),
                ),
                cls="form-grid sys-form-pair",
            ),
            cls="sched-weekly",
        ),
        Checkbox("enabled", label="Enabled", checked=bool(values.get("enabled"))),
        action=action,
        submit="Create schedule" if schedule_id is None else "Save schedule",
        icon="calendar-clock",
        sub="Runs at this wall-clock time, also across daylight saving changes.",
        data_schedule_form=True,
    )


# --------------------------------------------------------------------------- page
def _status(schedule: Schedule, label: str | None) -> Any:
    if label is None:
        return StatusPill(
            "Needs setup", tone="warn", icon="alert-triangle", title="The control or look is gone"
        )
    if not schedule.enabled:
        return StatusPill("Off", tone="off")
    return StatusPill("On", tone="ok", dot=True)


def _last(schedule: Schedule, now: datetime) -> Any:
    if schedule.last_status is None:
        return Span("Never", cls="faint")
    tone = {"ok": "ok", "warning": "warn", "failed": "danger", "missed": "warn"}[schedule.last_status]
    word = {"ok": "Done", "warning": "Partly", "failed": "Failed", "missed": "Missed"}[schedule.last_status]
    return Div(
        StatusPill(word, tone=tone, title=schedule.last_message or word),  # type: ignore[arg-type]
        Span(" ", When(schedule.last_run_at, now, empty=""), cls="cell-sub") if schedule.last_run_at else "",
        P(schedule.last_message, cls="cell-sub") if schedule.last_message else "",
    )


def _menu(schedule: Schedule, user: UserSession) -> Any:
    sid = schedule.id
    swap = {"hx_target": f"#{CARD_ID}", "hx_swap": "outerHTML"}
    items: list[Any] = []
    if has_permission(user.role, Permission.CONTROLS_OPERATE):
        items.append(
            MenuItem(
                "Run now",
                "zap",
                hx_post=f"{PAGE}/{sid}/run",
                **swap,
                **confirm(f"Run “{schedule.name}” now?", ok="Run now", tone="primary"),
            )
        )
    if has_permission(user.role, Permission.CONFIG_EDIT):
        items.append(MenuItem("Edit…", "pencil", hx_get=f"{PAGE}/{sid}/edit", hx_target=DIALOG_BODY))
        if schedule.enabled:
            items.append(MenuItem("Disable", "power", hx_post=f"{PAGE}/{sid}/disable", **swap))
        else:
            items.append(MenuItem("Enable", "check-circle", hx_post=f"{PAGE}/{sid}/enable", **swap))
        items.append(
            MenuItem(
                "Delete…",
                "trash-2",
                danger=True,
                hx_post=f"{PAGE}/{sid}/delete",
                **swap,
                **confirm(f"Delete the schedule “{schedule.name}”?", ok="Delete"),
            )
        )
    if not items:
        return ""
    return Div(
        *RowMenu(f"schedule-menu-{sid}", *items, label=f"More actions for {schedule.name}"),
        cls="sys-row-actions",
    )


def SchedulesCard(svc: Services, user: UserSession) -> Any:
    scheduler = svc.scheduler
    schedules = scheduler.schedules if scheduler is not None else ()
    controls = svc.controls.site.controls_by_id()
    now = svc.clock.now()
    rows = []
    for schedule in schedules:
        label = action_label(controls, schedule.control_id, schedule.value)
        upcoming = scheduler.next_run(schedule) if scheduler is not None and label is not None else None
        rows.append(
            [
                Div(Span(schedule.name, cls="cell-main"), Span(describe_when(schedule), cls="cell-sub")),
                label or Span(f"{schedule.control_id} = {schedule.value}", cls="faint"),
                _status(schedule, label),
                When(upcoming, now, mode="ahead", empty="—"),
                _last(schedule, now),
                _menu(schedule, user),
            ]
        )
    return Card(
        DataTable(
            ["Schedule", "Action", "Status", "Next run", "Last run", ""],
            rows,
            caption="Schedules",
            caption_hidden=True,
            empty="No schedules yet",
            empty_text="Add one to change a look or switch a plug at a set time.",
            cls="sys-users-table sched-table",
        ),
        title="Schedules",
        flush=True,
        id=CARD_ID,
    )


def _zone_note(zone: Any) -> Any:
    name = zone_name(zone)
    if name in ("UTC", "Etc/UTC"):
        return Callout(
            "The server's time zone is UTC, so schedule times are UTC. Set the site's zone on the server "
            "(e.g. ",
            Span("sudo timedatectl set-timezone America/Chicago", cls="mono"),
            ") and restart the service.",
            tone="warn",
            title="Times are in UTC",
        )
    return Callout(f"Times are in {name}, the server's time zone.", tone="info")


def _actions(svc: Services) -> list[ScheduleAction]:
    return actions_for(svc.controls.site.controls)


@router(PAGE, methods=["get"], name="admin_schedules")
def schedules_page(req: Request) -> Any:
    user = guard(req, Permission.STATUS_VIEW)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    zone = svc.scheduler.zone if svc.scheduler is not None else site_zone()
    add = (
        Btn("Add schedule", variant="primary", icon="plus", hx_get=f"{PAGE}/new", hx_target=DIALOG_BODY)
        if has_permission(user.role, Permission.CONFIG_EDIT)
        else None
    )
    return shell(
        req,
        user,
        "Schedules",
        Div(_zone_note(zone), cls="sched-note"),
        SchedulesCard(svc, user),
        active="schedules",
        summary="Change a look or switch a plug at a set date and time, once or every week",
        actions=add,
    )


@router(f"{PAGE}/new", methods=["get"], name="admin_schedules_new")
def schedules_new(req: Request) -> Any:
    user = guard(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    return ScheduleForm(_actions(svc), _zone(svc))


def _zone(svc: Services) -> Any:
    return svc.scheduler.zone if svc.scheduler is not None else site_zone()


async def _reload(svc: Services) -> None:
    if svc.scheduler is not None:
        await svc.scheduler.reload()


def _done(req: Request, svc: Services, user: UserSession, toast: str, *, close: bool = False) -> Any:
    return hx_done(
        req,
        SchedulesCard(svc, user),
        redirect=PAGE,
        toast=toast,
        close_dialog=close,
        retarget=f"#{CARD_ID}",
        reswap="outerHTML",
    )


@router(PAGE, methods=["post"], name="admin_schedules_create")
async def schedules_create(req: Request) -> Any:
    user = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    actions, zone = _actions(svc), _zone(svc)
    fields, values, errors = parse_form(await req.form(), actions, now=svc.clock.now(), zone=zone)
    if fields is None:
        return ScheduleForm(actions, zone, values=values, errors=errors)
    record = await anyio.to_thread.run_sync(
        partial(svc.repo.create_schedule, fields, created_by=user.username)
    )
    _log_change(svc, req, user, record, change="created")
    await _reload(svc)
    return _done(req, svc, user, f"Created “{record.name}”.", close=True)


def _log_change(svc: Services, req: Request, user: UserSession, schedule: Schedule, *, change: str) -> None:
    """One ``schedule_changed`` audit row (``detail.change``: created, updated, enabled, ...)."""
    audit(
        svc, req, user, "schedule_changed", target=f"schedule:{schedule.id}", detail=_detail(change, schedule)
    )


def _detail(change: str, schedule: Schedule) -> dict[str, Any]:
    return {
        "change": change,
        "name": schedule.name,
        "control": schedule.control_id,
        "value": schedule.value,
        "when": describe_when(schedule),
        "enabled": schedule.enabled,
    }


def _get(svc: Services, schedule_id: int) -> Schedule | None:
    return svc.repo.get_schedule(schedule_id) if valid_id(schedule_id) else None


@router(f"{PAGE}/{{schedule_id:int}}/edit", methods=["get"], name="admin_schedules_edit")
def schedules_edit(req: Request, schedule_id: int) -> Any:
    user = guard(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    schedule = _get(svc, schedule_id)
    if schedule is None:
        return hx_refuse(req, GONE, redirect=PAGE)
    return ScheduleForm(_actions(svc), _zone(svc), schedule_id=schedule.id, values=_values_of(schedule))


@router(f"{PAGE}/{{schedule_id:int}}", methods=["post"], name="admin_schedules_update")
async def schedules_update(req: Request, schedule_id: int) -> Any:
    user = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    actions, zone = _actions(svc), _zone(svc)
    fields, values, errors = parse_form(await req.form(), actions, now=svc.clock.now(), zone=zone)
    if fields is None:
        return ScheduleForm(actions, zone, schedule_id=schedule_id, values=values, errors=errors)
    record = (
        await anyio.to_thread.run_sync(svc.repo.update_schedule, schedule_id, fields)
        if valid_id(schedule_id)
        else None
    )
    if record is None:
        return hx_refuse(req, GONE, redirect=PAGE)
    _log_change(svc, req, user, record, change="updated")
    await _reload(svc)
    return _done(req, svc, user, f"Saved “{record.name}”.", close=True)


async def _switch(req: Request, schedule_id: int, *, enabled: bool) -> Any:
    user = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    record = (
        await anyio.to_thread.run_sync(svc.repo.set_schedule_enabled, schedule_id, enabled)
        if valid_id(schedule_id)
        else None
    )
    if record is None:
        return hx_refuse(req, GONE, redirect=PAGE)
    change = "enabled" if enabled else "disabled"
    _log_change(svc, req, user, record, change=change)
    await _reload(svc)
    return _done(req, svc, user, f"{'Enabled' if enabled else 'Disabled'} “{record.name}”.")


@router(f"{PAGE}/{{schedule_id:int}}/enable", methods=["post"], name="admin_schedules_enable")
async def schedules_enable(req: Request, schedule_id: int) -> Any:
    return await _switch(req, schedule_id, enabled=True)


@router(f"{PAGE}/{{schedule_id:int}}/disable", methods=["post"], name="admin_schedules_disable")
async def schedules_disable(req: Request, schedule_id: int) -> Any:
    return await _switch(req, schedule_id, enabled=False)


@router(f"{PAGE}/{{schedule_id:int}}/delete", methods=["post"], name="admin_schedules_delete")
async def schedules_delete(req: Request, schedule_id: int) -> Any:
    user = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)

    def work() -> Schedule | None:
        schedule = _get(svc, schedule_id)
        if schedule is not None:
            svc.repo.delete_schedule(schedule_id)
        return schedule

    record = await anyio.to_thread.run_sync(work)
    if record is None:
        return hx_refuse(req, GONE, redirect=PAGE)
    _log_change(svc, req, user, record, change="deleted")
    await _reload(svc)
    return _done(req, svc, user, f"Deleted “{record.name}”.")


@router(f"{PAGE}/{{schedule_id:int}}/run", methods=["post"], name="admin_schedules_run")
async def schedules_run(req: Request, schedule_id: int) -> Any:
    user = await guard_async(req, Permission.CONTROLS_OPERATE)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    scheduler = svc.scheduler
    result = (
        await scheduler.run_now(schedule_id, actor=user_actor(user, req)) if scheduler is not None else None
    )
    if result is None:
        return hx_refuse(req, GONE, redirect=PAGE)
    if not result.ok:
        return hx_refuse(req, result.error or "Not sent", redirect=PAGE)
    message = result.error or ("Already on." if result.noop else "Sent.")
    return _done(req, svc, user, message)
