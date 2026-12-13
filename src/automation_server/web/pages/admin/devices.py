"""Admin → Devices (architecture §5, §11.5).

Routes (pages need ``status.view`` — operators get a read-only view; every POST needs ``config.edit``):

- ``GET /admin/devices`` (``admin_devices``): device cards with health badge, detail and usage.
- ``GET|POST /admin/devices/new``, ``GET|POST /admin/devices/{id}``: create / edit with a form generated
  from the driver's ``config_model`` (``_config.device_form``); the secret field takes only a reference.
- ``POST …/apply``: ``ControlService.restart_device`` (restart the driver with the saved settings).
- ``POST …/discover``: the driver's discoverable points as a table; ``GET …/points?kind=`` the same as a
  ``<datalist>`` for the control editor's address fields; ``GET …/address-hint`` the helper line under an
  address field (the QLC+ input channel of an OSC path).
- ``POST …/simulate``: the Simulate card of ``sim`` devices (online/offline, latency and drop rate,
  inject an external change); runtime only, reset when the driver restarts.
- ``POST …/delete``: refused while bindings, ``reassert_on`` or another device's ``health_from`` refer to
  the device (the page lists where).

Saving validates the config with the driver's model (field errors inline), checks the candidate site and
runs ``core.validate.validate_site`` with the new settings; a change that would introduce new errors (for
example bindings whose addresses the new driver refuses) is only saved through "Save anyway". Then
``ControlService.reload()`` applies it (changed drivers restart) and ``device_changed`` is audited. A
change of a device's status-chip group (or enabled flag), a new grouped device or a deleted one also
reloads the open kiosks, whose headers show one chip per group.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Final

from fasthtml.common import (
    A,
    Button,
    Code,
    Datalist,
    Div,
    Fieldset,
    Input,
    Label,
    Li,
    Optgroup,
    Option,
    P,
    Span,
    Ul,
)
from fasthtml.common import Select as SelectEl
from fasthtml.core import APIRouter as UIRouter
from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import Response

from automation_server.audit import target_device
from automation_server.auth.sessions import UserSession
from automation_server.core.model import (
    DEVICE_ID_RE,
    Device,
    SiteConfig,
)
from automation_server.core.simulate import MAX_SIM_LATENCY_MS, SIM_ACTIONS, SimulateResult
from automation_server.core.validate import validate_site
from automation_server.db.repo import ConflictError
from automation_server.drivers.base import (
    AddressKind,
    Capability,
    DeviceHealth,
    Health,
    Simulation,
    simulation_of,
)
from automation_server.drivers.registry import UnknownDriver
from automation_server.services import services
from automation_server.web.components.format import ago_seconds, device_address, device_icon
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import (
    Btn,
    Card,
    EmptyState,
    HealthPill,
    health_presentation,
)
from automation_server.web.components.tables import DataTable
from automation_server.web.components.toasts import toast_headers, toast_trigger
from automation_server.web.pages.admin._common import audit_user_action, not_found
from automation_server.web.pages.admin._config.common import (
    EDIT,
    RESERVED_IDS,
    VIEW,
    IssueList,
    Notice,
    ReadOnlyNote,
    breakable,
    can_edit,
    commit,
    config_page,
    dedupe_issues,
    dom_id,
    forbidden_page,
    guard,
    plural,
    redirect,
    report_signature,
    run_db,
    text_field,
)
from automation_server.web.pages.admin._config.control_form import address_hint_text
from automation_server.web.pages.admin._config.device_form import (
    DRIVER_INFO,
    DeviceForm,
    DeviceValues,
    FieldSpec,
    field_specs,
    parse_config,
    scrub,
    secret_error,
    values_from_device,
    values_from_form,
)
from automation_server.web.pages.admin._config.discovery import DiscoveryError, discover_points

__all__ = ["router"]

router = UIRouter()

HEALTH_ID: Final = "health-card"
SIM_ID: Final = "sim-card"
_FIELD_RE: Final = re.compile(r"^(?:opt-\d{1,2}-)?b-\d{1,2}-address$")
CAPABILITY_WORDS: Final = (
    (Capability.RECALL, "Recall"),
    (Capability.LEVEL, "Levels"),
    (Capability.MUTE, "Mutes"),
    (Capability.READ, "Read"),
    (Capability.SUBSCRIBE, "Live updates"),
    (Capability.HEALTH, "Health"),
    (Capability.DISCOVER, "Discovery"),
)


def _valid_id(device_id: str) -> bool:
    return bool(DEVICE_ID_RE.fullmatch(device_id))


def _address(svc: Any, device: Device) -> str:
    """The same words as the dashboard's device card (``format.device_address``); "—" when unknown."""
    return device_address(device, svc.devices.get(device.id)) or "—"


