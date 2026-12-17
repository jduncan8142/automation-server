"""Seed TOML -> SiteConfig -> DB -> TOML round trips (both example instance packs) and validation."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from automation_server.core.model import ControlKind, PanelAuthMode, Section
from automation_server.db import seed
from automation_server.db.repo import Repo

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SEEDS = [EXAMPLES / "demo" / "seed.toml", EXAMPLES / "sample-site" / "seed.toml"]


@pytest.mark.parametrize("path", SEEDS, ids=lambda p: p.parent.name)
def test_round_trip_through_db_and_toml(repo: Repo, path: Path, tmp_path: Path) -> None:
    original = seed.load_seed_file(path)
    seed.import_site(repo, original)
    assert repo.load_site() == original
    exported = tmp_path / "export.toml"
    seed.export_file(repo, exported)
    text = exported.read_text(encoding="utf-8")
    assert text.startswith("# Site seed exported by automation-server")
    assert seed.parse_seed_text(text) == original
    # and once more through a second database
    seed.import_site(repo, seed.parse_seed_text(text), replace=True)
    assert repo.load_site() == original


def test_sample_site_seed_shape() -> None:
    site = seed.load_seed_file(EXAMPLES / "sample-site" / "seed.toml")
    assert [d.id for d in site.devices] == ["qlc_osc", "qlc_ws", "x32"]
    qlc_ws = site.device("qlc_ws")
    assert qlc_ws is not None and qlc_ws.secret == "file:qlc_web_password"
    assert "secret" not in qlc_ws.config and qlc_ws.config["username"] == "automation"
    qlc_osc = site.device("qlc_osc")
    assert qlc_osc is not None and qlc_osc.config == {
        "host": "192.0.2.21",
        "port": 7700,
        "pulse_hold_s": 0.05,
        "health_from": "qlc_ws",
    }
    lights = site.control("gym.lights")
    assert lights is not None and lights.kind is ControlKind.SCENE_GROUP
    full = lights.option("full")
    assert full is not None and [b.role for b in full.bindings] == ["command", "feedback"]
    assert site.control("gym.brightness").params.reassert_on == ("qlc_ws",)  # type: ignore[union-attr]
    assert site.control("gym.volume").params.display == "x32_db"  # type: ignore[union-attr]
    gym = site.panel("gym")
    assert gym is not None and gym.auth_mode is None
    main = gym.section(Section.MAIN)
    assert [(p.control, p.mute, p.max_level) for p in main] == [
        ("gym.lights", None, None),
        ("gym.volume", "gym.mute", 0.75),
    ]
    assert gym.placement("gym.volume", Section.ADVANCED).max_level == 0.875  # type: ignore[union-attr]


def test_export_omits_defaults_and_keeps_comments_out(repo: Repo) -> None:
    seed.import_file(repo, EXAMPLES / "sample-site" / "seed.toml")
    data = tomllib.loads(seed.export_text(repo))
    volume = next(c for c in data["controls"] if c["id"] == "gym.volume")
    assert volume == {
        "id": "gym.volume",
        "kind": "level",
        "label": "Volume",
        "display": "x32_db",
        "bindings": [{"device": "x32", "address": "/main/st/mix/fader"}],
    }
    assert data["devices"]["qlc_ws"]["secret"] == "file:qlc_web_password"
    assert data["panels"][0]["main"][1] == {"control": "gym.volume", "max_level": 0.75, "mute": "gym.mute"}


def test_import_refuses_a_populated_db_without_replace(repo: Repo) -> None:
    seed.import_file(repo, SEEDS[0])
    with pytest.raises(seed.SeedError, match="--replace"):
        seed.import_file(repo, SEEDS[1])
    seed.import_file(repo, SEEDS[1], replace=True)
    assert [d.id for d in repo.load_site().devices] == ["qlc_osc", "qlc_ws", "x32"]


BASE = """
[devices.mixer]
name = "Mixer"
driver = "sim"

[[controls]]
id = "a.level"
kind = "level"
label = "Level"
bindings = [{ device = "mixer", address = "/a" }]

