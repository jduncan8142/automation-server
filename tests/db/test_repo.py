"""Repository CRUD smoke tests for every table."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path

import pytest

from automation_server.clock import FakeClock
from automation_server.core.model import (
    ActorType,
    Binding,
    Control,
    ControlKind,
    Device,
    Panel,
    PanelAuthMode,
    Placement,
    Section,
    Theme,
)
from automation_server.db import seed
from automation_server.db.repo import DEFAULT_SETTINGS, AuditRecord, ConflictError, NotFoundError, Repo

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture
def seeded(repo: Repo) -> Repo:
    seed.import_file(repo, EXAMPLES / "sample-site" / "seed.toml")
    return repo


# --------------------------------------------------------------------------- site config
def test_empty_then_seeded(repo: Repo) -> None:
    assert repo.is_empty()
    assert repo.load_site().is_empty()
    seed.import_file(repo, EXAMPLES / "demo" / "seed.toml")
    assert not repo.is_empty()


def test_load_site_matches_the_seed(seeded: Repo) -> None:
    expected = seed.load_seed_file(EXAMPLES / "sample-site" / "seed.toml")
    assert seeded.load_site() == expected


def test_devices_crud(seeded: Repo) -> None:
    assert [d.id for d in seeded.list_devices()] == ["qlc_osc", "qlc_ws", "x32"]
    x32 = seeded.get_device("x32")
    assert x32 is not None and x32.config == {"host": "192.0.2.22", "port": 10023}
    seeded.upsert_device(x32.model_copy(update={"name": "Renamed", "config": {"host": "10.0.0.9"}}))
    assert seeded.get_device("x32").name == "Renamed"  # type: ignore[union-attr]
    assert [d.id for d in seeded.list_devices()] == ["qlc_osc", "qlc_ws", "x32"]  # order kept
    assert seeded.set_device_enabled("qlc_ws", False)
    assert seeded.get_device("qlc_ws").enabled is False  # type: ignore[union-attr]
    with pytest.raises(ConflictError):
        seeded.delete_device("x32")  # bindings still use it (ON DELETE RESTRICT)
    seeded.upsert_device(Device(id="spare", name="Spare", driver="sim"))
    assert seeded.delete_device("spare") and not seeded.delete_device("spare")
    assert seeded.get_device("spare") is None


def test_controls_crud(seeded: Repo) -> None:
    lights = seeded.get_control("gym.lights")
    assert lights is not None and [o.key for o in lights.options] == ["full", "half", "game", "off"]
    assert lights.options[3].confirm == "hold"
    brightness = seeded.get_control("gym.brightness")
    assert brightness is not None and brightness.params.reassert_on == ("qlc_ws",)
    new = Control(
        id="gym.extra",
        kind=ControlKind.LEVEL,
        label="Extra",
        bindings=(Binding(device="x32", address="/bus/01/mix/fader", min=0.1, max=0.9),),
    )
    seeded.upsert_control(new)
    assert seeded.get_control("gym.extra") == new
    seeded.upsert_control(new.model_copy(update={"label": "Extra 2", "bindings": ()}))
    assert seeded.get_control("gym.extra").bindings == ()  # type: ignore[union-attr]
    with pytest.raises(ConflictError):
        seeded.upsert_control(new.model_copy(update={"bindings": (Binding(device="ghost", address="/x"),)}))
    assert seeded.delete_control("gym.extra") and seeded.get_control("gym.extra") is None
    assert len(seeded.list_controls()) == 10


def test_reassert_references_are_guarded(seeded: Repo) -> None:
    """``reassert_on`` and ``health_from`` live in JSON columns: the repo protects them itself."""
    brightness = seeded.get_control("gym.brightness")
    assert brightness is not None
    with pytest.raises(ConflictError, match="reassert_on refers to unknown device"):
        seeded.upsert_control(
            brightness.model_copy(
                update={"params": brightness.params.model_copy(update={"reassert_on": ("ghost",)})}
            )
        )
    seeded.upsert_device(Device(id="spare", name="Spare", driver="sim"))
    seeded.upsert_control(
        brightness.model_copy(
            update={"params": brightness.params.model_copy(update={"reassert_on": ("spare",)})}
        )
    )
    with pytest.raises(ConflictError, match=r"control 'gym.brightness' \(reassert_on\)"):
        seeded.delete_device("spare")
    seeded.upsert_control(brightness)
    assert seeded.delete_device("spare")
    with pytest.raises(ConflictError, match=r"device 'qlc_osc' \(health_from\)"):
        seeded.delete_device("qlc_ws")  # qlc_osc borrows its health; it also has bindings
    site = seeded.load_site()
    stale = site.model_copy(update={"devices": tuple(d for d in site.devices if d.id != "qlc_ws")})
    with pytest.raises(ConflictError, match="reassert_on"):
        seeded.replace_site(stale)


def test_device_group_round_trips(seeded: Repo) -> None:
    assert seeded.get_device("x32").group == "Sound"  # type: ignore[union-attr]
    seeded.upsert_device(Device(id="spare", name="Spare", driver="sim", group="Extras"))
    assert seeded.get_device("spare").group == "Extras"  # type: ignore[union-attr]


def test_concurrent_login_failures_are_all_counted(repo: Repo) -> None:
    """Read-then-write transactions under concurrency (BEGIN IMMEDIATE + an atomic UPDATE)."""
    user = repo.create_user("bob", role="operator", pw_hash="h")
    errors: list[BaseException] = []

    def hammer() -> None:
        try:
            for _ in range(25):
                repo.record_login_failure(user.id, disable_after=100)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    final = repo.get_user(user.id)
    assert final is not None and final.consecutive_failures == 200 and not final.active


def test_concurrent_read_then_write_transactions(repo: Repo) -> None:
    errors: list[BaseException] = []

    def hammer(n: int) -> None:
        try:
            for i in range(20):
                repo.set_settings({f"custom.k{n}": i})  # reads the row, then writes it
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert all(repo.get_setting(f"custom.k{n}") == 19 for n in range(6))


def test_deleting_a_control_cascades_to_placements(seeded: Repo) -> None:
    seeded.delete_control("gym.mute")
    gym = seeded.get_panel("gym")
    assert gym is not None
    volume = gym.placement("gym.volume", Section.MAIN)
    assert volume is not None and volume.mute is None  # ON DELETE SET NULL


def test_panels_crud(seeded: Repo) -> None:
    gym = seeded.get_panel("gym")
    assert gym is not None
    assert [p.control for p in gym.section(Section.ADVANCED)][:2] == ["gym.lights", "gym.brightness"]
    record = seeded.get_panel_record("gym")
    assert record is not None and record.theme is Theme.DARK and record.auth_mode is None
    assert seeded.get_panel_record_by_id(record.id) == record
    assert seeded.set_panel_theme("gym", Theme.LIGHT)
    assert seeded.get_panel("gym").theme is Theme.LIGHT  # type: ignore[union-attr]
    north = Panel(
        slug="gym-north",
        name="Gym North",
        auth_mode=PanelAuthMode.ALLOWLIST,
        allowed_cidrs=("192.0.2.50/32",),
        placements=(Placement(control="gym.lights"),),
    )
    panel_id = seeded.upsert_panel(north)
    assert seeded.get_panel("gym-north") == north
    assert seeded.upsert_panel(north.model_copy(update={"name": "North"})) == panel_id  # id is stable
    assert [r.slug for r in seeded.list_panel_records()] == ["gym", "gym-north"]
    with pytest.raises(ConflictError):
        seeded.upsert_panel(north.model_copy(update={"placements": (Placement(control="ghost"),)}))
    assert seeded.delete_panel("gym-north") and len(seeded.list_panels()) == 1


def test_a_placement_look_filter_round_trips(seeded: Repo, caplog: pytest.LogCaptureFixture) -> None:
    """Option keys are stored as JSON (NULL = every look); a malformed or empty stored value fails
    closed (``()``: no look shown or granted) with a log line instead of breaking ``load_site`` or
    revealing looks the filter was meant to hide."""
    gym = seeded.get_panel("gym")
    assert gym is not None
    lights = gym.placement("gym.lights", Section.MAIN)
    assert lights is not None
    keys = tuple(o.key for o in seeded.load_site().control("gym.lights").options[:2])  # type: ignore[union-attr]
    filtered = lights.model_copy(update={"options": keys})
    updated = gym.model_copy(
        update={"placements": tuple(filtered if p is lights else p for p in gym.placements)}
    )
    seeded.upsert_panel(updated)
    assert seeded.get_panel("gym") == updated
    with seeded.db.connect() as conn:
        stored = conn.exec_driver_sql(
            "SELECT options FROM panel_controls WHERE control_id = 'gym.lights' AND section = 'main'"
        ).scalar_one()
        assert stored is not None and stored.startswith("[")
    for bad in ("{not json", "[]", '["Not A Key"]', '{"full": true}', "[1]"):
        with seeded.db.connect() as conn:
            conn.exec_driver_sql(
                "UPDATE panel_controls SET options = ? WHERE control_id = 'gym.lights' AND section = 'main'",
                (bad,),
            )
        caplog.clear()
        with caplog.at_level("WARNING", logger="automation_server.db.repo"):
            placement = seeded.load_site().panel("gym").placement("gym.lights", Section.MAIN)  # type: ignore[union-attr]
        assert placement is not None and placement.options == (), bad
        control = seeded.load_site().control("gym.lights")
        assert control is not None
        assert placement.shown_options(control) == () and placement.option_filter(control) == frozenset()
        assert "malformed look filter" in caplog.text, bad


def test_replace_site_keeps_panel_ids_and_tokens(seeded: Repo) -> None:
    gym_id = seeded.get_panel_record("gym").id  # type: ignore[union-attr]
    seeded.create_panel_token(token_id="t1", panel_id=gym_id, secret_hash="h")
    site = seeded.load_site()
    trimmed = site.model_copy(
        update={
            "controls": tuple(c for c in site.controls if not c.id.startswith("gym.lobby")),
            "panels": tuple(
                p.model_copy(
                    update={
                        "placements": tuple(x for x in p.placements if not x.control.startswith("gym.lobby"))
                    }
                )
                for p in site.panels
            ),
        }
    )
    seeded.replace_site(trimmed)
    assert seeded.load_site() == trimmed
    assert seeded.get_panel_record("gym").id == gym_id  # type: ignore[union-attr]
    assert seeded.get_panel_token("t1") is not None


# --------------------------------------------------------------------------- users & sessions
def test_users_crud(repo: Repo, fake_clock: FakeClock) -> None:
    user = repo.create_user("Admin", role="admin", pw_hash="hash1", display_name="The Admin")
    assert "hash1" not in repr(user)
    assert repo.get_user_by_username("admin") == user  # case-insensitive
    with pytest.raises(ConflictError):
        repo.create_user("ADMIN", role="operator", pw_hash="x")
    with pytest.raises(ValueError):
        repo.create_user("bob", role="root", pw_hash="x")
    assert repo.count_users() == 1
    updated = repo.update_user(user.id, role="operator", display_name=None)
    assert updated is not None and updated.role == "operator" and updated.display_name is None
    assert repo.update_user(999, role="admin") is None
    assert repo.set_password_hash(user.id, "hash2", changed=False)
    assert repo.get_user(user.id).pw_hash == "hash2"  # type: ignore[union-attr]
    assert [repo.record_login_failure(user.id, disable_after=3) for _ in range(3)] == [1, 2, 3]
    assert repo.get_user(user.id).active is False  # type: ignore[union-attr]
    assert repo.unlock_user(user.id)
    unlocked = repo.get_user(user.id)
    assert unlocked is not None and unlocked.active and unlocked.consecutive_failures == 0
    repo.record_login_success(user.id)
    assert repo.get_user(user.id).last_login_at == fake_clock.now()  # type: ignore[union-attr]
    with pytest.raises(NotFoundError):
        repo.record_login_failure(999)
    assert [u.username for u in repo.list_users()] == ["Admin"]
    assert repo.delete_user(user.id) and repo.get_user(user.id) is None


async def test_sessions_crud(repo: Repo, fake_clock: FakeClock) -> None:
    user = repo.create_user("op", role="operator", pw_hash="h")
    now = fake_clock.now()
    s1 = repo.create_session(
        sid_hash="a" * 64, user_id=user.id, expires_at=now + timedelta(hours=12), ip="10.0.0.5"
    )
    repo.create_session(sid_hash="b" * 64, user_id=user.id, expires_at=now + timedelta(minutes=1))
    assert repo.get_session("a" * 64) == s1
    assert len(repo.list_sessions(user.id)) == 2 and len(repo.list_sessions()) == 2
    await fake_clock.advance(120)
    assert repo.touch_session("a" * 64)
    assert repo.get_session("a" * 64).last_seen_at == fake_clock.now()  # type: ignore[union-attr]
    assert repo.delete_expired_sessions() == 1  # "b" expired
    assert repo.delete_expired_sessions(idle=timedelta(minutes=30)) == 0
    await fake_clock.advance(3600)
    assert repo.delete_expired_sessions(idle=timedelta(minutes=30)) == 1  # "a" idle
    repo.create_session(sid_hash="c" * 64, user_id=user.id, expires_at=fake_clock.now() + timedelta(hours=1))
    repo.create_session(sid_hash="d" * 64, user_id=user.id, expires_at=fake_clock.now() + timedelta(hours=1))
    assert repo.delete_user_sessions(user.id, except_sid_hash="c" * 64) == 1
    assert repo.delete_session("c" * 64) and not repo.delete_session("c" * 64)
    repo.create_session(sid_hash="e" * 64, user_id=user.id, expires_at=fake_clock.now() + timedelta(hours=1))
    repo.delete_user(user.id)
    assert repo.get_session("e" * 64) is None  # ON DELETE CASCADE


# --------------------------------------------------------------------------- panel auth tables
async def test_panel_tokens_and_pairing_codes(seeded: Repo, fake_clock: FakeClock) -> None:
    gym_id = seeded.get_panel_record("gym").id  # type: ignore[union-attr]
    token = seeded.create_panel_token(
        token_id="t1", panel_id=gym_id, secret_hash="s", ip="10.0.0.7", user_agent="ua"
    )
    assert "secret_hash='s'" not in repr(token) and not token.revoked
    seeded.create_panel_token(token_id="t2", panel_id=gym_id, secret_hash="s2")
    assert seeded.touch_panel_token("t1", ip="10.0.0.8")
    assert seeded.get_panel_token("t1").last_ip == "10.0.0.8"  # type: ignore[union-attr]
    assert seeded.revoke_panel_token("t1") and not seeded.revoke_panel_token("t1")
    assert [t.id for t in seeded.list_panel_tokens(gym_id)] == ["t2"]
    assert len(seeded.list_panel_tokens(gym_id, include_revoked=True)) == 2
    assert seeded.revoke_panel_tokens(gym_id) == ["t2"]
    assert seeded.delete_panel_token("t2")
    with pytest.raises(ConflictError):
        seeded.create_panel_token(token_id="t3", panel_id=999, secret_hash="s")

    expires = fake_clock.now() + timedelta(minutes=10)
    seeded.create_pairing_code(code_hash="c1", panel_id=gym_id, expires_at=expires)
    seeded.create_pairing_code(code_hash="c2", panel_id=gym_id, expires_at=expires)
    assert {c.code_hash for c in seeded.list_pairing_codes()} == {"c1", "c2"}
    used = seeded.use_pairing_code("c1")
    assert used is not None and used.used_at is not None
    assert seeded.use_pairing_code("c1") is None  # single use
    assert seeded.burn_pairing_codes(gym_id) == 1  # c2
    assert seeded.list_pairing_codes() == []
    seeded.create_pairing_code(code_hash="c3", panel_id=gym_id, expires_at=expires)
    await fake_clock.advance(601)
    assert seeded.use_pairing_code("c3") is None  # expired
    assert seeded.delete_expired_pairing_codes() == 3
    assert seeded.get_pairing_code("c3") is None


def test_pins(seeded: Repo) -> None:
    gym_id = seeded.get_panel_record("gym").id  # type: ignore[union-attr]
    assert seeded.get_site_pin() is None
    site_pin = seeded.set_pin(pin_hash="h1")
    assert site_pin.scope == "site" and site_pin.rotated_at is None
    rotated = seeded.set_pin(pin_hash="h2")
    assert rotated.id == site_pin.id and rotated.rotated_at is not None
    override = seeded.set_pin(pin_hash="p1", panel_id=gym_id)
    assert seeded.get_panel_pin(gym_id) == override
    assert len(seeded.list_pins()) == 2
    assert seeded.delete_pin(override.id) and seeded.get_panel_pin(gym_id) is None


# --------------------------------------------------------------------------- settings & memory
def test_settings(repo: Repo) -> None:
    assert repo.get_settings() == dict(DEFAULT_SETTINGS)
    assert repo.get_setting("pin.length") == 6
    with pytest.raises(KeyError):
        repo.get_setting("nope")
    assert repo.get_setting("nope", None) is None
    repo.set_setting("panel.dim_after_s", 60, updated_by=None)
    repo.set_settings({"panel.auth_mode": "open", "custom.flag": True})
    assert repo.get_setting("panel.dim_after_s") == 60
    assert repo.get_settings()["panel.auth_mode"] == "open"
    assert repo.get_setting("custom.flag") is True
    for key, value in [
        ("pin.length", "6"),
        ("pin.length", True),
        ("panel.auth_mode", "wide-open"),
        ("bad key", 1),
        ("pin.length", 1),  # bounds: a setting can never switch off what it tunes
        ("pin.length", 9),
        ("pin.free_attempts", 1_000_000_000),
        ("pin.free_attempts", 0),
        ("elevation.absolute_s", 1_000_000_000),
        ("elevation.idle_s", 5),
        ("panel.dim_after_s", 0),
        ("audit.retention_days", 0),
    ]:
        with pytest.raises(ValueError):
            repo.set_setting(key, value)
    with pytest.raises(ValueError, match="idle_s must not exceed"):
        repo.set_settings({"elevation.idle_s": 600, "elevation.absolute_s": 300})
    repo.set_setting("elevation.absolute_s", 300)
    with pytest.raises(ValueError, match="idle_s must not exceed"):
        repo.set_setting("elevation.idle_s", 600)  # checked against the stored absolute_s
    repo.set_settings({"elevation.idle_s": 60, "pin.length": 4, "pin.free_attempts": 10})
    assert repo.delete_setting("panel.dim_after_s")
    assert repo.get_setting("panel.dim_after_s") == 120


def test_control_memory(seeded: Repo) -> None:
    assert seeded.get_control_memory("gym.brightness") is None
    seeded.set_control_memory("gym.brightness", 0.8)
    seeded.set_control_memory("gym.brightness", 0.6)
    assert seeded.get_control_memory("gym.brightness") == 0.6
    assert seeded.load_control_memory() == {"gym.brightness": 0.6}
    with pytest.raises(NotFoundError):
        seeded.set_control_memory("ghost", 1.0)
    seeded.delete_control("gym.brightness")
    assert seeded.load_control_memory() == {}  # ON DELETE CASCADE


# --------------------------------------------------------------------------- audit & api tokens
async def test_audit_insert_query_prune(repo: Repo, fake_clock: FakeClock) -> None:
    start = fake_clock.now()
    rows = [
        AuditRecord(ts=start, actor_type=ActorType.USER, actor_id="admin", action="login_ok", ip="10.0.0.2"),
        AuditRecord(ts=start, actor_type=ActorType.USER, actor_id="eve", action="login_fail"),
        AuditRecord(
            ts=start + timedelta(days=1),
            actor_type=ActorType.PANEL,
            actor_id="gym",
            action="control_command",
            target="gym.volume",
            detail={"from": 0.62, "to": 0.4},
        ),
    ]
    assert repo.insert_audit(rows) == 3
    assert repo.insert_audit([]) == 0
    newest_first = repo.query_audit()
    assert [r.action for r in newest_first] == ["control_command", "login_fail", "login_ok"]
    assert newest_first[0].detail == {"from": 0.62, "to": 0.4} and newest_first[0].id is not None
    assert [r.action for r in repo.query_audit(action="login_*")] == ["login_fail", "login_ok"]
    assert [r.action for r in repo.query_audit(action=["login_ok"])] == ["login_ok"]
    assert [r.actor_id for r in repo.query_audit(actor_type="user", actor_id="eve")] == ["eve"]
    assert len(repo.query_audit(target="gym.volume")) == 1
    assert len(repo.query_audit(search="VOLUME")) == 1
    assert len(repo.query_audit(search="100%")) == 0  # LIKE wildcards are escaped
    assert len(repo.query_audit(since=start + timedelta(hours=1))) == 1
    assert len(repo.query_audit(until=start + timedelta(hours=1))) == 2
    page1 = repo.query_audit(limit=2)
    page2 = repo.query_audit(limit=2, before_id=min(r.id for r in page1 if r.id is not None))
    assert len(page1) == 2 and [r.action for r in page2] == ["login_ok"]
    assert repo.prune_audit(older_than=start + timedelta(hours=1)) == 2
    assert [r.action for r in repo.query_audit()] == ["control_command"]


def test_api_tokens(repo: Repo) -> None:
    user = repo.create_user("admin", role="admin", pw_hash="h")
    token = repo.create_api_token(
        token_id="k1", label="Integration", secret_hash="sh", scopes=["status.view"], created_by=user.id
    )
    assert token.scopes == ("status.view",) and "sh" not in repr(token)
    with pytest.raises(ConflictError):
        repo.create_api_token(token_id="k1", label="Dup", secret_hash="x")
    assert repo.touch_api_token("k1") and repo.get_api_token("k1").last_used_at is not None  # type: ignore[union-attr]
    assert repo.revoke_api_token("k1") and not repo.revoke_api_token("k1")
    assert repo.list_api_tokens() == [] and len(repo.list_api_tokens(include_revoked=True)) == 1
    repo.delete_user(user.id)
    assert repo.get_api_token("k1").created_by is None  # type: ignore[union-attr]  # ON DELETE SET NULL
    assert repo.delete_api_token("k1")