def _model(svc: Any, driver: str) -> type[BaseModel] | None:
    try:
        return svc.devices.registry.get(driver).config_model
    except UnknownDriver:
        return None


def _specs(svc: Any, driver: str) -> list[FieldSpec]:
    model = _model(svc, driver)
    return field_specs(model) if model is not None else []


def _references(site: SiteConfig, device_id: str) -> list[tuple[str, str, str]]:
    """``(what, description, href)`` for everything that refers to a device."""
    refs: list[tuple[str, str, str]] = []
    for control in site.controls:
        for option_key, binding in control.iter_bindings():
            if binding.device == device_id:
                where = f"{control.label} · {option_key}" if option_key else control.label
                refs.append(("binding", f"{where} → {binding.address}", f"/admin/controls/{control.id}"))
        if device_id in control.params.reassert_on:
            refs.append(
                ("reassert", f"{control.label} re-sends when it comes back", f"/admin/controls/{control.id}")
            )
    for other in site.devices:
        if other.id != device_id and other.config.get("health_from") == device_id:
            refs.append(("health_from", f"{other.name} borrows its health", f"/admin/devices/{other.id}"))
    return refs


def _secret_found(svc: Any, ref: str) -> bool | None:
    """Worker thread: whether a secret reference resolves (the value is discarded at once)."""
    if not ref or secret_error(ref):
        return None
    try:
        svc.secrets.resolve(ref)
    except Exception:
        return False
    return True


def _driver_order(kinds: Sequence[str]) -> list[str]:
    """Built-in drivers in a sensible order (consoles, lighting, simulator), then plugins A–Z."""
    known = [k for k in DRIVER_INFO if k in kinds]
    return known + sorted(k for k in kinds if k not in DRIVER_INFO)


def _groups(site: SiteConfig) -> list[str]:
    return sorted({d.group for d in site.devices if d.group})


# --------------------------------------------------------------------------- cards
def HealthCard(svc: Any, device: Device, *, editable: bool, oob: bool = False) -> Any:
    health = svc.controls.health().get(device.id) or (
        DeviceHealth(Health.DISABLED) if not device.enabled else svc.devices.health(device.id)
    )
    driver = svc.devices.get(device.id)
    caps = driver.capabilities if driver is not None else Capability.NONE
    error = svc.devices.errors().get(device.id)
    now = svc.clock.time()
    last = (
        ago_seconds(now - health.last_seen, precise=True)
        if health.last_seen is not None
        else "never"
        if device.enabled
        else "—"
    )
    issues = [i for i in svc.controls.report.issues if i.device_id == device.id and i.control_id is None]
    shown = health_presentation(health.status)
    rows = [
        Div(Span("Status", cls="kv-key"), HealthPill(health.status), cls="kv"),
        Div(Span("Last heard", cls="kv-key"), Span(last, cls="tnum"), cls="kv"),
        Div(Span("Address", cls="kv-key"), Code(_address(svc, device)), cls="kv"),
    ]
    return Card(
        Div(*rows, cls="kv-list"),
        P(
            Icon(shown.icon),
            Span(health.detail or error or shown.word),
            cls=f"health-detail tone-{shown.tone}",
        )
        if (health.detail or error)
        else "",
        Div(
            *(
                Span(word, cls="cap-chip" + (" is-on" if flag in caps else ""))
                for flag, word in CAPABILITY_WORDS
            ),
            cls="cap-chips",
            aria_label="Capabilities",
        )
        if driver is not None
        else P("No driver is running for this device.", cls="hint"),
        IssueList(issues) if issues else "",
        title="Health",
        sub=device.driver,
        actions=Btn(
            "Apply",
            size="xs",
            icon="refresh-cw",
            hx_post=f"/admin/devices/{device.id}/apply",
            hx_target=f"#{HEALTH_ID}",
            hx_swap="outerHTML",
            hx_disabled_elt="this",
            title="Restart the driver with the saved settings",
        )
        if editable
        else None,
        id=HEALTH_ID,
        cls="health-card",
        hx_swap_oob="true" if oob else None,
    )


def _point_options(points: Sequence[tuple[str, AddressKind]]) -> list[Any]:
    """Watched points grouped by kind (scenes, levels, mutes) for the Simulate card."""
    words = {AddressKind.RECALL: "Scenes", AddressKind.LEVEL: "Levels", AddressKind.MUTE: "Mutes"}
    groups = []
    for kind, word in words.items():
        members = [address for address, k in points if k is kind]
        if members:
            groups.append(Optgroup(*(Option(a, value=a) for a in members), label=word))
    return groups


