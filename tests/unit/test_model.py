"""SiteConfig structural validation and helpers."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from automation_server.core.issues import Severity
from automation_server.core.model import (
    EVERY_LOOK,
    NO_LOOK,
    Binding,
    BindingRole,
    Control,
    ControlKind,
    ControlParams,
    Device,
    LookFilter,
    Panel,
    Placement,
    Section,
    SiteConfig,
    find_inline_secrets,
    is_valid_slug,
    looks_secret,
)


def site_data(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "devices": [{"id": "x32", "name": "Console", "driver": "x32.osc", "config": {"host": "10.0.0.1"}}],
        "controls": [
            {
                "id": "gym.volume",
                "kind": "level",
                "label": "Volume",
                "params": {"display": "x32_db"},
                "bindings": [{"device": "x32", "address": "/main/st/mix/fader"}],
            },
            {
                "id": "gym.mute",
                "kind": "mute",
                "label": "Mute",
                "bindings": [{"device": "x32", "address": "/main/st/mix/on"}],
            },
            {
                "id": "gym.lights",
                "kind": "scene_group",
                "label": "Lights",
                "options": [
                    {"key": "full", "label": "Full", "bindings": [{"device": "x32", "address": "scene:1"}]},
                    {"key": "off", "label": "Off", "bindings": [{"device": "x32", "address": "scene:2"}]},
                ],
            },
        ],
        "panels": [
            {
                "slug": "gym",
                "name": "Gym",
                "placements": [
                    {"control": "gym.lights"},
                    {"control": "gym.volume", "mute": "gym.mute", "max_level": 0.75, "position": 1},
                    {"control": "gym.volume", "section": "advanced", "max_level": 0.875},
                ],
            }
        ],
    }
    data.update(changes)
    return data


def test_valid_site_and_lookups() -> None:
    site = SiteConfig.model_validate(site_data())
    assert site.device("x32") is not None and site.device("nope") is None
    volume = site.control("gym.volume")
    assert volume is not None and volume.kind is ControlKind.LEVEL
    assert volume.params.display == "x32_db" and volume.params.hard_max == 1.0
    panel = site.panel("gym")
    assert panel is not None
    assert [p.control for p in panel.section(Section.MAIN)] == ["gym.lights", "gym.volume"]
    assert panel.placement("gym.volume", Section.ADVANCED).max_level == 0.875  # type: ignore[union-attr]
    assert panel.control_ids(Section.MAIN) == {"gym.lights", "gym.volume", "gym.mute"}
    assert site.shape_issues() == []
    lights = site.control("gym.lights")
    assert lights is not None and lights.option("full") is not None
    assert [k for k, _ in lights.iter_bindings()] == ["full", "off"]
    assert lights.device_ids() == {"x32"}


def test_models_are_frozen() -> None:
    site = SiteConfig.model_validate(site_data())
    with pytest.raises(ValidationError):
        site.devices[0].name = "Other"  # type: ignore[misc]
    renamed = site.devices[0].model_copy(update={"name": "Other"})
    assert renamed.name == "Other"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["devices"].append(dict(d["devices"][0])), "duplicate device id"),
        (lambda d: d["controls"].append(dict(d["controls"][0])), "duplicate control id"),
        (lambda d: d["panels"].append(dict(d["panels"][0])), "duplicate panel slug"),
        (lambda d: d["controls"][0]["bindings"][0].update(device="ghost"), "unknown device"),
        (lambda d: d["controls"][2]["options"][0]["bindings"][0].update(device="ghost"), "unknown device"),
        (lambda d: d["panels"][0]["placements"].append({"control": "ghost"}), "unknown control"),
        (lambda d: d["panels"][0]["placements"][1].update(mute="ghost"), "unknown control"),
        (
            lambda d: d["controls"][2]["options"].append({"key": "full", "label": "Again"}),
            "duplicate option key",
        ),
        (lambda d: d["panels"][0]["placements"].append({"control": "gym.lights"}), "duplicate placement"),
        (lambda d: d["panels"][0]["placements"][1].update(max_level=1.5), "less than or equal"),
        (lambda d: d["panels"][0].update(slug="Gym Hall"), "invalid panel slug"),
        (lambda d: d["controls"][0].update(id="Gym Volume"), "invalid control id"),
        (lambda d: d["devices"][0].update(id="X32!"), "invalid device id"),
        (lambda d: d["devices"][0].update(secret="hunter2"), "secret reference"),
        (lambda d: d["devices"][0].update(secret="file:../etc/passwd"), "secret reference"),
        (lambda d: d["devices"][0].update(secret="file:session_key"), "secret reference"),
        (lambda d: d["devices"][0].update(secret="file:pin_pepper"), "secret reference"),
        (lambda d: d["devices"][0].update(secret="file:setup_token"), "secret reference"),
        (lambda d: d["devices"][0].update(secret="env:HOME"), "secret reference"),
        (lambda d: d["devices"][0].update(config={"web_password": "x"}), "looks like a secret"),
        (lambda d: d["devices"][0].update(config={"qlcPassword": "x"}), "looks like a secret"),
        (lambda d: d["devices"][0].update(config={"auth": {"password": "x"}}), "auth.password"),
        (lambda d: d["devices"][0].update(config={"hosts": [{"api_key": "x"}]}), "looks like a secret"),
        (lambda d: d["controls"][0]["bindings"][0].update(min=0.5, max=0.5), "must differ"),
        (lambda d: d["controls"][0].update(kind="slider"), "kind"),
        (lambda d: d["controls"][0].update(surprise=True), "Extra inputs"),
    ],
)
def test_structural_errors(mutate: Any, message: str) -> None:
    data = site_data()
    mutate(data)
    with pytest.raises(ValidationError, match=message):
        SiteConfig.model_validate(data)


def test_shape_issues_degrade_instead_of_failing() -> None:
    data = site_data()
    data["controls"][0]["bindings"][0]["role"] = "feedback"  # level with no command binding
    data["controls"][2]["options"] = []  # scene group without options
    data["panels"][0]["placements"][1]["mute"] = "gym.volume"  # mute pairing to a level control
    data["panels"][0]["placements"][0]["max_level"] = 0.5  # cap on a scene group
    data["controls"][0]["params"] = {"reassert_on": ["ghost"]}  # JSON column: no foreign key
    site = SiteConfig.model_validate(data)  # still loads
    issues = {i.code: i for i in site.shape_issues()}
    assert all(i.severity is Severity.ERROR for i in issues.values())
    assert issues["no_command_binding"].control_id == "gym.volume"
    assert "gym.volume: needs at least one command binding" in issues["no_command_binding"].message
    assert issues["no_options"].control_id == "gym.lights"
    assert issues["mute_pairing_kind"].panel_slug == "gym" and issues["mute_pairing_kind"].control_id is None
    assert "paired as mute is a level" in issues["mute_pairing_kind"].message
    assert "max_level set on non-level control" in issues["max_level_kind"].message
    unknown = issues["unknown_device"]
    assert unknown.control_id == "gym.volume" and unknown.device_id == "ghost"


def test_looks_secret() -> None:
    for key in ("password", "web_password", "qlcPassword", "QLCPassword", "api-key", "apiKey", "token",
                "key", "secret_key", "privateKey", "pin"):  # fmt: skip
        assert looks_secret(key), key
    for key in ("username", "host", "port", "url", "health_from", "pulse_hold_s", "feedback_port",
                "bypass", "compass", "passive", "pins", "keyboard"):  # fmt: skip
        assert not looks_secret(key), key
    assert find_inline_secrets({"auth": {"password": "x"}, "list": [{"token": 1}]}) == [
        "auth.password",
        "list[0].token",
    ]


def test_secret_refs_and_cidrs() -> None:
    device = Device(id="qlc_ws", name="QLC", driver="qlcplus.ws", secret="file:qlc_web_password")
    assert device.secret == "file:qlc_web_password"
    env_ref = "env:AUTOMATION_SECRET_QLC_PASSWORD"
    assert Device(id="d", name="D", driver="sim", secret=env_ref).secret == env_ref
    assert Device(id="d", name="D", driver="sim", group="Sound").group == "Sound"
    panel = Panel(slug="gym", name="Gym", allowed_cidrs=("192.0.2.7/24",))
    assert panel.allowed_cidrs == ("192.0.2.0/24",)


def test_binding_roles() -> None:
    assert Binding(device="d", address="/a").sends and Binding(device="d", address="/a").reads
    assert not Binding(device="d", address="/a", role=BindingRole.COMMAND).reads
    assert not Binding(device="d", address="/a", role=BindingRole.FEEDBACK).sends


def test_placement_defaults() -> None:
    p = Placement(control="gym.volume")
    assert p.section is Section.MAIN and p.position == 0 and p.max_level is None


def test_placement_look_filter() -> None:
    """``options`` limits a scene group placement's looks; duplicates are dropped, unknown keys ignored,
    and a filter with nothing left (or an empty one) fails closed: no look shown or granted."""
    site = SiteConfig.model_validate(site_data())
    lights = site.control("gym.lights")
    assert lights is not None
    assert Placement(control="gym.lights", options=("off", "full", "off")).options == ("off", "full")
    assert Placement(control="gym.lights").option_filter(lights) == EVERY_LOOK
    only_off = Placement(control="gym.lights", options=("off", "ghost"))
    assert [o.key for o in only_off.shown_options(lights)] == ["off"]
    assert only_off.option_filter(lights) == LookFilter.only({"off"})
    both = Placement(control="gym.lights", options=("off", "full"))
    assert [o.key for o in both.shown_options(lights)] == ["full", "off"]  # the control's order
    assert both.option_filter(lights).shows_all  # every look shown = no restriction
    stale = Placement(control="gym.lights", options=("ghost",))
    assert stale.shown_options(lights) == () and stale.option_filter(lights) == NO_LOOK
    assert stale.needs_looks(lights)
    empty = Placement(control="gym.lights", options=())
    assert empty.shown_options(lights) == () and empty.option_filter(lights).fails_closed
    assert not only_off.needs_looks(lights) and not Placement(control="gym.lights").needs_looks(lights)


def test_scene_key_is_a_scene_groups_string_value() -> None:
    site = SiteConfig.model_validate(site_data())
    lights, volume = site.control("gym.lights"), site.control("gym.volume")
    assert lights is not None and volume is not None
    assert lights.scene_key("full") == "full" and lights.scene_key("not-an-option") == "not-an-option"
    assert lights.scene_key(None) is None and lights.scene_key(0.5) is None
    assert volume.scene_key("full") is None  # not a scene group


def test_placement_look_filter_issues_are_warnings_for_the_panel() -> None:
    data = site_data()
    placements = data["panels"][0]["placements"]
    placements[0]["options"] = ["off", "ghost"]  # an unknown key
    placements[1]["options"] = ["full"]  # a look filter on a level
    placements.append({"control": "gym.lights", "section": "advanced", "options": ["gone"]})
    site = SiteConfig.model_validate(data)
    issues = [i for i in site.shape_issues() if i.code == "placement_options"]
    assert issues and all(i.severity is Severity.WARNING for i in issues)
    assert all(i.panel_slug == "gym" and i.control_id is None for i in issues)
    messages = " | ".join(i.message for i in issues)
    assert "unknown options 'ghost'" in messages
    assert "only a scene_group has options" in messages
    assert "shows no existing option, so it shows none (Needs setup)" in messages
    assert not [i for i in site.shape_issues() if i.severity is Severity.ERROR]


def test_scene_group_settle_window_is_bounded() -> None:
    assert ControlParams().settle_s == 3.0  # about the longest fade-out between looks
    assert ControlParams(settle_s=0).settle_s == 0.0  # report a mix at once
    for bad in (-0.5, 61.0, float("nan")):
        with pytest.raises(ValidationError):
            ControlParams(settle_s=bad)


def test_slug_helper() -> None:
    assert is_valid_slug("gym") and is_valid_slug("gym-north")
    assert not is_valid_slug("") and not is_valid_slug("-gym") and not is_valid_slug("Gym")


def test_control_id_shapes() -> None:
    Control(id="gym.mics.mute", kind="mute", label="Mics mute")
    with pytest.raises(ValidationError):
        Control(id="gym..mute", kind="mute", label="x")
    with pytest.raises(ValidationError):
        Control(id="a" * 65, kind="mute", label="x")