[[panels]]
slug = "a"
name = "A"
main = [{ control = "a.level", max_level = 0.5 }]
"""


def test_minimal_seed_and_panel_options() -> None:
    site = seed.parse_seed_text(BASE + 'auth_mode = "open"\n')
    panel = site.panel("a")
    assert panel is not None and panel.auth_mode is PanelAuthMode.OPEN
    assert panel.section(Section.MAIN)[0].max_level == 0.5


def test_nested_config_and_params_tables() -> None:
    text = BASE.replace('driver = "sim"', 'driver = "sim"\nconfig = { latency_ms = 5 }').replace(
        'label = "Level"', 'label = "Level"\nparams = { step = 0.05 }\nhard_max = 0.9'
    )
    site = seed.parse_seed_text(text)
    assert site.device("mixer").config == {"latency_ms": 5}  # type: ignore[union-attr]
    params = site.control("a.level").params  # type: ignore[union-attr]
    assert params.step == 0.05 and params.hard_max == 0.9


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("this is = = not toml", "TOML syntax error"),
        (BASE + "[extra]\nx = 1\n", "unknown top-level keys"),
        (BASE.replace('driver = "sim"', 'driver = "sim"\npassword = "hunter2"'), "looks like a secret"),
        (BASE.replace('driver = "sim"', 'driver = "sim"\nweb_password = "hunter2"'), "looks like a secret"),
        (BASE.replace('driver = "sim"', 'driver = "sim"\nqlcPassword = "hunter2"'), "looks like a secret"),
        (BASE.replace('driver = "sim"', 'driver = "sim"\nauth = { password = "x" }'), "auth.password"),
        (BASE.replace('driver = "sim"', 'driver = "sim"\nsecret = "file:session_key"'), "secret reference"),
        (BASE.replace('driver = "sim"', 'driver = "sim"\nsecret = "env:HOME"'), "secret reference"),
        (
            BASE.replace('label = "Level"', 'label = "Level"\nreassert_on = ["ghost"]'),
            "unknown device 'ghost'",
        ),
        (BASE.replace('driver = "sim"', 'driver = "sim"\nsecret = "hunter2"'), "secret reference"),
        (BASE.replace('label = "Level"', 'label = "Level"\ncolour = "red"'), "unknown keys colour"),
        (BASE.replace("max_level = 0.5", "maxlevel = 0.5"), "unknown keys maxlevel"),
        (BASE.replace('device = "mixer"', 'device = "ghost"'), "unknown device"),
        (BASE.replace('control = "a.level"', 'control = "ghost"'), "unknown control"),
        (BASE.replace('kind = "level"', 'kind = "scene_group"'), "scene_group"),
        (BASE.replace("max_level = 0.5", "max_level = 2.0"), "max_level"),
        (BASE.replace('slug = "a"', 'slug = "A B"'), "slug"),
        (BASE.replace('bindings = [{ device = "mixer", address = "/a" }]', ""), "command binding"),
        ('[devices]\nmixer = "not a table"\n', "must be a table"),
        ("controls = 3\n", "array of tables"),
    ],
)
def test_invalid_seeds_are_rejected_with_reasons(text: str, message: str) -> None:
    with pytest.raises(seed.SeedError) as info:
        seed.parse_seed_text(text)
    assert message in str(info.value)
    assert info.value.errors


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(seed.SeedError, match="cannot read"):
        seed.load_seed_file(tmp_path / "nope.toml")


def test_device_group_round_trips_through_export() -> None:
    site = seed.parse_seed_text(BASE.replace('driver = "sim"', 'driver = "sim"\ngroup = "Sound"'))
    assert site.device("mixer").group == "Sound"  # type: ignore[union-attr]
    again = seed.parse_seed_text(seed.dumps_seed(site))
    assert again == site


LOOKS = """
[devices.lights]
name = "Lights"
driver = "sim"

[[controls]]
id = "a.lights"
kind = "scene_group"
label = "Lights"

[[controls.options]]
key = "full"
label = "Full"
bindings = [{ device = "lights", address = "/look/full" }]

[[controls.options]]
key = "half"
label = "Half"
bindings = [{ device = "lights", address = "/look/half" }]

[[controls.options]]
key = "off"
label = "Off"
bindings = [{ device = "lights", address = "/look/off" }]

