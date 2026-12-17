"""The Dashboard's Live controls card: scene pickers with Re-send, sliders, mute buttons."""

from __future__ import annotations

from typing import Any, Final

from fasthtml.common import H2, A, Button, Div, Header, P, Section, Span

from automation_server.core.model import ConfirmMode, Control, ControlKind
from automation_server.core.state import ControlState, Status
from automation_server.services import Services
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn
from automation_server.web.components.slider import MuteButton, Readout, Slider
from automation_server.web.pages.admin._dashboard.common import mute_pairs

# =========================================================================== live controls
UNKNOWN_LEVEL_NOTE: Final = "No value yet · click the track to set it"


def _note(control: Control, state: ControlState | None, broken: str | None) -> tuple[str, str]:
    """``(text, tone)`` of a control's status line ("" when nothing needs saying)."""
    if broken:
        return "Needs setup", "warn"
    if state is None:
        return "", ""
    if not state.available:
        return "Device offline", "warn"
    if control.kind is ControlKind.LEVEL and state.value is None:
        return UNKNOWN_LEVEL_NOTE, "muted"
    if state.status is Status.ERROR:
        return state.error or "Not confirmed by the device", "warn"
    if state.error:  # sent, but not completely (a look that could not be stopped, a missed device)
        return state.error, "warn"
    if state.status is Status.ASSUMED:
        return "Assumed · no read-back", "muted"
    return "", ""


def _note_el(control: Control, state: ControlState | None, broken: str | None) -> Any:
    text, tone = _note(control, state, broken)
    return P(text, cls=f"lc-note is-{tone}" if tone else "lc-note", title=broken or None)


def scene_resend_disabled(state: ControlState | None, *, usable: bool, reapply: bool) -> bool:
    """True when a scene group's Re-send on the dashboard is disabled (mirrors ``resendDisabled`` in
    admin.js; the panel's advanced page has its own rule): not usable, nothing to re-send yet, or a
    confirmed scene, which is never re-pulsed (a toggle would turn it off) unless its drivers re-apply a
    look harmlessly (``reapply``)."""
    return (
        not usable
        or state is None
        or state.value is None
        or (state.status is Status.CONFIRMED and not reapply)
    )


def _resend_button(control: Control, *, disabled: bool) -> Any:
    return Button(
        Icon("refresh-cw"),
        Span("Re-send"),
        type="button",
        cls="mute-btn mute-btn-sm lc-resend",
        hx_post=f"/admin/live/{control.id}/resend",
        hx_swap="none",
        hx_disabled_elt="this",
        title="Send the last value to the device again",
        disabled=disabled,
    )


def _scene_item(
    control: Control,
    state: ControlState | None,
    broken: str | None,
    can_operate: bool,
    *,
    reapply: bool = False,
) -> Any:
    value = state.value if state is not None else None
    pending = state is not None and state.status is Status.PENDING
    assumed = state is not None and state.status is Status.ASSUMED
    disabled = not can_operate or bool(broken) or (state is not None and not state.available)
    buttons = []
    for option in control.options:
        active = value == option.key
        classes = ["seg-btn"]
        if active and pending:
            classes.append("is-pending")
        if active and assumed:
            classes.append("is-assumed")
        hold = option.confirm is ConfirmMode.HOLD  # the wall panel asks for a hold: confirm here
        buttons.append(
            Button(
                Icon("check", cls="icon seg-check"),
                Span(option.label),
                type="button",
                cls=" ".join(classes),
                data_option=option.key,
                data_confirm=f"Send “{option.label}” to {control.label} now?" if hold else None,
                data_confirm_title=f"{control.label}: {option.label}" if hold else None,
                data_confirm_ok=option.label if hold else None,
                aria_pressed="true" if active else "false",
                disabled=disabled,
            )
        )
    resend = Button(
        Icon("refresh-cw"),
        Span(f"Re-send {control.label}", cls="sr-only"),
        type="button",
        cls="icon-btn lc-resend lc-resend-icon",
        hx_post=f"/admin/live/{control.id}/resend",
        hx_swap="none",
        hx_disabled_elt="this",
        title="Re-send the active scene to the device (only while it is not confirmed)"
        if not reapply
        else "Re-send the active scene to the device (starts it again and stops every other look)",
        disabled=scene_resend_disabled(state, usable=not disabled, reapply=reapply),
    )
    return Div(
        Div(
            Span(control.label, cls="lc-name"),
            Span(Span(control.id, cls="lc-code mono"), resend, cls="lc-lab-tools"),
            cls="lc-lab",
        ),
        Div(
            Div(*buttons, cls="seg seg-accent lc-seg", role="group", aria_label=f"{control.label} scene"),
            cls="lc-row",
        ),
        _note_el(control, state, broken),
        cls="lc-item lc-scene",
        data_control=control.id,
        data_kind=control.kind.value,
        data_broken="true" if broken else None,
        data_reapply="true" if reapply else None,
        data_status=state.status.value if state is not None else "unknown",
    )


