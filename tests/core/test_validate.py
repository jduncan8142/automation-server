"""``validate_site`` (architecture §6.4): data checks plus driver-level checks."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest

from automation_server.auth.secrets import SecretStore
from automation_server.core.issues import Severity
from automation_server.core.model import (
    Binding,
    BindingRole,
    Control,
    ControlKind,
    ControlParams,
    Device,
    Option,
    Panel,
    Placement,
    SiteConfig,
)
from automation_server.core.validate import ValidationReport, validate_site
from automation_server.db import seed
from automation_server.drivers.base import AddressKind, BaseDriver, Capability, InvalidAddress
from automation_server.drivers.registry import DriverRegistry, load_registry
from automation_server.drivers.sim import SimDriver

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


class LevelOnly(BaseDriver):
    """A one-way level device: no MUTE, no READ/SUBSCRIBE, addresses must start with /lvl/."""

    kind: ClassVar[str] = "level.only"
    base_capabilities: ClassVar[Capability] = Capability.LEVEL

    def check_address(self, address: str, kind: AddressKind) -> None:
        if not address.startswith("/lvl/"):
            raise InvalidAddress(f"level.only: {address!r} is not a level path")


class Exploding(BaseDriver):
    kind: ClassVar[str] = "exploding"
    base_capabilities: ClassVar[Capability] = Capability.LEVEL

    def check_address(self, address: str, kind: AddressKind) -> None:
        raise RuntimeError("driver bug")


@pytest.fixture
def registry() -> DriverRegistry:
    return DriverRegistry({"sim": SimDriver, "level.only": LevelOnly, "exploding": Exploding})


@pytest.fixture
def secrets(tmp_path: Path) -> SecretStore:
    store = SecretStore(tmp_path / "secrets")
    store.ensure()
    return store


def level(control_id: str, device: str, address: str = "/lvl/1", **binding: object) -> Control:
    return Control(
        id=control_id,
        kind=ControlKind.LEVEL,
        label=control_id,
        bindings=(Binding(device=device, address=address, **binding),),  # type: ignore[arg-type]
    )


def codes(report: ValidationReport, severity: Severity | None = None) -> list[str]:
    return [i.code for i in report.issues if severity is None or i.severity is severity]


def test_example_seeds_validate(secrets: SecretStore) -> None:
    for name in ("demo", "sample-site"):
        site = seed.load_seed_file(EXAMPLES / name / "seed.toml")
        report = validate_site(site, registry=load_registry(include_entry_points=False), secrets=secrets)
        assert report.ok, (name, report.issues)
    # the device secret is provisioned per box: missing is a warning, never a refusal
    site_report = validate_site(
        seed.load_seed_file(EXAMPLES / "sample-site" / "seed.toml"),
        registry=load_registry(include_entry_points=False),
        secrets=secrets,
    )
    # the sample site sends its looks over QLC+ OSC: one note per scene group about the Solo Frame
    assert codes(site_report) == ["secret_missing", "look_group_ignored"]
    assert site_report.issues[0].device_id == "qlc_ws"
    secrets.write("qlc_web_password", "pw")
    assert codes(
        validate_site(
            seed.load_seed_file(EXAMPLES / "sample-site" / "seed.toml"),
            registry=load_registry(include_entry_points=False),
            secrets=secrets,
        )
    ) == ["look_group_ignored"]


def test_data_only_checks_without_a_registry() -> None:
    site = SiteConfig(
        devices=(Device(id="d", name="d", driver="unknown.kind"),),
        controls=(
            Control(
                id="lights", kind=ControlKind.SCENE_GROUP, label="L", options=(Option(key="a", label="A"),)
            ),
            level("vol", "d", address="anything goes here"),
        ),
    )
    report = validate_site(site)
    assert codes(report) == ["no_command_binding"]  # no driver checks without drivers
    assert report.broken_controls() == {"lights": "lights option 'a': needs at least one command binding"}


def test_unknown_driver_and_bad_config(registry: DriverRegistry) -> None:
    site = SiteConfig(
        devices=(
            Device(id="ghost", name="g", driver="acme.console"),
            Device(id="bad", name="b", driver="sim", config={"latency_ms": "slow"}),
        ),
        controls=(level("a", "ghost"), level("b", "bad", address="/x")),
    )
    report = validate_site(site, registry=registry)
    assert codes(report, Severity.ERROR) == ["unknown_driver", "bad_config"]
    assert [i.device_id for i in report.errors] == ["ghost", "bad"]
    assert report.broken_controls() == {}  # device-level; at runtime the device reports Health ERROR
    assert "latency_ms" in report.errors[1].message and "slow" not in report.errors[1].message
    assert not report.ok


def test_disabled_devices(registry: DriverRegistry) -> None:
    """A control whose every command binding is on a disabled device is broken (§6.4 "exists and is
    enabled"); a disabled feedback-only binding, or one disabled device among several command devices,
    is only a warning."""
    off = Device(id="off", name="off", driver="sim", enabled=False)
    on = Device(id="on", name="on", driver="sim")
    site = SiteConfig(
        devices=(off, on),
        controls=(
            Control(
                id="vol",
                kind=ControlKind.LEVEL,
                label="V",
                params=ControlParams(reassert_on=("off",)),
                bindings=(Binding(device="off", address="/x"),),
            ),
            Control(
                id="fanout",
                kind=ControlKind.LEVEL,
                label="F",
                bindings=(
                    Binding(device="off", address="/x", role=BindingRole.COMMAND),
                    Binding(device="on", address="/y", role=BindingRole.COMMAND),
                ),
            ),
            Control(
                id="looks",
                kind=ControlKind.SCENE_GROUP,
                label="L",
                options=(
                    Option(
                        key="a",
                        label="A",
                        bindings=(
                            Binding(device="on", address="/a", role=BindingRole.COMMAND),
                            Binding(device="off", address="/fb/a", role=BindingRole.FEEDBACK),
                        ),
                    ),
                    Option(key="b", label="B", bindings=(Binding(device="off", address="/b"),)),
                ),
            ),
        ),
    )
    report = validate_site(site, registry=registry)
    assert codes(report, Severity.ERROR) == ["command_device_disabled", "command_device_disabled"]
    assert [(i.control_id, i.option_key) for i in report.errors] == [("vol", None), ("looks", "b")]
    assert set(report.broken_controls()) == {"vol", "looks"}
    assert "every command binding is on a disabled device ('off')" in report.errors[0].message
    assert codes(report, Severity.WARNING) == ["device_disabled"] * 4 + ["reassert_disabled"]
    assert "fanout" not in report.broken_controls()


def test_reassert_on_a_scene_group_is_ignored_with_a_warning(registry: DriverRegistry) -> None:
    site = SiteConfig(
        devices=(Device(id="d", name="d", driver="sim"),),
        controls=(
            Control(
                id="looks",
                kind=ControlKind.SCENE_GROUP,
                label="L",
                params=ControlParams(reassert_on=("d",)),
                options=(Option(key="a", label="A", bindings=(Binding(device="d", address="/a"),)),),
            ),
        ),
    )
    report = validate_site(site, registry=registry)
    assert report.ok and codes(report) == ["reassert_scene_group"]
    assert report.warnings[0].control_id == "looks"


def test_capabilities_and_addresses(registry: DriverRegistry) -> None:
    site = SiteConfig(
        devices=(
            Device(id="lvl", name="l", driver="level.only"),
            Device(id="boom", name="b", driver="exploding"),
        ),
        controls=(
            level("ok", "lvl"),
            level("bad-path", "lvl", address="/nope"),
            Control(
                id="mute",
                kind=ControlKind.MUTE,
                label="M",
                bindings=(Binding(device="lvl", address="/lvl/m"),),
            ),
            Control(
                id="fb",
                kind=ControlKind.LEVEL,
                label="F",
                bindings=(
                    Binding(device="lvl", address="/lvl/2", role=BindingRole.COMMAND),
                    Binding(device="lvl", address="/lvl/3", role=BindingRole.FEEDBACK),
                ),
            ),
            level("buggy", "boom"),
        ),
    )
    report = validate_site(site, built={})  # an empty built map: drivers come from nowhere -> data only
    assert codes(report) == []
    report = validate_site(site, registry=registry)
    by_control = {(i.control_id, i.code) for i in report.issues}
    assert by_control == {
        ("bad-path", "bad_address"),
        ("mute", "unsupported_capability"),
        ("fb", "cannot_report"),
        ("buggy", "bad_address"),
    }
    assert set(report.broken_controls()) == {"bad-path", "mute", "buggy"}
    bad = next(i for i in report.issues if i.control_id == "bad-path")
    assert bad.device_id == "lvl" and bad.address == "/nope" and "not a level path" in bad.message
    assert "cannot mute" in next(i.message for i in report.issues if i.control_id == "mute")


def test_built_drivers_are_used_as_is(registry: DriverRegistry) -> None:
    site = SiteConfig(
        devices=(Device(id="lvl", name="l", driver="sim"),), controls=(level("bad", "lvl", "a b"),)
    )
    built = {"lvl": LevelOnly("lvl", LevelOnly.config_model())}
    report = validate_site(site, built=built)
    assert {(i.control_id, i.code) for i in report.issues} == {("bad", "bad_address")}


def test_health_from_references(registry: DriverRegistry) -> None:
    site = SiteConfig(
        devices=(
            Device(id="a", name="a", driver="sim", config={"health_from": "ghost"}),
            Device(id="b", name="b", driver="sim", config={"health_from": "b"}),
            Device(id="c", name="c", driver="sim", config={"health_from": "off"}),
            Device(id="off", name="off", driver="sim", enabled=False),
            Device(id="d", name="d", driver="sim", config={"health_from": "a"}),
        ),
    )
    report = validate_site(site, registry=registry)
    assert [(i.device_id, i.code, i.severity) for i in report.issues] == [
        ("a", "bad_health_from", Severity.ERROR),
        ("b", "bad_health_from", Severity.ERROR),
        ("c", "health_from_disabled", Severity.WARNING),
    ]


def test_shape_issues_flow_through() -> None:
    site = SiteConfig(
        devices=(Device(id="d", name="d", driver="sim"),),
        controls=(level("vol", "d", "/v"), level("other", "d", "/o")),
        panels=(Panel(slug="p", name="P", placements=(Placement(control="vol", mute="other"),)),),
    )
    report = validate_site(site, registry=DriverRegistry({"sim": SimDriver}))
    assert codes(report) == ["mute_pairing_kind"] and report.errors[0].panel_slug == "p"
    assert report.broken_controls() == {}


def test_report_helpers() -> None:
    report = ValidationReport()
    assert report.ok and report.errors == [] and report.warnings == []
    feedback_only = Control(
        id="vol",
        kind=ControlKind.LEVEL,
        label="vol",
        bindings=(
            Binding(device="on", address="/v", role=BindingRole.COMMAND),
            Binding(device="off", address="/v", role=BindingRole.FEEDBACK),
        ),
    )
    site = SiteConfig(
        devices=(
            Device(id="off", name="off", driver="sim", enabled=False),
            Device(id="on", name="on", driver="sim"),
        ),
        controls=(feedback_only, level("cmd", "off", "/c")),
    )
    report.extend(validate_site(site).issues)  # "enabled" is a data check: no registry needed
    assert [i.code for i in report.for_device("off")] == [
        "device_disabled",
        "device_disabled",
        "command_device_disabled",
    ]
    assert [i.control_id for i in report.warnings] == ["vol", "cmd"]
    assert not report.ok and report.broken_controls().keys() == {"cmd"}
    assert report.for_device("nope") == []


def test_registry_loading_never_touches_the_loop() -> None:
    """``check`` runs without an event loop: building every built-in driver must not need one."""
    site = seed.load_seed_file(EXAMPLES / "sample-site" / "seed.toml")
    report = validate_site(site, registry=load_registry(include_entry_points=False))
    assert report.ok


# --------------------------------------------------------------------------- clean look changes
def look(key: str, *bindings: Binding) -> Option:
    return Option(key=key, label=key.title(), bindings=bindings)


def looks(control_id: str, *options: Option) -> Control:
    return Control(id=control_id, kind=ControlKind.SCENE_GROUP, label=control_id, options=options)


def test_one_look_in_two_scene_groups_is_a_warning(registry: DriverRegistry) -> None:
    site = SiteConfig(
        devices=(Device(id="d", name="d", driver="sim"),),
        controls=(
            looks(
                "main",
                look("a", Binding(device="d", address="/a")),
                look("b", Binding(device="d", address="/b")),
            ),
            looks(
                "all",
                look("a", Binding(device="d", address="/a")),
                look("c", Binding(device="d", address="/c")),
            ),
            looks(
                "fb",  # feedback-only bindings on a shared point are fine (they never command it)
                look("x", Binding(device="d", address="/x")),
                look(
                    "a",
                    Binding(device="d", address="/a", role=BindingRole.FEEDBACK),
                    Binding(device="d", address="/y"),
                ),
            ),
        ),
    )
    report = validate_site(site, registry=registry)
    assert report.ok and codes(report) == ["shared_look_address"]
    issue = report.warnings[0]
    assert (issue.control_id, issue.device_id, issue.address) == ("main", "d", "/a")
    assert "2 scene groups (main, all)" in issue.message and "look filter" in issue.message
    assert report.broken_controls() == {}


def test_looks_spread_over_devices_are_a_warning(registry: DriverRegistry) -> None:
    on_both = looks(
        "both",
        look("a", Binding(device="d1", address="/a"), Binding(device="d2", address="/a")),
        look("b", Binding(device="d1", address="/b"), Binding(device="d2", address="/b")),
    )
    split = looks(
        "split",
        look("a", Binding(device="d1", address="/sa")),
        look("b", Binding(device="d2", address="/sb")),
    )
    site = SiteConfig(
        devices=(Device(id="d1", name="d1", driver="sim"), Device(id="d2", name="d2", driver="sim")),
        controls=(on_both, split),
    )
    report = validate_site(site)  # a data check: no drivers needed
    assert codes(report) == ["looks_span_devices"] and report.warnings[0].control_id == "split"
    assert "(d1, d2)" in report.warnings[0].message


def test_a_driver_that_ignores_the_look_group_says_how_to_set_it_up(registry: DriverRegistry) -> None:
    class SoloFrame(SimDriver):
        kind: ClassVar[str] = "solo.frame"
        recall_group_note: ClassVar[str] = "put every look in one Solo Frame"

    registry = DriverRegistry({"sim": SimDriver, "solo.frame": SoloFrame})
    site = SiteConfig(
        devices=(Device(id="osc", name="o", driver="solo.frame"), Device(id="sim", name="s", driver="sim")),
        controls=(
            looks(
                "lights",
                look("a", Binding(device="osc", address="/a")),
                look("b", Binding(device="osc", address="/b")),
            ),
            looks("single", look("a", Binding(device="osc", address="/s"))),  # one look: nothing to exclude
            looks(
                "plain",
                look("a", Binding(device="sim", address="/a")),
                look("b", Binding(device="sim", address="/b")),
            ),
        ),
    )
    report = validate_site(site, registry=registry)
    assert [(i.code, i.control_id, i.message) for i in report.issues] == [
        ("look_group_ignored", "lights", "lights: put every look in one Solo Frame")  # once per control
    ]
    assert validate_site(site).issues == []  # without drivers the note is not known
