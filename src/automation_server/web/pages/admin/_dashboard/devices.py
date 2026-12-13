"""The Dashboard's device health cards (``admin.dashboard``; architecture §11.5)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from fasthtml.common import H2, Article, Div, I, P, Span

from automation_server.core.model import Device
from automation_server.drivers.base import DeviceHealth, Health, simulation_of
from automation_server.live.admin_ws import HEALTH_SLOT_S, HEALTH_SLOTS, health_history
from automation_server.services import Services
from automation_server.web.components.format import device_address, device_icon
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import HEALTH_PRESENTATION, Btn, HealthPill
from automation_server.web.components.toggles import Switch
from automation_server.web.pages.admin._dashboard.common import local_clock

_BAR_CLASS: Final[Mapping[Health, str]] = {
    Health.ONLINE: "ok",
    Health.DEGRADED: "warn",
    Health.OFFLINE: "bad",
    Health.ERROR: "bad",
    Health.UNKNOWN: "off",
    Health.DISABLED: "off",
}


# =========================================================================== device cards
def _bar(svc: Services, device_id: str, now: float) -> Any:
    history = health_history(svc)
    bars = history.bars(device_id, now)
    return Div(
        *(I(cls=f"is-{_BAR_CLASS[h] if h is not None else 'none'}") for h in bars),
        cls="dash-upbar",
        data_slot=str(history.slot(now)),
        title=f"Health over the last {round(HEALTH_SLOTS * HEALTH_SLOT_S / 60)} minutes "
        "(thin segments: not observed, no dashboard was open)",
        aria_hidden="true",
    )


def _device_idle_text(device: Device, health: DeviceHealth, controls: int) -> str:
    """The detail line when the driver reports no detail."""
    noun = "control" if controls == 1 else "controls"
    if health.status is Health.DISABLED:
        lead = "Disabled in the configuration"
    elif device.driver == "sim":
        lead = "Simulated device"
    elif health.last_seen:
        lead = f"Last heard {local_clock(health.last_seen)[0]}"
    elif health.status is Health.UNKNOWN:
        lead = "Waiting for first contact"
    else:
        lead = "Connected"
    return f"{lead} · {controls} {noun}"


def device_card(
    svc: Services, device: Device, health: DeviceHealth, *, now: float, can_simulate: bool, controls: int
) -> Any:
    status = health.status
    idle = _device_idle_text(device, health, controls)
    warn = bool(health.detail) and status not in (Health.ONLINE, Health.UNKNOWN)
    driver = svc.devices.get(device.id)
    address = device_address(device, driver)
    simulate: Any = ""
    simulation = simulation_of(driver) if can_simulate else None
    if simulation is not None:
        simulate = Div(
            Span("Simulate", cls="dash-sim-label"),
            Switch(
                "online",
                label="Online",
                checked=simulation.online,
                id=f"sim-online-{device.id}",
                hx_post=f"/admin/devices/{device.id}/simulate",
                hx_vals='{"action": "switch", "view": "toast"}',
                hx_trigger="change",
                hx_swap="none",
                data_sim_online=device.id,
            ),
            Btn(
                "Inject",
                size="xs",
                icon="zap",
                hx_post=f"/admin/devices/{device.id}/simulate",
                hx_vals='{"action": "inject", "view": "toast"}',
                hx_swap="none",
                hx_disabled_elt="this",
                title="Inject a change, as if someone used the device itself",
                aria_label="Inject a change at the device",
            ),
            cls="dash-sim",
        )
    return Article(
        Div(
            Span(Icon(device_icon(device, driver)), cls="dash-ico", aria_hidden="true"),
            HealthPill(status),
            cls="dash-hc-top",
        ),
        Div(
            H2(device.name, cls="dash-hc-name"),
            P(Span(device.driver), Span(f" · {address}") if address else "", cls="dash-hc-drv mono"),
        ),
        _bar(svc, device.id, now),
        P(
            Icon("alert-triangle", cls="icon dash-warn-icon"),
            Span(health.detail if health.detail else idle, cls="dash-detail-text"),
            cls="dash-hc-detail is-warn" if warn else "dash-hc-detail",
            data_idle=idle,
        ),
        simulate,
        cls="card dash-hc",
        data_device=device.id,
        data_status=status.value,
        aria_label=f"{device.name}: {HEALTH_PRESENTATION[status].word}",
    )
