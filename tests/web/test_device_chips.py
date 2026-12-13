"""Kiosk header chips for send-only / feedback-only devices (Wave 4 F10)."""

from __future__ import annotations

import re
from html import unescape
from pathlib import Path

import pytest

from automation_server.core.model import Binding, BindingRole, Control, ControlKind, SiteConfig
from automation_server.db.seed import load_seed_file
from automation_server.drivers.base import DeviceHealth, Health
from automation_server.web.components.controls import (
    command_peers,
    device_chips,
    feedback_only_devices,
    feedback_only_ids,
)
from automation_server.web.components.layout import KioskChip
from automation_server.web.pages.advanced import FEEDBACK_OFFLINE_WARNING, _warnings, device_warning

SITE_SEED = Path(__file__).resolve().parents[2] / "examples" / "sample-site" / "seed.toml"


def _lights(health: dict[str, Health]) -> object:
    site = load_seed_file(SITE_SEED)
    chips = {c.label: c for c in device_chips(site, {k: DeviceHealth(v) for k, v in health.items()})}
    return chips["Lights"]


def test_the_web_read_back_is_feedback_only() -> None:
    site = load_seed_file(SITE_SEED)
    lights = [d for d in site.devices if d.group == "Lights"]
    assert feedback_only_devices(site, lights) == ("qlc_ws",)


@pytest.mark.parametrize(
    ("health", "chip"),
    [
        # read-back down: commands still go out over OSC (qlc_osc caps the sibling at DEGRADED)
        ({"qlc_osc": Health.DEGRADED, "qlc_ws": Health.OFFLINE}, Health.DEGRADED),
        ({"qlc_osc": Health.DEGRADED, "qlc_ws": Health.ERROR}, Health.DEGRADED),
        # OSC-only mode: qlc_ws switched off, qlc_osc says "no feedback"
        ({"qlc_osc": Health.DEGRADED, "qlc_ws": Health.DISABLED}, Health.DEGRADED),
        ({"qlc_osc": Health.ONLINE, "qlc_ws": Health.ONLINE}, Health.ONLINE),
        # the command path itself down is still "Offline"
        ({"qlc_osc": Health.OFFLINE, "qlc_ws": Health.ONLINE}, Health.OFFLINE),
    ],
)
def test_lights_chip_follows_the_command_path(health: dict[str, Health], chip: Health) -> None:
    lights = _lights(health)
    assert lights.status is chip  # type: ignore[attr-defined]


def test_chip_markup_tells_panel_js_which_devices_are_capped() -> None:
    from fasthtml.common import to_xml

    html = to_xml(KioskChip(_lights({"qlc_osc": Health.DEGRADED, "qlc_ws": Health.OFFLINE})))  # type: ignore[arg-type]
    assert 'data-devices="qlc_osc qlc_ws"' in html and 'data-capped="qlc_ws"' in html
    assert 'data-status="degraded"' in html and "Offline" not in html


def test_osc_only_warning_says_limited_not_connecting() -> None:
    assert device_warning("QLC+ lighting (OSC commands)", Health.DEGRADED) == (
        "QLC+ lighting (OSC commands): limited — changes may not be confirmed"
    )


def test_offline_read_back_warning_says_commands_still_go_out() -> None:
    """F10 (#5): only the read-back being down must not read as if the lighting were unreachable."""
    name = "QLC+ lighting (web API read-back)"
    assert device_warning(name, Health.OFFLINE, commands_go_out=True) == (
        f"{name} is offline — commands still go out, but the state shown can't be confirmed"
    )
    assert device_warning(name, Health.OFFLINE) == f"{name} is offline"  # a command device: unchanged
    assert device_warning(name, Health.ERROR, commands_go_out=True) == f"{name} needs attention"
    assert device_warning(name, Health.ONLINE, commands_go_out=True) is None


def _warning_texts(site: SiteConfig, health: dict[str, Health]) -> dict[str, str]:
    from fasthtml.common import to_xml

    ids = [d.id for d in site.devices]
    html = unescape(to_xml(_warnings(site, ids, {k: DeviceHealth(v) for k, v in health.items()})))
    return {
        d.id: text
        for d in site.devices
        if (text := next((t for t in _WARNING_TEXT.findall(html) if t.startswith(d.name)), None))
    }


_WARNING_TEXT = re.compile(r'class="adv-warning"[^>]*>.*?<span>([^<]*)</span>', re.S)