def _drop_rate(driver: Simulation) -> float:
    """The simulator's current drop rate."""
    return float(driver.drop_rate)


def _history_value(op: str, value: Any) -> str:
    """A simulated command's value as words: levels in %, mutes on/off, recalls as "recall"."""
    if op == "level" and isinstance(value, int | float) and not isinstance(value, bool):
        return f"{float(value) * 100:.0f} %"
    if op == "mute":
        return "muted" if value else "unmuted"
    if op == "recall":
        return "recalled" if value else "released"
    return str(value)


def SimCard(driver: Simulation, device: Device, *, editable: bool) -> Any:
    url = f"/admin/devices/{device.id}/simulate"
    common = {"hx_post": url, "hx_target": f"#{SIM_ID}", "hx_swap": "outerHTML", "hx_sync": f"#{SIM_ID}:drop"}
    points = sorted(driver.watched.items())
    history = list(driver.history)[-5:][::-1]
    online = driver.online
    controls = Fieldset(
        Div(
            Span("Device", cls="label", id="sim-online-label"),
            Div(
                Button(
                    Span(cls="dot", aria_hidden="true"),
                    Span("Online"),
                    type="button",
                    cls="seg-btn",
                    aria_pressed="true" if online else "false",
                    hx_vals='{"action": "online"}',
                    **common,
                ),
                Button(
                    Icon("wifi-off"),
                    Span("Offline"),
                    type="button",
                    cls="seg-btn",
                    aria_pressed="false" if online else "true",
                    hx_vals='{"action": "offline"}',
                    **common,
                ),
                cls="seg seg-block sim-seg",
                role="group",
                aria_labelledby="sim-online-label",
            ),
            cls="field",
        ),
        Div(
            Div(
                Label("Latency", fr="sim-latency", cls="label"),
                Div(
                    Input(
                        type="text",
                        inputmode="numeric",
                        name="latency_ms",
                        id="sim-latency",
                        value=str(driver.latency_ms),
                        cls="input tnum",
                    ),
                    Span("ms", cls="input-suffix", aria_hidden="true"),
                    cls="input-group",
                ),
                cls="field",
            ),
            Div(
                Label("Drop rate", fr="sim-drop", cls="label"),
                Div(
                    Input(
                        type="text",
                        inputmode="decimal",
                        name="drop_pct",
                        id="sim-drop",
                        value=f"{_drop_rate(driver) * 100:g}",
                        cls="input tnum",
                    ),
                    Span("%", cls="input-suffix", aria_hidden="true"),
                    cls="input-group",
                ),
                cls="field",
            ),
            Btn(
                "Set", size="sm", hx_vals='{"action": "tune"}', hx_include="#sim-latency, #sim-drop", **common
            ),
            cls="sim-tune",
        ),
        Div(
            Span("Someone at the desk", cls="label"),
            Div(
                Div(
                    SelectEl(
                        *_point_options(points),
                        name="point",
                        id="sim-point",
                        cls="input",
                        aria_label="Point",
                    ),
                    Icon("chevron-down", cls="icon select-chevron"),
                    cls="select-wrap",
                ),
                Input(
                    type="text",
                    name="value",
                    id="sim-value",
                    cls="input tnum",
                    placeholder="0–100 · on",
                    aria_label="Value: 0–100 for levels, on or off for mutes and scenes",
                ),
                Btn(
                    "Inject",
                    size="sm",
                    icon="zap",
                    hx_vals='{"action": "inject"}',
                    hx_include="#sim-point, #sim-value",
                    **common,
                ),
                cls="sim-inject",
            )
            if points
            else P("No watched points yet: bind a control to this device first.", cls="hint"),
            P(
                "Levels take 0–100 (%), mutes and scenes on/off. "
                "Panels see it as a change made at the device.",
                cls="hint",
            ),
            cls="field",
        ),
        disabled=not editable,
        cls="plain-fieldset sim-controls",
    )
    return Card(
        P("Runtime only: changes here are not saved and reset when the driver restarts.", cls="hint"),
        controls,
        Div(
            Span("Last commands", cls="label"),
            Ul(
                *(
                    Li(Code(c.address), Span(f" {_history_value(c.op, c.value)}", cls="muted"))
                    for c in history
                ),
                cls="sim-history",
            )
            if history
            else P("None yet.", cls="hint"),
            cls="field",
        ),
        title="Simulate",
        sub="sim device",
        id=SIM_ID,
        cls="sim-card" + ("" if editable else " is-readonly"),
    )