[[panels]]
slug = "a"
name = "A"
main = [{ control = "a.lights", options = ["off", "full", "off"] }]
advanced = [{ control = "a.lights" }]
"""


def test_placement_look_filter_round_trips(repo: Repo) -> None:
    """``options`` on a placement imports (duplicates dropped), survives the DB and exports; a placement
    without it exports without the key (every look)."""
    site = seed.parse_seed_text(LOOKS)
    panel = site.panel("a")
    assert panel is not None
    assert panel.placement("a.lights", Section.MAIN).options == ("off", "full")  # type: ignore[union-attr]
    assert panel.placement("a.lights", Section.ADVANCED).options is None  # type: ignore[union-attr]
    seed.import_site(repo, site)
    assert repo.load_site() == site
    data = tomllib.loads(seed.export_text(repo))
    assert data["panels"][0]["main"] == [{"control": "a.lights", "options": ["off", "full"]}]
    assert data["panels"][0]["advanced"] == [{"control": "a.lights"}]
    assert seed.parse_seed_text(seed.export_text(repo)) == site


def test_placement_look_filter_is_checked() -> None:
    # an empty list fails closed (no look, "Needs setup" on that page): a warning, never a refusal
    empty = seed.parse_seed_text(LOOKS.replace('options = ["off", "full", "off"]', "options = []"))
    placement = empty.panel("a").placement("a.lights", Section.MAIN)  # type: ignore[union-attr]
    assert placement is not None and placement.options == ()
    assert placement.needs_looks(empty.control("a.lights"))  # type: ignore[arg-type]
    warned = [i for i in empty.shape_issues() if i.code == "placement_options"]
    assert (
        warned and not [i for i in warned if i.is_error] and "shows none (Needs setup)" in warned[0].message
    )
    # unknown keys are a warning (the import goes ahead; the placement ignores them)
    site = seed.parse_seed_text(LOOKS.replace('"off", "full", "off"', '"off", "disco"'))
    issues = [i for i in site.shape_issues() if i.code == "placement_options"]
    assert issues and not [i for i in issues if i.is_error] and "'disco'" in issues[0].message


def test_a_fail_closed_look_filter_survives_export_and_import(
    repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    """A filter stored broken loads fail-closed (``()``) and exports as ``options = []``; that backup
    imports again (a ``placement_options`` warning, not an error) and keeps failing closed — it never
    turns into "every look"."""
    seed.import_site(repo, seed.parse_seed_text(LOOKS))
    with repo.db.connect() as conn:
        conn.exec_driver_sql(
            "UPDATE panel_controls SET options = '{broken' WHERE control_id = 'a.lights' AND section = 'main'"
        )
    with caplog.at_level("WARNING", logger="automation_server.db.repo"):
        stored = repo.load_site()
    assert stored.panel("a").placement("a.lights", Section.MAIN).options == ()  # type: ignore[union-attr]
    text = seed.export_text(repo)
    assert tomllib.loads(text)["panels"][0]["main"] == [{"control": "a.lights", "options": []}]
    restored = seed.parse_seed_text(text)
    assert restored == stored
    seed.import_site(repo, restored, replace=True)
    with caplog.at_level("WARNING", logger="automation_server.db.repo"):
        again = repo.load_site()
    assert again == stored
    placement = again.panel("a").placement("a.lights", Section.MAIN)  # type: ignore[union-attr]
    assert placement is not None and placement.option_filter(again.control("a.lights")).fails_closed  # type: ignore[arg-type]


def test_a_scene_group_settle_time_round_trips(repo: Repo) -> None:
    """``settle_s`` (about the longest fade-out between looks) is a top-level control key like the
    other params; the default (3 s) is not exported, a set value is, and a bad one is refused."""
    site = seed.parse_seed_text(LOOKS.replace('label = "Lights"\n', 'label = "Lights"\nsettle_s = 6.5\n', 1))
    assert site.control("a.lights").params.settle_s == 6.5  # type: ignore[union-attr]
    seed.import_site(repo, site)
    exported = tomllib.loads(seed.export_text(repo))
    assert [c.get("settle_s") for c in exported["controls"]] == [6.5]
    assert seed.parse_seed_text(LOOKS).control("a.lights").params.settle_s == 3.0  # type: ignore[union-attr]
    with pytest.raises(seed.SeedError):
        seed.parse_seed_text(LOOKS.replace('label = "Lights"\n', 'label = "Lights"\nsettle_s = -1\n', 1))


def test_import_site_runs_the_validator(repo) -> None:  # type: ignore[no-untyped-def]
    """``import_site`` refuses a SiteConfig with validation errors even if it skipped the parser."""
    good = seed.parse_seed_text(BASE)
    level = good.control("a.level")
    assert level is not None
    bad = good.model_copy(update={"controls": (level.model_copy(update={"bindings": ()}),)})
    with pytest.raises(seed.SeedError, match="command binding"):
        seed.import_site(repo, bad)
    assert repo.is_empty()
    seed.import_site(repo, good)
    assert not repo.is_empty()
