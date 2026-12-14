"""Admin → Controls (architecture §6, §11.5).

Routes (pages need ``status.view`` — operators get a read-only view; every POST needs ``config.edit``):

- ``GET /admin/controls`` (``admin_controls``): every control grouped by kind, with "Needs setup" /
  warning badges and the reasons from the live validation report, and "Device offline" for a control
  that is configured fine but cannot send right now (its state says ``available: false``).
- ``GET|POST /admin/controls/new``: create; ``GET|POST /admin/controls/{id}``: edit (the editor's edit
  operations post to the same URL with an ``op``).
- ``POST …/test``: fire a command through ``ControlService.command`` as the signed-in user and show the
  ack; ``GET …/state``: the control's live state line.
- ``POST …/delete``: refused while the control is placed on a panel unless confirmed (``force=1``).

**Saving** builds the control (field errors inline), checks the candidate site structurally (never saves
a site that fails ``SiteConfig`` validation) and runs ``core.validate.validate_site`` against the running
drivers. Issues are shown next to the option/binding they are about. A change that introduces *new*
errors is not saved unless the admin presses "Save anyway" (the control then shows "Needs setup" on the
panels); pre-existing problems never block an unrelated edit. After a save, ``ControlService.reload()``
makes it live and ``config_changed`` is audited; every problem the save introduced (the control's own,
or a panel's — e.g. a mute pairing it broke) is reported in a warning toast.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from fasthtml.common import A, B, Code, Div, Input, Label, Li, P, Span, Ul
from fasthtml.core import APIRouter as UIRouter
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from automation_server.auth.sessions import UserSession
from automation_server.core.controls import CommandResult
from automation_server.core.issues import Issue, Severity
from automation_server.core.model import (
    CONTROL_ID_RE,
    CommandOp,
    ConfirmMode,
    Control,
    ControlKind,
    Device,
    DisplayLaw,
    SiteConfig,
)
from automation_server.core.state import ControlState, Status
from automation_server.core.validate import ADDRESS_KIND, validate_site
from automation_server.db.repo import ConflictError
from automation_server.services import services
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card, CodeChip, EmptyState, StatusPill
from automation_server.web.components.slider import display_level
from automation_server.web.components.tables import Column, DataTable
from automation_server.web.components.toasts import toast_headers, toast_trigger
from automation_server.web.pages.admin._common import not_found
from automation_server.web.pages.admin._config.common import (
    EDIT,
    KIND_LABELS,
    VIEW,
    IssueList,
    Notice,
    ReadOnlyNote,
    breakable,
    can_edit,
    commit,
    config_page,
    dedupe_issues,
    forbidden_page,
    guard,
    plural,
    redirect,
    report_signature,
    run_db,
    short_message,
    text_field,
    user_actor,
)
from automation_server.web.pages.admin._config.control_form import (
    ControlDraft,
    ControlEditor,
    IconDialog,
    address_hint_text,
    apply_op,
    attach_issues,
    build_control,
    draft_from_control,
    draft_from_form,
    hint_keys,
    level_from_text,
    starter_draft,
)
from automation_server.web.pages.admin._config.layout_editor import cap_text

__all__ = ["router"]

router = UIRouter()

KIND_ICONS: Final[Mapping[ControlKind, str]] = {
    ControlKind.SCENE_GROUP: "lightbulb",
    ControlKind.LEVEL: "sliders-horizontal",
    ControlKind.MUTE: "volume-x",
}
STATUS_WORDS: Final[Mapping[Status, tuple[str, str]]] = {
    Status.UNKNOWN: ("No value yet", "off"),
    Status.PENDING: ("Pending", "accent"),
    Status.CONFIRMED: ("Confirmed", "ok"),
    Status.ASSUMED: ("Assumed", "off"),
    Status.ERROR: ("Error", "danger"),
}


def _valid_id(control_id: str) -> bool:
    return len(control_id) <= 64 and bool(CONTROL_ID_RE.fullmatch(control_id))


def _placements(site: SiteConfig, control_id: str) -> list[tuple[str, str, str]]:
    """``(panel slug, panel name, description)`` of every placement (or mute pairing) of a control."""
    found = []
    for panel in site.panels:
        for p in panel.placements:
            if p.control == control_id:
                found.append((panel.slug, panel.name, p.section.value))
            elif p.mute == control_id:
                found.append((panel.slug, panel.name, f"{p.section.value}, mute of {p.control}"))
    return found


def _stale_look_panels(site: SiteConfig, old: Control | None, new: Control) -> list[str]:
    """Names of the panels whose look filter (a placement's ``options``) of this control lists an option
    key the save renames or removes. The save goes ahead: the placement ignores the missing key, and a
    filter with no known look left fails closed (it shows none and that page says "Needs setup",
    :meth:`~automation_server.core.model.Placement.option_filter`); the admin is told to update those
    layouts."""
    if old is None:
        return []
    gone = {o.key for o in old.options} - {o.key for o in new.options}
    return sorted(
        {
            panel.name
            for panel in site.panels
            for p in panel.placements
            if p.control == new.id and p.options is not None and gone & set(p.options)
        }
    )


def _hints(svc: Any, draft: ControlDraft, devices: Sequence[Device]) -> dict[str, str]:
    by_id = {d.id: d for d in devices}
    address_kind = ADDRESS_KIND[draft.control_kind]
    hints = {}
    for prefix, row in hint_keys(draft):
        device = by_id.get(row.device)
        hints[prefix] = address_hint_text(
            device.driver if device else None,
            address_kind,
            row.address,
            svc.devices.get(row.device),
            registry=svc.devices.registry,
        )
    return hints


def _value_text(control: Control, value: Any) -> str:
    if value is None:
        return "—"
    if control.kind is ControlKind.LEVEL and isinstance(value, int | float) and not isinstance(value, bool):
        return display_level(float(value), control.params.display)
    if control.kind is ControlKind.MUTE:
        return "Muted" if value else "Unmuted"
    option = control.option(str(value)) if control.kind is ControlKind.SCENE_GROUP else None
    return option.label if option is not None else str(value)


def StateLine(control: Control, state: ControlState | None, *, refresh: bool = False) -> Any:
    word, tone = STATUS_WORDS[state.status if state else Status.UNKNOWN]
    attrs: dict[str, Any] = {}
    if refresh:
        attrs = {
            "hx_get": f"/admin/controls/{control.id}/state",
            "hx_trigger": "load delay:1500ms",
            "hx_swap": "outerHTML",
        }
    return Div(
        Span("Live state", cls="state-label"),
        B(_value_text(control, state.value if state else None), cls="state-value tnum"),
        StatusPill(word, tone=tone, dot=tone == "ok"),  # type: ignore[arg-type]
        Span("Unavailable", cls="pill pill-danger") if state is not None and not state.available else "",
        id="test-state",
        cls="state-line",
        **attrs,
    )


# --------------------------------------------------------------------------- list
def _bindings_summary(control: Control, devices: Mapping[str, Device]) -> Any:
    if control.kind is ControlKind.SCENE_GROUP:
        used = sorted({b.device for o in control.options for b in o.bindings})
        names = ", ".join(devices[d].name if d in devices else d for d in used) or "no device"
        n = len(control.options)
        return Div(
            Span(f"{n} option{'s' if n != 1 else ''}", cls="cell-main-light"), Span(names, cls="cell-sub")
        )
    if not control.bindings:
        return Span("No bindings", cls="muted")
    first = control.bindings[0]
    more = len(control.bindings) - 1
    return Div(
        Code(*breakable(first.address), cls="cell-code"),
        Span(
            devices[first.device].name if first.device in devices else first.device,
            f" · +{more} more" if more else "",
            cls="cell-sub",
        ),
    )


def _status_cell(
    control_id: str, broken: Mapping[str, str], warnings: Mapping[str, int], state: ControlState | None
) -> Any:
    if control_id in broken:
        reason = broken[control_id].removeprefix(f"{control_id}: ")
        return Div(
            StatusPill("Needs setup", tone="danger", icon="alert-circle"), Span(reason, cls="cell-sub reason")
        )
    if state is not None and not state.available:
        return Div(
            StatusPill("Device offline", tone="warn", icon="wifi-off"),
            Span("Configured; panels show it unavailable", cls="cell-sub"),
        )
    if warnings.get(control_id):
        return StatusPill(plural(warnings[control_id], "warning"), tone="warn", icon="alert-triangle")
    return StatusPill("Ready", tone="ok", icon="check")


@router("/admin/controls", methods=["get"], name="admin_controls")
async def controls_page(req: Request) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    site = await run_db(svc.repo.load_site)
    report = svc.controls.report
    broken = svc.controls.broken()
    warnings: dict[str, int] = {}
    for issue in report.warnings:
        if issue.control_id:
            warnings[issue.control_id] = warnings.get(issue.control_id, 0) + 1
    devices = site.devices_by_id()
    states = svc.controls.snapshot()
    editable = can_edit(user)
    cards = []
    for kind in ControlKind:
        members = [c for c in site.controls if c.kind is kind]
        if not members:
            continue
        rows = []
        for control in members:
            placed = _placements(site, control.id)
            panels = sorted({name for _slug, name, _where in placed})
            rows.append(
                [
                    Div(
                        Span(Icon(control.icon or KIND_ICONS[kind]), cls="row-icon", aria_hidden="true"),
                        Div(
                            A(control.label, href=f"/admin/controls/{control.id}", cls="cell-main"),
                            Code(*breakable(control.id), cls="cell-sub cell-code"),
                        ),
                        cls="row-ident",
                    ),
                    _bindings_summary(control, devices),
                    Div(*(Span(n, cls="tag") for n in panels), cls="tags")
                    if panels
                    else Span("Not placed", cls="muted"),
                    _status_cell(control.id, broken, warnings, states.get(control.id)),
                    Btn(
                        "Edit" if editable else "View",
                        variant="ghost",
                        size="xs",
                        icon="pencil" if editable else "eye",
                        href=f"/admin/controls/{control.id}",
                        aria_label=f"{'Edit' if editable else 'View'} {control.label}",
                    ),
                ]
            )
        _word, heading, text = KIND_LABELS[kind]
        cards.append(
            Card(
                DataTable(
                    ["Control", "Bindings", "Panels", "Status", Column("", cls="actions")],
                    rows,
                    caption=heading,
                    cls="controls-table",
                    caption_hidden=True,
                ),
                title=heading,
                sub=f"{len(members)} · {text}",
                actions=Btn(
                    "Add",
                    variant="ghost",
                    size="xs",
                    icon="plus",
                    href=f"/admin/controls/new?kind={kind.value}",
                )
                if editable
                else None,
                flush=True,
            )
        )
    notices: list[Any] = []
    deleted = req.query_params.get("deleted", "")
    if deleted and _valid_id(deleted):
        notices.append(Notice(f"Control “{deleted}” was deleted.", tone="ok"))
    if not editable:
        notices.append(ReadOnlyNote())
    if broken:
        items = [
            Li(
                A(control_id, href=f"/admin/controls/{control_id}", cls="mono-link"),
                Span(" — "),
                Span(reason.removeprefix(f"{control_id}: ")),
            )
            for control_id, reason in sorted(broken.items())
        ]
        notices.append(
            Notice(
                B(f"{plural(len(broken), 'control')} need{'s' if len(broken) == 1 else ''} setup. "),
                "Panels show them disabled until the problem is fixed.",
                Ul(*items, cls="notice-list"),
                tone="warn",
            )
        )
    if not cards:
        cards.append(
            Card(
                EmptyState(
                    "No controls yet",
                    text="A control is what panels show: a scene group, a level or a mute, bound to devices.",
                    icon="sliders-horizontal",
                    actions=Btn(
                        "New control", variant="primary", size="sm", icon="plus", href="/admin/controls/new"
                    )
                    if editable
                    else None,
                )
            )
        )
    summary = plural(len(site.controls), "control") + (
        f" · {len(broken)} need{'s' if len(broken) == 1 else ''} setup"
        if broken
        else " · all configured"
        if site.controls
        else " · none yet"
    )
    return await config_page(
        req,
        user,
        "Controls",
        *notices,
        Div(*cards, cls="cfg-stack"),
        active="controls",
        summary=summary,
        actions=Btn("New control", variant="primary", icon="plus", href="/admin/controls/new")
        if editable
        else None,
    )


# --------------------------------------------------------------------------- editor helpers
async def _editor_context(svc: Any) -> tuple[SiteConfig, list[Device]]:
    site = await run_db(svc.repo.load_site)
    return site, list(site.devices)


def _editor(
    svc: Any,
    draft: ControlDraft,
    devices: Sequence[Device],
    *,
    url: str,
    editable: bool,
    creating: bool,
    focus: str | None = None,
    dirty: bool = False,
    blocked: Sequence[Issue] = (),
) -> Any:
    return ControlEditor(
        draft,
        devices,
        url=url,
        editable=editable,
        creating=creating,
        focus=focus,
        dirty=dirty,
        blocked=blocked,
        hints=_hints(svc, draft, devices),
    )


def _live_issues(svc: Any, control_id: str) -> list[Issue]:
    return [i for i in svc.controls.report.issues if i.control_id == control_id]


async def _save(req: Request, user: Any, *, control_id: str | None) -> Any:
    """Shared by create (``control_id is None``) and edit: op handling, validation, save, reload."""
    svc = services(req)
    creating = control_id is None
    url = "/admin/controls/new" if creating else f"/admin/controls/{control_id}"
    site, devices = await _editor_context(svc)
    existing = site.control(control_id) if control_id else None
    if not creating and existing is None:
        return not_found(req, user, what="control")
    form = await req.form()
    draft = draft_from_form(form, fixed_id=control_id)
    op = text_field(form, "op", max_len=40)
    if op:
        focus = apply_op(draft, op, devices)
        return _editor(
            svc, draft, devices, url=url, editable=True, creating=creating, focus=focus, dirty=True
        )
    by_id = {d.id: d for d in devices}
    control = build_control(draft, by_id, creating=creating, existing=existing)
    if control is not None and creating and site.control(control.id) is not None:
        draft.errors["id"] = "Another control already uses this id"
        control = None
    if control is None:
        return (
            _editor(svc, draft, devices, url=url, editable=True, creating=creating, dirty=True),
            toast_trigger("Not saved: check the highlighted fields", "error"),
        )
    others = [c for c in site.controls if c.id != control.id]
    controls = (
        [*others, control] if creating else [control if c.id == control.id else c for c in site.controls]
    )
    try:
        candidate = SiteConfig.model_validate(
            {**site.model_dump(mode="json"), "controls": [c.model_dump(mode="json") for c in controls]}
        )
    except ValidationError as exc:
        draft.errors["id"] = str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
        return (
            _editor(svc, draft, devices, url=url, editable=True, creating=creating, dirty=True),
            toast_trigger("Not saved: the configuration would be inconsistent", "error"),
        )
    built = svc.devices.drivers()
    before = validate_site(site, built=built)
    after = validate_site(candidate, built=built)
    before_errors = report_signature(before.errors)
    new_errors = report_signature(after.errors) - before_errors
    force = text_field(form, "force", max_len=4) == "1"
    if new_errors and not force:
        blocked = dedupe_issues(i for i in after.errors if (i.code, i.message) in new_errors)
        leftover = attach_issues(draft, [i for i in after.issues if i.control_id == control.id])
        draft.issues.extend(i for i in leftover if i.control_id == control.id)
        return (
            _editor(
                svc, draft, devices, url=url, editable=True, creating=creating, dirty=True, blocked=blocked
            ),
            toast_trigger(f"Not saved: {plural(len(blocked), 'new problem')}", "error"),
        )
    try:
        await run_db(svc.repo.upsert_control, control)
    except ConflictError as exc:
        draft.errors["id"] = str(exc)
        return (
            _editor(svc, draft, devices, url=url, editable=True, creating=creating, dirty=True),
            toast_trigger("Not saved", "error"),
        )
    report = await commit(
        req,
        user,
        action="config_changed",
        target=f"control:{control.id}",
        detail={
            "what": "control",
            "op": "create" if creating else "update",
            "kind": control.kind.value,
            "forced": bool(new_errors),
        },
    )
    if creating:
        return redirect(req, f"/admin/controls/{control.id}?created=1")
    fresh = draft_from_control(control)
    issues = _live_issues(svc, control.id)
    attach_issues(fresh, issues)
    introduced = dedupe_issues(
        i for i in report.errors if (i.code, i.message) in report_signature(report.errors) - before_errors
    )
    errors = [i for i in issues if i.severity is Severity.ERROR]
    stale = _stale_look_panels(site, existing, control)
    if introduced:
        first = introduced[0]
        where = f" on {first.panel_slug}" if first.panel_slug and not first.control_id else ""
        message = f"Saved with {plural(len(introduced), 'problem')}{where}: {short_message(first)}"
        kind = "warning"
    elif errors:
        message, kind = f"Saved · needs setup: {errors[0].message.removeprefix(f'{control.id}: ')}", "warning"
    elif stale:
        message = (
            f"Saved · a renamed or removed look was shown on {', '.join(stale)}: "
            "check the looks shown in that layout"
        )
        kind = "warning"
    else:
        message, kind = "Control saved · panels updated", "success"
    return (
        _editor(svc, fresh, devices, url=url, editable=True, creating=False),
        toast_trigger(message, kind),  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------- create
@router("/admin/controls/new", methods=["get"], name="admin_control_new")
async def control_new_page(req: Request) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not can_edit(user):
        return await forbidden_page(
            req, user, "New control", active="controls", back=("Back to controls", "/admin/controls")
        )
    svc = services(req)
    _site, devices = await _editor_context(svc)
    draft = starter_draft(req.query_params.get("kind", ""), devices)
    editor = _editor(svc, draft, devices, url="/admin/controls/new", editable=True, creating=True)
    return await config_page(
        req,
        user,
        "New control",
        Div(editor, cls="cfg-main-wide"),
        IconDialog(),
        active="controls",
        summary="A scene group, level or mute that panels can show, bound to one or more devices.",
        crumbs=(("Operate", None), ("Controls", "/admin/controls"), ("New control", None)),
    )


@router("/admin/controls/new", methods=["post"], name="admin_control_create")
async def control_create(req: Request) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    return await _save(req, user, control_id=None)


# --------------------------------------------------------------------------- edit page
def _test_card(control: Control, state: ControlState | None, *, editable: bool) -> Any:
    url = f"/admin/controls/{control.id}/test"
    common = {
        "hx_post": url,
        "hx_target": "#test-result",
        "hx_swap": "outerHTML",
        "hx_sync": "#test-box:drop",
        "hx_disabled_elt": "this",
    }
    if control.kind is ControlKind.SCENE_GROUP:
        body: Any = Div(
            *(
                Btn(
                    o.label,
                    icon=o.icon or "circle",
                    size="sm",
                    hx_vals=f'{{"op": "select", "key": "{o.key}"}}',
                    # options the wall panel asks to hold are confirmed here too
                    hx_confirm=f"Send “{o.label}” to the device now?"
                    if o.confirm is ConfirmMode.HOLD
                    else None,
                    data_confirm_title=f"Test {o.label}" if o.confirm is ConfirmMode.HOLD else None,
                    data_confirm_ok="Send" if o.confirm is ConfirmMode.HOLD else None,
                    **common,
                )
                for o in control.options
            ),
            cls="test-buttons",
        )
    elif control.kind is ControlKind.MUTE:
        body = Div(
            Btn("Mute", icon="volume-x", size="sm", hx_vals='{"op": "mute", "value": "on"}', **common),
            Btn("Unmute", icon="volume-2", size="sm", hx_vals='{"op": "mute", "value": "off"}', **common),
            cls="test-buttons",
        )
    else:
        law = control.params.display
        unit = "dB" if law is DisplayLaw.X32_DB else "%"
        current = state.value if state is not None and isinstance(state.value, int | float) else None
        if isinstance(current, bool):
            current = None
        shown = cap_text(float(current), law) if current is not None else ("-20" if unit == "dB" else "50")
        body = Div(
            Label("Set to", fr="f-test-value", cls="label sr-only"),
            Div(
                Input(
                    type="text",
                    inputmode="decimal",
                    name="value",
                    id="f-test-value",
                    value=shown,
                    cls="input tnum",
                    aria_label=f"Level in {unit}",
                ),
                Span(unit, cls="input-suffix", aria_hidden="true"),
                cls="input-group test-input",
            ),
            Btn(
                "Send",
                icon="arrow-right",
                size="sm",
                hx_vals='{"op": "set"}',
                hx_include="#f-test-value",
                **common,
            ),
            cls="test-buttons",
        )
    return Card(
        Div(
            P(
                "Sends a real command through the same path as the panels, as you (audited). "
                "It uses the saved configuration.",
                cls="hint",
            ),
            body if editable else P("Testing needs the config.edit permission.", cls="hint"),
            StateLine(control, state),
            Div(id="test-result", cls="ack-slot"),
            cls="test-box",
            id="test-box",
        ),
        title="Test",
        sub="Fire it on the device",
        cls="test-card",
    )


def _status_card(
    control: Control, issues: Sequence[Issue], broken: str | None, state: ControlState | None
) -> Any:
    if broken:
        head = Notice(B("Needs setup. "), broken.removeprefix(f"{control.id}: "), tone="danger")
    elif state is not None and not state.available:
        head = Notice(
            B("Device offline. "),
            "The control is configured, but its device cannot be reached: panels show it as unavailable.",
            tone="warn",
            icon="wifi-off",
        )
    else:
        head = Notice("Ready: configured, and its device is reachable.", tone="ok")
    return Card(head, IssueList(list(issues), short=True), title="Status", cls="status-card")


def _placed_card(placed: Sequence[tuple[str, str, str]]) -> Any:
    if not placed:
        body: Any = P("Not on any panel yet. Add it in Panels → Layout.", cls="hint")
    else:
        body = Ul(
            *(
                Li(A(name, href=f"/admin/panels/{slug}"), Span(f" · {where}", cls="muted"))
                for slug, name, where in placed
            ),
            cls="link-list",
        )
    return Card(body, title="On panels", cls="placed-card")


def _danger_card(control: Control, placed: Sequence[tuple[str, str, str]]) -> Any:
    panels = sorted({name for _s, name, _w in placed})
    if panels:
        question = (
            f"“{control.label}” is on {', '.join(panels)}. Deleting it also removes it from "
            f"{'that panel' if len(panels) == 1 else 'those panels'}. Delete it?"
        )
        vals = '{"force": "1"}'
    else:
        question = f"Delete the control “{control.label}” ({control.id})? This cannot be undone."
        vals = "{}"
    return Card(
        Div(
            Div(
                P("Delete this control", cls="danger-title"),
                P("Panels that place it lose it." if panels else "It is not on any panel.", cls="hint"),
            ),
            Btn(
                "Delete control",
                variant="danger",
                size="sm",
                icon="trash-2",
                hx_post=f"/admin/controls/{control.id}/delete",
                hx_vals=vals,
                hx_confirm=question,
                data_confirm_title="Delete control",
                data_confirm_ok="Delete",
                hx_disabled_elt="this",
            ),
            cls="danger-row",
        ),
        title="Danger zone",
        cls="danger-card",
    )


@router("/admin/controls/{control_id}", methods=["get"], name="admin_control")
async def control_page(req: Request, control_id: str) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(control_id):
        return not_found(req, user, what="control")
    svc = services(req)
    site, devices = await _editor_context(svc)
    control = site.control(control_id)
    if control is None:
        return not_found(req, user, what="control")
    editable = can_edit(user)
    draft = draft_from_control(control)
    issues = _live_issues(svc, control_id)
    attach_issues(draft, issues)
    placed = _placements(site, control_id)
    live = svc.controls.site.control(control_id)
    state = svc.controls.snapshot([control_id]).get(control_id)
    notices: list[Any] = []
    if req.query_params.get("created"):
        notices.append(Notice("Control created. Place it on a panel in Panels → Layout.", tone="ok"))
    if not editable:
        notices.append(ReadOnlyNote())
    editor = _editor(
        svc, draft, devices, url=f"/admin/controls/{control_id}", editable=editable, creating=False
    )
    side = [
        _status_card(control, issues, svc.controls.broken().get(control_id), state),
        _test_card(live, state, editable=editable) if live is not None else "",
        _placed_card(placed),
        _danger_card(control, placed) if editable else "",
    ]
    word = KIND_LABELS[control.kind][0]
    return await config_page(
        req,
        user,
        control.label,
        *notices,
        Div(Div(editor, cls="cfg-col"), Div(*side, cls="cfg-col cfg-side"), cls="cfg-grid cfg-grid-editor"),
        IconDialog(),
        active="controls",
        summary=f"{control.id} · {word}",
        crumbs=(("Operate", None), ("Controls", "/admin/controls"), (control.label, None)),
    )


@router("/admin/controls/{control_id}", methods=["post"], name="admin_control_save")
async def control_save(req: Request, control_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(control_id):
        return not_found(req, user, what="control")
    return await _save(req, user, control_id=control_id)


# --------------------------------------------------------------------------- test / state
def _ack(control: Control, result: CommandResult) -> Any:
    if result.ok and result.noop:
        icon, cls, text = "info", "ack ack-info", "Already active: nothing was sent."
    elif result.ok:
        icon, cls = "check-circle", "ack ack-ok"
        text = f"Sent · applied {_value_text(control, result.applied)}"
        if result.error:  # sent, but not completely
            icon, cls, text = "alert-triangle", "ack ack-error", f"{text} · {result.error}"
    else:
        icon, cls, text = "x-circle", "ack ack-error", f"Not sent: {result.error or 'refused'}"
    return Div(
        Div(Icon(icon), Span(text), CodeChip(result.code) if result.code else "", cls="ack-line"),
        id="test-result",
        cls=cls,
        role="status",
    )


@router("/admin/controls/{control_id}/test", methods=["post"], name="admin_control_test")
async def control_test(req: Request, control_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(control_id):
        return not_found(req, user, what="control")
    svc = services(req)
    control = svc.controls.site.control(control_id)
    if control is None:
        return not_found(req, user, what="control")
    form = await req.form()
    op = text_field(form, "op", max_len=16)
    value: Any = None
    command = CommandOp.SET
    if control.kind is ControlKind.SCENE_GROUP and op == "select":
        command, value = CommandOp.SELECT, text_field(form, "key", max_len=40)
    elif control.kind is ControlKind.MUTE and op == "mute":
        value = text_field(form, "value", max_len=4) == "on"
    elif control.kind is ControlKind.LEVEL and op == "set":
        try:
            value = level_from_text(text_field(form, "value", max_len=16) or "", control.params.display)
        except ValueError as exc:
            return Div(
                Div(Icon("x-circle"), Span(str(exc)), cls="ack-line"), id="test-result", cls="ack ack-error"
            )
    else:
        return Div(
            Div(Icon("x-circle"), Span("Unknown test"), cls="ack-line"), id="test-result", cls="ack ack-error"
        )
    result = await svc.controls.command(user_actor(user, req), control_id, command, value)
    state = svc.controls.snapshot([control_id]).get(control_id)
    return _ack(control, result), _oob_state(control, state)


def _oob_state(control: Control, state: ControlState | None) -> Any:
    line = StateLine(control, state, refresh=True)
    line.attrs["hx-swap-oob"] = "true"
    return line


@router("/admin/controls/{control_id}/state", methods=["get"], name="admin_control_state")
async def control_state(req: Request, control_id: str) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(control_id):
        return not_found(req, user, what="control")
    svc = services(req)
    control = svc.controls.site.control(control_id)
    if control is None:
        return not_found(req, user, what="control")
    return StateLine(control, svc.controls.snapshot([control_id]).get(control_id))


# --------------------------------------------------------------------------- delete
@router("/admin/controls/{control_id}/delete", methods=["post"], name="admin_control_delete")
async def control_delete(req: Request, control_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(control_id):
        return not_found(req, user, what="control")
    svc = services(req)
    site = await run_db(svc.repo.load_site)
    control = site.control(control_id)
    if control is None:
        return not_found(req, user, what="control")
    form = await req.form()
    placed = _placements(site, control_id)
    if placed and text_field(form, "force", max_len=4) != "1":
        panels = ", ".join(sorted({name for _s, name, _w in placed}))
        message = f"Not deleted: it is on {panels}. Confirm to remove it from there too."
        return Response(
            message, status_code=409, media_type="text/plain", headers=toast_headers(message, "error")
        )
    await run_db(svc.repo.delete_control, control_id)
    await commit(
        req,
        user,
        action="config_changed",
        target=f"control:{control_id}",
        detail={"what": "control", "op": "delete", "removed_from": sorted({s for s, _n, _w in placed})},
    )
    return redirect(req, f"/admin/controls?deleted={control_id}")