def _used_card(refs: Sequence[tuple[str, str, str]]) -> Any:
    if not refs:
        return Card(P("Nothing uses this device yet.", cls="hint"), title="Used by", cls="used-card")
    return Card(
        Ul(
            *(
                Li(A(text, href=href), Span(f" · {what.replace('_', ' ')}", cls="muted"))
                for what, text, href in refs
            ),
            cls="link-list",
        ),
        title="Used by",
        sub=f"{len(refs)} reference{'s' if len(refs) != 1 else ''}",
        cls="used-card",
    )


def _danger_card(device: Device, refs: Sequence[tuple[str, str, str]]) -> Any:
    blocked = bool(refs)
    return Card(
        Div(
            Div(
                P("Delete this device", cls="danger-title"),
                P(
                    "Remove its bindings and references first (listed under Used by)."
                    if blocked
                    else "Stops its driver and removes it.",
                    cls="hint",
                ),
            ),
            Btn(
                "Delete device",
                variant="danger",
                size="sm",
                icon="trash-2",
                disabled=blocked,
                hx_post=f"/admin/devices/{device.id}/delete",
                hx_confirm=f"Delete the device “{device.name}” ({device.id})? This cannot be undone.",
                data_confirm_title="Delete device",
                data_confirm_ok="Delete",
                hx_disabled_elt="this",
            ),
            cls="danger-row",
        ),
        title="Danger zone",
        cls="danger-card",
    )


def _discover_card(device: Device, *, editable: bool) -> Any:
    return Card(
        Div(
            P(
                "Ask the device which points it offers (console channel names, QLC+ functions). The control "
                "editor suggests them as you type an address.",
                cls="hint",
            ),
            id="discover-result",
            cls="discover-result",
        ),
        title="Discover",
        actions=Btn(
            "Discover",
            size="xs",
            icon="search",
            hx_post=f"/admin/devices/{device.id}/discover",
            hx_target="#discover-result",
            hx_swap="innerHTML",
            hx_disabled_elt="this",
        )
        if editable
        else None,
        cls="discover-card",
        flush=True,
    )


# --------------------------------------------------------------------------- list
@router("/admin/devices", methods=["get"], name="admin_devices")
async def devices_page(req: Request) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    site = await run_db(svc.repo.load_site)
    health = svc.controls.health()
    editable = can_edit(user)
    cards = []
    unhealthy = 0
    now = svc.clock.time()
    for device in site.devices:
        status = health.get(device.id, DeviceHealth(Health.UNKNOWN if device.enabled else Health.DISABLED))
        shown = health_presentation(status.status)
        if status.status in (Health.OFFLINE, Health.ERROR, Health.DEGRADED):
            unhealthy += 1
        name, _text, _icon = DRIVER_INFO.get(device.driver, (device.driver, "", "server"))
        icon = device_icon(device, svc.devices.get(device.id))  # the dashboard's icon too
        used = sum(1 for c in site.controls if device.id in c.device_ids())
        heard = (
            f"Last heard {ago_seconds(now - status.last_seen, precise=True)}"
            if status.last_seen is not None
            else "Not heard from yet"
        )
        detail = (
            status.detail
            or svc.devices.errors().get(device.id)
            or ("Disabled: not started" if not device.enabled else heard)
        )
        cards.append(
            A(
                Div(
                    Span(Icon(icon), cls="device-icon", aria_hidden="true"),
                    Div(
                        Span(device.name, cls="device-name"),
                        Span(device.driver, " · ", Span(_address(svc, device), cls="mono"), cls="device-sub"),
                        cls="device-ident",
                    ),
                    HealthPill(status.status),
                    cls="device-top",
                ),
                P(Icon(shown.icon), Span(detail, title=detail), cls=f"device-detail tone-{shown.tone}"),
                Div(
                    Span(Icon("panels-top-left"), device.group, cls="tag")
                    if device.group
                    else Span("No status chip", cls="muted"),
                    Span(plural(used, "control"), cls="muted"),
                    Span(name, cls="muted device-kind", title=name),
                    cls="device-meta",
                ),
                href=f"/admin/devices/{device.id}",
                cls="device-card" + ("" if device.enabled else " is-disabled"),
                data_status=status.status.value,
            )
        )
    notices: list[Any] = []
    deleted = req.query_params.get("deleted", "")
    if deleted and _valid_id(deleted):
        notices.append(Notice(f"Device “{deleted}” was deleted.", tone="ok"))
    if not editable:
        notices.append(ReadOnlyNote())
    body = (
        Div(*cards, cls="device-grid")
        if cards
        else Card(
            EmptyState(
                "No devices yet",
                text="Add a console, lighting desk or simulator to start binding controls.",
                icon="server",
                actions=Btn(
                    "New device", variant="primary", size="sm", icon="plus", href="/admin/devices/new"
                )
                if editable
                else None,
            )
        )
    )
    summary = f"{plural(len(site.devices), 'device')} · " + (
        f"{unhealthy} need{'s' if unhealthy == 1 else ''} attention"
        if unhealthy
        else "all healthy"
        if site.devices
        else "none yet"
    )
    return await config_page(
        req,
        user,
        "Devices",
        *notices,
        body,
        active="devices",
        summary=summary,
        actions=Btn("New device", variant="primary", icon="plus", href="/admin/devices/new")
        if editable
        else None,
    )