def _read_back_warning(site: SiteConfig, qlc_osc: Health) -> str:
    return _warning_texts(site, {"qlc_osc": qlc_osc, "qlc_ws": Health.OFFLINE, "x32": Health.ONLINE})[
        "qlc_ws"
    ]


def test_the_seed_read_back_has_the_osc_device_as_its_command_peer() -> None:
    site = load_seed_file(SITE_SEED)
    ids = [d.id for d in site.devices]
    assert feedback_only_ids(site, ids) == {"qlc_ws"}
    assert command_peers(site, ids) == {"qlc_ws": ("qlc_osc",)}


def test_seed_read_back_offline_while_osc_takes_commands() -> None:
    """The seed's normal failure: QLC+'s web API down, qlc_osc borrows it as DEGRADED."""
    site = load_seed_file(SITE_SEED)
    qlc_ws = site.device("qlc_ws")
    assert qlc_ws is not None
    for status in (Health.DEGRADED, Health.ONLINE, Health.UNKNOWN):
        assert _read_back_warning(site, status) == FEEDBACK_OFFLINE_WARNING.format(name=qlc_ws.name)
    texts = _warning_texts(
        site, {"qlc_osc": Health.DEGRADED, "qlc_ws": Health.OFFLINE, "x32": Health.OFFLINE}
    )
    assert texts["x32"] == "X32 gym console is offline"  # a command device: plain wording


@pytest.mark.parametrize("qlc_osc", [Health.OFFLINE, Health.ERROR, Health.DISABLED])
def test_read_back_offline_with_its_command_peer_down_is_plainly_offline(qlc_osc: Health) -> None:
    """F10 review: "commands still go out" was claimed while the OSC device itself was down."""
    site = load_seed_file(SITE_SEED)
    assert _read_back_warning(site, qlc_osc) == "QLC+ lighting (web API read-back) is offline"


def test_read_back_offline_with_its_command_peer_disabled_in_config() -> None:
    """``Device.enabled = false`` counts even when the health map has not caught up yet."""
    site = load_seed_file(SITE_SEED)
    devices = tuple(d.model_copy(update={"enabled": False}) if d.id == "qlc_osc" else d for d in site.devices)
    site = site.model_copy(update={"devices": devices})
    assert _read_back_warning(site, Health.UNKNOWN) == "QLC+ lighting (web API read-back) is offline"


def test_a_borrowed_device_that_takes_commands_gets_the_plain_wording() -> None:
    """F10 review: a ``health_from`` source is capped on the chip, but when it also receives commands
    (a ``both`` binding) it is no read-back-only device and never says "commands still go out"."""
    site = load_seed_file(SITE_SEED)
    extra = Control(
        id="gym.haze",
        kind=ControlKind.LEVEL,
        label="Haze",
        bindings=(Binding(device="qlc_ws", address="widget:7", role=BindingRole.BOTH),),
    )
    site = site.model_copy(update={"controls": (*site.controls, extra)})
    ids = [d.id for d in site.devices]
    assert "qlc_ws" in next(c for c in device_chips(site, {}, ids) if c.label == "Lights").capped  # unchanged
    assert feedback_only_ids(site, ids) == frozenset()
    assert command_peers(site, ids) == {}
    assert _read_back_warning(site, Health.DEGRADED) == "QLC+ lighting (web API read-back) is offline"


def test_one_health_ranking() -> None:
    """Wave 4 F60: the severity order was defined five times (with DISABLED and ONLINE swapped in two of
    them). ``Health.severity`` is the one ranking; panel.js's fallback must match it."""
    import json
    import re

    from automation_server.web.components.controls import worst_health

    rank = {h.value: h.severity for h in Health}
    assert sorted(rank, key=rank.__getitem__) == [
        "disabled",
        "online",
        "unknown",
        "degraded",
        "offline",
        "error",
    ]
    js = (Path(__file__).resolve().parents[2] / "src/automation_server/static/js/panel.js").read_text()
    found = re.search(r"export const HEALTH_RANK = Object\.freeze\((\{[^}]*\})\)", js)
    assert found is not None
    as_json = re.sub(r"(\w+):", r'"\1":', found.group(1))
    assert json.loads(as_json) == rank
    assert worst_health([Health.ONLINE, Health.DISABLED]) is Health.ONLINE