def _level_item(
    control: Control,
    state: ControlState | None,
    broken: str | None,
    can_operate: bool,
    *,
    index: int,
    mute: Control | None,
    mute_state: ControlState | None,
    mute_broken: str | None,
) -> Any:
    value = state.value if state is not None and isinstance(state.value, float) else None
    muted = mute_state is not None and mute_state.value is True
    disabled = not can_operate or bool(broken) or (state is not None and not state.available)
    readout_id = f"lc-ro-{index}"
    cap = control.params.hard_max if control.params.hard_max < 1.0 else None
    if mute is not None:
        mute_disabled = (
            not can_operate or bool(mute_broken) or (mute_state is not None and not mute_state.available)
        )
        side: Any = MuteButton(
            muted=muted, target=control.label, control=mute.id, size="compact", disabled=mute_disabled
        )
    else:
        side = _resend_button(control, disabled=disabled or value is None)  # nothing to re-send yet
    return Div(
        Div(
            Span(control.label, cls="lc-name"),
            Readout(value, control.params.display, id=readout_id, size="sm", muted=muted),
            cls="lc-lab",
        ),
        Div(
            Slider(
                label=control.label,
                value=value,
                display=control.params.display,
                orientation="horizontal",
                cap=cap,
                step=control.params.step,
                control=control.id,
                readout_id=readout_id,
                muted=muted,
                disabled=disabled,
            ),
            side,
            cls="lc-row",
        ),
        _note_el(control, state, broken),
        cls="lc-item lc-level is-muted" if muted else "lc-item lc-level",
        data_control=control.id,
        data_kind=control.kind.value,
        data_broken="true" if broken else None,
        data_mute_control=mute.id if mute is not None else None,
        data_status=state.status.value if state is not None else "unknown",
    )


def _mute_item(control: Control, state: ControlState | None, broken: str | None, can_operate: bool) -> Any:
    muted = state is not None and state.value is True
    disabled = not can_operate or bool(broken) or (state is not None and not state.available)
    return Div(
        Div(Span(control.label, cls="lc-name"), Span(control.id, cls="lc-code mono"), cls="lc-lab"),
        Div(
            MuteButton(
                muted=muted, target=control.label, control=control.id, size="compact", disabled=disabled
            ),
            cls="lc-row",
        ),
        _note_el(control, state, broken),
        cls="lc-item lc-mute",
        data_control=control.id,
        data_kind=control.kind.value,
        data_broken="true" if broken else None,
        data_status=state.status.value if state is not None else "unknown",
    )


def live_controls_card(svc: Services, *, can_operate: bool, can_edit: bool = False, oob: bool = False) -> Any:
    site = svc.controls.site
    states = svc.controls.snapshot()
    broken = svc.controls.broken()
    pairs = mute_pairs(site)
    paired_mutes = set(pairs.values())
    reapply = svc.controls.reapply_controls()
    controls = site.controls_by_id()
    top: list[Any] = []
    channels: list[Any] = []
    for index, control in enumerate(site.controls):
        state = states.get(control.id)
        why = broken.get(control.id)
        if control.kind is ControlKind.SCENE_GROUP:
            top.append(_scene_item(control, state, why, can_operate, reapply=control.id in reapply))
        elif control.kind is ControlKind.LEVEL:
            mute_id = pairs.get(control.id)
            mute = controls.get(mute_id) if mute_id else None
            item = _level_item(
                control,
                state,
                why,
                can_operate,
                index=index,
                mute=mute,
                mute_state=states.get(mute.id) if mute else None,
                mute_broken=broken.get(mute.id) if mute else None,
            )
            (channels if mute is not None else top).append(item)
        elif control.id not in paired_mutes:
            top.append(_mute_item(control, state, why, can_operate))
    if not top and not channels:
        body: Any = Div(
            P("No controls are configured yet.", cls="empty-title"),
            P(
                "Add them under Operate → ",
                A("Devices", href="/admin/devices"),
                " and ",
                A("Controls", href="/admin/controls"),
                ".",
                cls="empty-text",
            ),
            cls="empty",
        )
    else:
        body = Div(
            Div(*top, cls="lc-grid lc-top") if top else "",
            Div(*channels, cls="lc-grid lc-channels") if channels else "",
            cls="lc",
            data_can_operate="true" if can_operate else "false",
        )
    sub = "Applied immediately · audited" if can_operate else "View only"
    return Section(
        Header(
            H2("Live controls", id="dash-live-title"),
            Span(sub, cls="card-sub"),
            Div(
                Btn("Edit", variant="ghost", size="xs", icon="sliders-horizontal", href="/admin/controls"),
                cls="card-actions",
            )
            if can_edit
            else "",
            cls="card-head",
        ),
        body,
        id="dash-live",
        cls="card dash-live",
        aria_labelledby="dash-live-title",
        hx_get="/admin/dashboard/live",
        hx_trigger="dash:resync from:body",
        hx_swap="outerHTML",
        hx_swap_oob="true" if oob else None,
    )