# --------------------------------------------------------------------------- form
def _form(
    svc: Any,
    site: SiteConfig,
    values: DeviceValues,
    *,
    url: str,
    editable: bool,
    creating: bool,
    errors: dict[str, str] | None = None,
    blocked: Sequence[Any] = (),
    secret_found: bool | None = None,
    dirty: bool = False,
) -> Any:
    return DeviceForm(
        values,
        _specs(svc, values.driver),
        kinds=_driver_order(svc.devices.registry.kinds()),
        others=[d for d in site.devices if d.id != values.id],
        groups=_groups(site),
        url=url,
        editable=editable,
        creating=creating,
        errors=errors,
        blocked=blocked,
        secret_found=secret_found,
        dirty=dirty,
    )


async def _save(req: Request, user: Any, *, device_id: str | None) -> Any:
    svc = services(req)
    creating = device_id is None
    url = "/admin/devices/new" if creating else f"/admin/devices/{device_id}"
    site = await run_db(svc.repo.load_site)
    existing = site.device(device_id) if device_id else None
    if not creating and existing is None:
        return not_found(req, user, what="device")
    form = await req.form()
    values = values_from_form(form, fixed_id=device_id)
    secret_message = scrub(values)  # nothing that may be a password is ever rendered back
    kinds = svc.devices.registry.kinds()
    if text_field(form, "op", max_len=20):
        if values.driver not in kinds:
            values.driver = existing.driver if existing else "sim"
        errors = {"secret": secret_message} if secret_message else None
        return _form(svc, site, values, url=url, editable=True, creating=creating, errors=errors, dirty=True)
    errors: dict[str, str] = {}
    if creating:
        if not DEVICE_ID_RE.fullmatch(values.id):
            errors["id"] = "Lowercase letters, digits, - and _ (start with a letter or digit)"
        elif values.id in RESERVED_IDS:
            errors["id"] = f"“{values.id}” is reserved; pick another"
        elif site.device(values.id) is not None:
            errors["id"] = "Another device already uses this id"
    if not values.name:
        errors["name"] = "Enter a name"
    elif len(values.name) > 80:
        errors["name"] = "At most 80 characters"
    if len(values.group) > 80:
        errors["group"] = "At most 80 characters"
    if values.driver not in kinds:
        errors["driver"] = "Pick a driver"
    if secret_message:
        errors["secret"] = secret_message
    model = _model(svc, values.driver)
    config: dict[str, Any] | None = None
    if model is not None:
        raw = values_from_form(form, fixed_id=device_id).config  # unscrubbed: the model judges URLs
        config, config_errors = parse_config(model, _specs(svc, values.driver), raw)
        errors.update(config_errors)
    device: Device | None = None
    if not errors and config is not None:
        try:
            device = Device(
                id=values.id,
                name=values.name,
                driver=values.driver,
                enabled=values.enabled,
                group=values.group or None,
                config=config,
                secret=values.secret or None,
            )
        except ValidationError as exc:
            for err in exc.errors(include_url=False, include_input=False):
                key = str(err["loc"][0]) if err["loc"] else "__all__"
                errors.setdefault(
                    key if key in ("id", "name", "group", "secret") else "__all__",
                    str(err["msg"]).removeprefix("Value error, "),
                )
    if device is None:
        return (
            _form(svc, site, values, url=url, editable=True, creating=creating, errors=errors, dirty=True),
            toast_trigger("Not saved: check the highlighted fields", "error"),
        )
    devices = (
        [*site.devices, device] if creating else [device if d.id == device.id else d for d in site.devices]
    )
    try:
        candidate = SiteConfig.model_validate(
            {**site.model_dump(mode="json"), "devices": [d.model_dump(mode="json") for d in devices]}
        )
    except ValidationError as exc:
        errors["__all__"] = str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
        return _form(svc, site, values, url=url, editable=True, creating=creating, errors=errors, dirty=True)
    running = svc.devices.drivers()
    others = {k: v for k, v in running.items() if k != device.id}
    registry = svc.devices.registry
    before = await run_db(validate_site, site, registry=registry, secrets=svc.secrets, built=running)
    after = await run_db(validate_site, candidate, registry=registry, secrets=svc.secrets, built=others)
    new_errors = report_signature(after.errors) - report_signature(before.errors)
    if new_errors and text_field(form, "force", max_len=4) != "1":
        blocked = dedupe_issues(i for i in after.errors if (i.code, i.message) in new_errors)
        found = await run_db(_secret_found, svc, values.secret)
        return (
            _form(
                svc,
                site,
                values,
                url=url,
                editable=True,
                creating=creating,
                blocked=blocked,
                secret_found=found,
                dirty=True,
            ),
            toast_trigger(f"Not saved: {plural(len(blocked), 'new problem')}", "error"),
        )
    restarts = existing is None or (existing.driver, existing.enabled, existing.config, existing.secret) != (
        device.driver,
        device.enabled,
        device.config,
        device.secret,
    )
    try:
        await run_db(svc.repo.upsert_device, device)
    except ConflictError as exc:
        errors["__all__"] = str(exc)
        return _form(svc, site, values, url=url, editable=True, creating=creating, errors=errors, dirty=True)
    await commit(
        req,
        user,
        action="device_changed",
        target=target_device(device.id),
        detail={
            "op": "create" if creating else "update",
            "driver": device.driver,
            "enabled": device.enabled,
            "forced": bool(new_errors),
        },
    )
    chips_before = (existing.group, existing.enabled) if existing is not None else (None, False)
    if (device.group, device.enabled) != chips_before and (device.group or chips_before[0]):
        svc.hub.publish_reload()  # kiosk headers show one status chip per device group
    if creating:
        return redirect(req, f"/admin/devices/{device.id}?created=1")
    fresh_site = await run_db(svc.repo.load_site)
    found = await run_db(_secret_found, svc, device.secret or "")
    message = "Device saved · driver restarted" if restarts else "Device saved"
    return (
        _form(
            svc,
            fresh_site,
            values_from_device(device),
            url=url,
            editable=True,
            creating=False,
            secret_found=found,
        ),
        HealthCard(svc, device, editable=True, oob=True),
        toast_trigger(message, "success"),
    )


@router("/admin/devices/new", methods=["get"], name="admin_device_new")
async def device_new_page(req: Request) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not can_edit(user):
        return await forbidden_page(
            req, user, "New device", active="devices", back=("Back to devices", "/admin/devices")
        )
    svc = services(req)
    site = await run_db(svc.repo.load_site)
    kinds = svc.devices.registry.kinds()
    driver = req.query_params.get("driver", "")
    values = DeviceValues(driver=driver if driver in kinds else ("sim" if "sim" in kinds else kinds[0]))
    form = _form(svc, site, values, url="/admin/devices/new", editable=True, creating=True)
    return await config_page(
        req,
        user,
        "New device",
        Div(form, cls="cfg-main-wide"),
        active="devices",
        summary="A connection to a console, lighting desk or simulator.",
        crumbs=(("Operate", None), ("Devices", "/admin/devices"), ("New device", None)),
    )


@router("/admin/devices/new", methods=["post"], name="admin_device_create")
async def device_create(req: Request) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    return await _save(req, user, device_id=None)


@router("/admin/devices/{device_id}", methods=["get"], name="admin_device")
async def device_page(req: Request, device_id: str) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(device_id):
        return not_found(req, user, what="device")
    svc = services(req)
    site = await run_db(svc.repo.load_site)
    device = site.device(device_id)
    if device is None:
        return not_found(req, user, what="device")
    editable = can_edit(user)
    refs = _references(site, device_id)
    found = await run_db(_secret_found, svc, device.secret or "") if editable else None
    form = _form(
        svc,
        site,
        values_from_device(device),
        url=f"/admin/devices/{device_id}",
        editable=editable,
        creating=False,
        secret_found=found,
    )
    simulation = simulation_of(svc.devices.get(device_id))
    notices: list[Any] = []
    if req.query_params.get("created"):
        notices.append(Notice("Device created. Bind controls to it in Controls.", tone="ok"))
    if not editable:
        notices.append(ReadOnlyNote())
    side = [
        HealthCard(svc, device, editable=editable),
        SimCard(simulation, device, editable=editable) if simulation is not None else "",
        _used_card(refs),
        _danger_card(device, refs) if editable else "",
    ]
    name, _text, _icon = DRIVER_INFO.get(device.driver, (device.driver, "", ""))
    return await config_page(
        req,
        user,
        device.name,
        *notices,
        Div(
            Div(form, cls="cfg-col"),
            Div(*side, cls="cfg-col cfg-side"),
            cls="cfg-grid cfg-grid-editor",
        ),
        _discover_card(device, editable=editable),
        active="devices",
        summary=f"{device.id} · {name} · {_address(svc, device)}",
        crumbs=(("Operate", None), ("Devices", "/admin/devices"), (device.name, None)),
    )


@router("/admin/devices/{device_id}", methods=["post"], name="admin_device_save")
async def device_save(req: Request, device_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(device_id):
        return not_found(req, user, what="device")
    return await _save(req, user, device_id=device_id)


# --------------------------------------------------------------------------- actions
def _audit(req: Request, user: UserSession, device_id: str, detail: dict[str, Any]) -> None:
    audit_user_action(
        services(req), req, user, "device_changed", target=target_device(device_id), detail=detail
    )


@router("/admin/devices/{device_id}/apply", methods=["post"], name="admin_device_apply")
async def device_apply(req: Request, device_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(device_id):
        return not_found(req, user, what="device")
    svc = services(req)
    try:
        health = await svc.controls.restart_device(device_id)
    except KeyError:
        return not_found(req, user, what="device")
    _audit(req, user, device_id, {"op": "restart", "health": health.status.value})
    device = svc.controls.site.device(device_id) or await run_db(svc.repo.get_device, device_id)
    if device is None:
        return not_found(req, user, what="device")
    word = health_presentation(health.status).word
    return HealthCard(svc, device, editable=True), toast_trigger(f"Driver restarted · {word}", "success")


@router("/admin/devices/{device_id}/discover", methods=["post"], name="admin_device_discover")
async def device_discover(req: Request, device_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(device_id):
        return not_found(req, user, what="device")
    svc = services(req)
    try:
        points = await discover_points(svc, device_id, fresh=True)
    except DiscoveryError as exc:
        return Div(Notice(str(exc), tone="warn"), cls="discover-pad")
    if not points:
        return Div(P("The device reported no points.", cls="hint"), cls="discover-pad")
    rows = [
        [
            Div(
                Code(*breakable(p.address), cls="cell-code"),
                Button(
                    Icon("copy"),
                    type="button",
                    cls="icon-btn copy-btn",
                    data_copy=p.address,
                    aria_label=f"Copy {p.address}",
                    title="Copy",
                ),
                cls="addr-cell",
            ),
            Span(p.kind.value, cls=f"kind-chip kind-{p.kind.value}"),
            Span(p.label, cls="cell-main-light"),
            Span(p.group or "—", cls="muted"),
            Span(p.detail, cls="muted"),
        ]
        for p in points
    ]
    return DataTable(
        ["Address", "Kind", "Name", "Group", "Detail"],
        rows,
        caption="Discovered points",
        caption_hidden=True,
        compact=True,
        cls="discover-table",
    )


@router("/admin/devices/{device_id}/points", methods=["get"], name="admin_device_points")
async def device_points(req: Request, device_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(device_id):
        return not_found(req, user, what="device")
    try:
        kind = AddressKind(req.query_params.get("kind", ""))
    except ValueError:
        return not_found(req, user, what="device")
    svc = services(req)
    list_id = f"dl-{dom_id(device_id)}-{kind.value}"
    try:
        points = await discover_points(svc, device_id)
    except DiscoveryError as exc:
        return Datalist(id=list_id, data_error=str(exc))
    return Datalist(
        *(
            Option(value=p.address, label=f"{p.label} · {p.group}" if p.group else p.label)
            for p in points
            if p.kind is kind
        ),
        id=list_id,
    )


@router("/admin/devices/{device_id}/address-hint", methods=["get"], name="admin_device_address_hint")
async def device_address_hint(req: Request, device_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    field = req.query_params.get("field", "")
    if not _valid_id(device_id) or not _FIELD_RE.fullmatch(field):
        return not_found(req, user, what="device")
    try:
        kind = AddressKind(req.query_params.get("kind", ""))
    except ValueError:
        return not_found(req, user, what="device")
    svc = services(req)
    device = svc.controls.site.device(device_id)
    address = (req.query_params.get(field) or "").strip()[:256]
    text = address_hint_text(
        device.driver if device else None,
        kind,
        address,
        svc.devices.get(device_id),
        registry=svc.devices.registry,
    )
    return P(text, id=f"{field}-hint", cls="hint addr-hint")


def _truthy(text: str) -> bool | None:
    word = text.strip().lower()
    if word in ("on", "true", "1", "yes", "muted", "active"):
        return True
    if word in ("off", "false", "0", "no", "unmuted", "inactive"):
        return False
    return None


def _sim_params(form: Any, action: str, driver: Simulation) -> tuple[str, dict[str, Any]] | str:
    """``(action, params)`` for ``ControlService.simulate`` from the form, or a message for bad input.

    ``switch`` is the dashboard's Online switch (a checkbox: ``online`` present or not)."""
    if action == "switch":
        return ("online" if form.get("online") in ("on", "true", "1") else "offline"), {}
    if action == "tune":
        try:
            latency = int(text_field(form, "latency_ms", max_len=8) or 0)
            drop = float(text_field(form, "drop_pct", max_len=8) or 0) / 100.0
        except ValueError:
            return f"Latency 0–{MAX_SIM_LATENCY_MS} ms, drop rate 0–100 %"
        return action, {"latency_ms": latency, "drop_rate": drop}
    if action == "inject":
        point = text_field(form, "point", max_len=128)
        if not point:
            return action, {}  # a random change (the dashboard's Inject button)
        point_kind = driver.watched.get(point)
        raw = text_field(form, "value", max_len=16)
        value: Any = None
        if point_kind is AddressKind.LEVEL:
            try:
                value = max(0.0, min(100.0, float(raw.replace(",", ".")))) / 100.0
            except ValueError:
                value = None
        elif point_kind is not None:
            value = _truthy(raw)
        return action, {"point": point, "value": value}
    return action, {}


@router("/admin/devices/{device_id}/simulate", methods=["post"], name="admin_device_simulate")
async def device_simulate(req: Request, device_id: str) -> Any:
    """The one *Simulate* route (Admin → Devices card and the dashboard's device cards).

    ``action``: ``online`` / ``offline`` / ``switch`` / ``tune`` / ``inject`` (see
    ``core.simulate``). ``view=toast`` (the dashboard) answers with a toast only; otherwise the Devices
    page's Simulate card is swapped in."""
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    form = await req.form()
    toast_only = text_field(form, "view", max_len=8) == "toast"
    svc = services(req)
    driver = svc.devices.get(device_id) if _valid_id(device_id) else None
    device = svc.controls.site.device(device_id) if driver is not None else None
    simulation = simulation_of(driver)
    if simulation is None or device is None:
        if toast_only:
            message = "Only simulated devices can be simulated." if device is not None else "Unknown device."
            return Response(status_code=404, headers=toast_headers(message, "error"))
        return not_found(req, user, what="device")
    action = text_field(form, "action", max_len=16)
    if action not in (*SIM_ACTIONS, "switch"):
        return not_found(req, user, what="device")
    parsed = _sim_params(form, action, simulation)
    if isinstance(parsed, str):
        result = SimulateResult(False, parsed, "error")
    else:
        result = svc.controls.simulate(device_id, parsed[0], **parsed[1]) or SimulateResult(
            False, "Only simulated devices can be simulated.", "error"
        )
    if result.ok:
        audit_user_action(
            svc, req, user, "device_simulated", target=target_device(device_id), detail=result.detail
        )
    if toast_only:
        return Response(status_code=200, headers=toast_headers(result.message, result.kind))
    return SimCard(simulation, device, editable=True), toast_trigger(result.message, result.kind)


@router("/admin/devices/{device_id}/delete", methods=["post"], name="admin_device_delete")
async def device_delete(req: Request, device_id: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not _valid_id(device_id):
        return not_found(req, user, what="device")
    svc = services(req)
    site = await run_db(svc.repo.load_site)
    device = site.device(device_id)
    if device is None:
        return not_found(req, user, what="device")
    refs = _references(site, device_id)
    if refs:
        where = "; ".join(text for _w, text, _h in refs[:3]) + (" …" if len(refs) > 3 else "")
        message = f"Not deleted: still used by {where}"
        return Response(
            message, status_code=409, media_type="text/plain", headers=toast_headers(message, "error")
        )
    try:
        await run_db(svc.repo.delete_device, device_id)
    except ConflictError as exc:
        message = f"Not deleted: {exc}"
        return Response(
            message, status_code=409, media_type="text/plain", headers=toast_headers(message, "error")
        )
    await commit(
        req,
        user,
        action="device_changed",
        target=target_device(device_id),
        detail={"op": "delete", "driver": device.driver},
    )
    if device.group:
        svc.hub.publish_reload()  # its status chip goes away
    return redirect(req, f"/admin/devices?deleted={device_id}")
