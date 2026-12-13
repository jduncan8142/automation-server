"""ControlService event pump: reconcile, health, ``health_from``, ``reassert_on``, broken bindings,
throttled publishing and config reloads (architecture §6.2, §6.4, §7.2-7.4)."""

from __future__ import annotations

import asyncio
import logging

import pytest
from tests.core.support import (
    BRIGHTNESS,
    LIGHTS,
    MICS,
    MUTE,
    STAGE,
    VOLUME,
    HarnessFactory,
    demo_site,
    panel_actor,
    sent,
    user_actor,
    wait_for,
)

from automation_server.core.model import (
    Binding,
    CommandOp,
    Control,
    ControlKind,
    Panel,
    Placement,
    Section,
    Theme,
)
from automation_server.core.state import Status
from automation_server.db.repo import Repo
from automation_server.drivers.base import BindingErrorEvent, Health, HealthEvent, PointEvent

FADER = "/main/st/mix/fader"


# --------------------------------------------------------------------------- reconcile
async def test_start_up_reads_watched_points(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    # sim devices answer read() with their defaults, so every readable control is CONFIRMED
    assert h.state(VOLUME).value == 0.0 and h.state(VOLUME).status is Status.CONFIRMED
    assert h.state(MUTE).value is False and h.state(MUTE).status is Status.CONFIRMED
    assert h.state(LIGHTS).value is None and h.state(LIGHTS).status is Status.UNKNOWN
    assert h.state(BRIGHTNESS).status is Status.UNKNOWN  # command-only: nothing to read
    assert h.sim("audio").watched == {FADER: "level", "/main/st/mix/on": "mute", "/dca/1/fader": "level"}
    assert set(h.sim("fb").watched) == {"/fb/warm", "/fb/cool"} and h.sim("cmd").watched == {}


async def test_last_writer_wins_on_an_external_change(make_harness: HarnessFactory) -> None:
    h = await make_harness(demo_site(audio={"latency_ms": 100}))
    await h.advance(0.1)
    assert (await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.5)).ok
    assert h.state(VOLUME).status is Status.PENDING
    h.sim("audio").inject_external(FADER, 0.2)  # someone at the desk, before our write lands
    await h.settle()
    state = h.state(VOLUME)
    assert (state.value, state.status, state.origin) == (0.2, Status.CONFIRMED, "device")
    await h.advance(0.1)  # now our write lands and is confirmed: the device's last value wins
    assert h.state(VOLUME).value == 0.5 == h.sim("audio").value(FADER)
    h.sim("audio").inject_external(FADER, 0.33)
    await h.settle()
    assert h.state(VOLUME).value == 0.33 and h.state(VOLUME).status is Status.CONFIRMED
    await h.advance(3.0)
    assert h.state(VOLUME).status is Status.CONFIRMED  # the timer was cancelled by the report


async def test_a_stale_read_answer_never_overrides_a_pending_command(make_harness: HarnessFactory) -> None:
    """The start-up read of ``/look/full`` (False) lands while a select of "full" is PENDING. Applying
    it would show "no look" and let a second tap send a second pulse (toggling a QLC+ look off)."""
    h = await make_harness(demo_site(lights={"latency_ms": 100}))  # reads answer at t = 0.1
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.advance(0.1)  # read answers (all False) first, then the device's own confirmation
    assert h.state(LIGHTS).value == "full" and h.state(LIGHTS).status is Status.CONFIRMED
    assert None not in [s.value for s in h.publisher.of(LIGHTS)]
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).noop
    assert sent(h.sim("lights")) == [("recall", "/look/full", True)]


async def test_two_actors_writing_one_level_end_on_the_device_value(make_harness: HarnessFactory) -> None:
    h = await make_harness(demo_site(audio={"latency_ms": 30}))
    await h.advance(0.05)
    results = await asyncio.gather(
        h.svc.command(panel_actor(conn="c1"), VOLUME, CommandOp.SET, 0.6),
        h.svc.command(user_actor(name="eng"), VOLUME, CommandOp.SET, 0.4),
        h.svc.command(panel_actor(conn="c2"), VOLUME, CommandOp.SET, 0.7),
    )
    assert all(r.ok for r in results)
    await h.advance(0.05)
    device = h.sim("audio").value(FADER)
    assert h.state(VOLUME).value == device and h.state(VOLUME).status is Status.CONFIRMED
    assert [v for _, _, v in sent(h.sim("audio"), FADER)] == [0.6, 0.4, 0.7]
    assert device == 0.7


async def test_scene_group_resolution(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    lights = h.sim("lights")
    lights.inject_external("/look/half", True)
    await h.settle()
    assert h.state(LIGHTS).value == "half" and h.state(LIGHTS).status is Status.CONFIRMED
    lights.inject_external("/look/full", False)  # an inactive option that is not shown: no change
    await h.settle()
    assert h.state(LIGHTS).value == "half"
    lights.inject_external("/look/full", True)  # latest True wins
    await h.settle()
    assert h.state(LIGHTS).value == "full"
    lights.inject_external("/look/full", False)  # half still reports active
    await h.settle()
    assert h.state(LIGHTS).value == "half"
    lights.inject_external("/look/half", False)  # nothing active: no tile lights
    await h.settle()
    assert h.state(LIGHTS).value is None and h.state(LIGHTS).status is Status.CONFIRMED


async def test_feedback_binding_confirms_a_command_sent_elsewhere(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    result = await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "warm")
    assert result.ok and h.state(STAGE).status is Status.PENDING  # fb can confirm
    h.sim("fb").inject_external("/fb/warm", True)  # e.g. QLC+ WS reports the function running
    await h.settle()
    assert h.state(STAGE).value == "warm" and h.state(STAGE).status is Status.CONFIRMED


async def test_unknown_points_and_unconfirmed_reports(make_harness: HarnessFactory) -> None:
    h = await make_harness(publish_hz=0)
    h.svc.on_driver_event(PointEvent("audio", "/not/bound", 0.4, True))
    h.svc.on_driver_event(PointEvent("ghost", FADER, 0.4, True))
    await h.settle()
    assert h.state(VOLUME).value == 0.0
    h.svc.on_driver_event(PointEvent("audio", FADER, 0.4, False))  # never overrides CONFIRMED
    await h.settle()
    assert h.state(VOLUME).value == 0.0 and h.state(VOLUME).status is Status.CONFIRMED
    h.svc.on_driver_event(PointEvent("lights", "/look/off", True, False))  # fills an UNKNOWN control
    await h.settle()
    assert h.state(LIGHTS).value == "off" and h.state(LIGHTS).status is Status.ASSUMED
    h.svc.on_driver_event(PointEvent("audio", FADER, "garbage", True))  # type: ignore[arg-type]
    await h.settle()
    assert h.state(VOLUME).value == 0.0


# --------------------------------------------------------------------------- health
async def test_health_updates_availability_and_is_published(make_harness: HarnessFactory) -> None:
    h = await make_harness(publish_hz=0)
    assert h.publisher.health_of("audio")[-1].status is Health.ONLINE
    h.sim("audio").set_online(False)
    await h.settle()
    assert h.publisher.health_of("audio")[-1].status is Health.OFFLINE
    assert not h.state(VOLUME).available and not h.state(MUTE).available
    assert h.state(LIGHTS).available
    assert not h.publisher.of(VOLUME)[-1].available
    assert h.svc.health()["audio"].status is Health.OFFLINE
    h.sim("audio").set_online(True)
    await h.settle()
    assert h.state(VOLUME).available and h.publisher.of(VOLUME)[-1].available


async def test_health_changes_are_logged_and_audited(
    make_harness: HarnessFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Wave 4 F09: a device dropping or recovering leaves a record (journal and Admin → Audit), so an
    outage can be checked afterwards and a 48-hour soak evaluated. Detail-only changes are not logged."""
    h = await make_harness(publish_hz=0)
    caplog.set_level(logging.INFO, logger="automation_server.core.controls")
    caplog.clear()
    h.sim("audio").set_online(False)
    await h.settle()
    h.sim("audio").set_online(True)
    await h.settle()
    lines = [(r.levelno, r.getMessage()) for r in caplog.records if r.getMessage().startswith("device audio")]
    assert [level for level, _ in lines] == [logging.WARNING, logging.INFO]
    assert lines[0][1].startswith("device audio: online -> offline")
    assert lines[1][1].startswith("device audio: offline -> online")
    await h.audit.flush()
    rows = h.repo.query_audit(action="device_health")
    changes = [(r.actor_id, r.detail["from"], r.detail["to"]) for r in reversed(rows)]
    assert ("audio", "online", "offline") in changes and ("audio", "offline", "online") in changes
    assert all(r.actor_type.value == "device" and r.target == f"device:{r.actor_id}" for r in rows)


async def test_health_from_is_capped_at_degraded(make_harness: HarnessFactory) -> None:
    """``cmd`` borrows ``fb``'s health capped at DEGRADED: with the feedback device down the chip says
    "no feedback", the control stays available, and commands still go out (ASSUMED)."""
    h = await make_harness()
    assert h.svc.health()["cmd"].status is Health.ONLINE
    h.sim("fb").set_online(False)
    await h.settle()
    cmd = h.svc.health()["cmd"]
    assert cmd.status is Health.DEGRADED and "no feedback" in cmd.detail
    assert h.publisher.health_of("cmd")[-1].status is Health.DEGRADED
    assert h.state(STAGE).available
    result = await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "cool")
    assert result.ok and result.state is not None and result.state.status is Status.ASSUMED
    assert sent(h.sim("cmd")) == [("recall", "/stage/cool", True)]
    h.sim("fb").set_online(True)
    await h.settle()
    assert h.svc.health()["cmd"].status is Health.ONLINE


async def test_a_confirmed_look_becomes_assumed_while_its_feedback_device_is_down(
    make_harness: HarnessFactory,
) -> None:
    """Wave 4 F27: with the read-back device (QLC+ web API) offline nothing can confirm the shown
    look any more, so CONFIRMED drops to ASSUMED (hollow badge) while commands still go out over the
    command device. Coming back ONLINE re-reads the device, which settles the truth."""
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    assert (await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "warm")).ok
    fb.inject_external("/fb/warm", True)
    await h.settle()
    assert h.state(STAGE).status is Status.CONFIRMED
    fb.set_online(False)
    await h.settle()
    state = h.state(STAGE)
    assert state.value == "warm" and state.status is Status.ASSUMED and state.available
    assert h.publisher.of(STAGE)[-1].status is Status.ASSUMED
    fb.inject_external("/fb/warm", False)  # turned off at the lighting PC while nobody can see it
    await h.settle()
    assert h.state(STAGE).status is Status.ASSUMED
    fb.set_online(True)
    await h.settle()
    assert h.state(STAGE).value is None and h.state(STAGE).status is Status.CONFIRMED
    # "nothing active" cannot be confirmed either while the read-back is down; it is re-confirmed after
    fb.set_online(False)
    await h.settle()
    assert h.state(STAGE).value is None and h.state(STAGE).status is Status.ASSUMED
    fb.set_online(True)
    await h.settle()
    assert h.state(STAGE).value is None and h.state(STAGE).status is Status.CONFIRMED
    fb.set_online(False)  # and an option started meanwhile at the lighting PC is picked up
    await h.settle()
    fb.inject_external("/fb/cool", True)
    fb.set_online(True)
    await h.settle()
    assert h.state(STAGE).value == "cool" and h.state(STAGE).status is Status.CONFIRMED


async def test_a_confirmed_level_becomes_assumed_while_its_device_is_offline(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness()
    assert h.state(VOLUME).status is Status.CONFIRMED
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    h.sim("audio").set_online(False)
    await h.settle()
    assert h.state(VOLUME).status is Status.ASSUMED and not h.state(VOLUME).available
    assert h.state(MUTE).status is Status.ASSUMED
    assert h.state(LIGHTS).status is Status.CONFIRMED  # another device: untouched
    h.sim("audio").set_online(True)
    await h.settle()
    assert h.state(VOLUME).status is Status.CONFIRMED and h.state(VOLUME).available
    assert h.state(MUTE).status is Status.CONFIRMED


async def test_offline_command_device_disables_even_with_health_from(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    h.sim("cmd").set_online(False)
    await h.settle()
    assert not h.state(STAGE).available
    result = await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "cool")
    assert result.code == "unavailable" and result.error == "Stage offline"


async def test_health_events_for_unknown_devices_are_ignored(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    from automation_server.drivers.base import DeviceHealth

    h.svc.on_driver_event(HealthEvent("ghost", DeviceHealth(Health.ONLINE)))
    await h.settle()
    assert "ghost" not in h.svc.health()


# --------------------------------------------------------------------------- reassert_on
async def test_reassert_on_device_coming_back_online(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    actor = panel_actor(elevated=True)
    assert (await h.svc.command(actor, BRIGHTNESS, CommandOp.SET, 0.35)).ok
    lights = h.sim("lights")
    lights.set_online(False)
    await h.settle()
    lights.set_online(True)  # e.g. QLC+ reloaded its project and reset the Grand Master
    await h.settle()
    assert sent(lights, "/master") == [("level", "/master", 0.35)] * 2
    assert h.state(BRIGHTNESS).value == 0.35 and h.state(BRIGHTNESS).origin == "system"


async def test_reassert_survives_a_server_restart(make_harness: HarnessFactory, repo: Repo) -> None:
    first = await make_harness()
    assert (await first.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.42)).ok
    await wait_for(lambda: repo.get_control_memory(BRIGHTNESS) == 0.42)
    await first.stop()

    # a new process: fresh drivers, store and service on the same database
    second = await make_harness(write_site=False, start=False)
    state = second.state(BRIGHTNESS)
    assert (state.value, state.status, state.origin) == (0.42, Status.ASSUMED, "system")
    await second.start()  # the first ONLINE after start-up re-sends the remembered value
    assert sent(second.sim("lights"), "/master") == [("level", "/master", 0.42)]
    assert second.state(BRIGHTNESS).value == 0.42
    resend = await second.svc.resend(user_actor(), BRIGHTNESS)
    assert resend.ok and resend.applied == 0.42


async def test_control_memory_is_written_at_most_every_interval(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness()
    actor = user_actor()
    assert (await h.svc.command(actor, BRIGHTNESS, CommandOp.SET, 0.1)).ok
    await wait_for(lambda: repo.get_control_memory(BRIGHTNESS) == 0.1)  # the first write is immediate
    for value in (0.2, 0.3, 0.4):
        assert (await h.svc.command(actor, BRIGHTNESS, CommandOp.SET, value)).ok
    await h.settle()
    await asyncio.sleep(0.05)
    assert repo.get_control_memory(BRIGHTNESS) == 0.1  # throttled
    await h.advance(2.0)
    await wait_for(lambda: repo.get_control_memory(BRIGHTNESS) == 0.4)
    assert repo.get_control_memory(VOLUME) is None  # only reassert_on controls are remembered


async def test_pending_memory_is_written_on_shutdown(make_harness: HarnessFactory, repo: Repo) -> None:
    h = await make_harness()
    assert (await h.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.1)).ok
    await wait_for(lambda: repo.get_control_memory(BRIGHTNESS) == 0.1)
    assert (await h.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.9)).ok
    await h.stop()
    assert repo.get_control_memory(BRIGHTNESS) == 0.9


async def test_bad_memory_values_are_ignored(make_harness: HarnessFactory, repo: Repo) -> None:
    repo.replace_site(demo_site())
    repo.set_control_memory(BRIGHTNESS, "loud")
    h = await make_harness(write_site=False, start=False)
    assert h.state(BRIGHTNESS).status is Status.UNKNOWN and h.state(BRIGHTNESS).value is None


# --------------------------------------------------------------------------- broken bindings
async def test_a_bad_address_breaks_only_that_control(make_harness: HarnessFactory) -> None:
    site = demo_site()
    bad = Control(
        id="room.bad",
        kind=ControlKind.LEVEL,
        label="Bad",
        bindings=(Binding(device="audio", address="not a valid address!"),),
    )
    panel = site.panels[0]
    panel = panel.model_copy(update={"placements": (*panel.placements, Placement(control="room.bad"))})
    h = await make_harness(site.model_copy(update={"controls": (*site.controls, bad), "panels": (panel,)}))
    broken = h.svc.broken()
    assert set(broken) == {"room.bad"} and "invalid address" in broken["room.bad"]
    state = h.state("room.bad")
    assert not state.available and state.error == broken["room.bad"]
    result = await h.svc.command(user_actor(), "room.bad", CommandOp.SET, 0.5)
    assert not result.ok and result.code == "broken" and result.error == "Needs setup"
    assert "not a valid address!" not in h.sim("audio").watched  # never handed to the driver
    assert (await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.5)).ok  # the rest still works


async def test_runtime_binding_errors_mark_controls_broken_until_cleared(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(publish_hz=0)
    h.svc.on_driver_event(BindingErrorEvent("fb", "/fb/warm", "function 'Warm' not found"))
    await h.settle()
    assert h.svc.broken() == {STAGE: "stage.looks: function 'Warm' not found"}
    assert [i.code for i in h.svc.report.errors] == ["binding_error"]
    state = h.state(STAGE)
    assert not state.available and state.error == "stage.looks: function 'Warm' not found"
    assert not h.publisher.of(STAGE)[-1].available
    assert (await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "warm")).code == "broken"
    h.svc.on_driver_event(BindingErrorEvent("fb", "/unbound", "ignored"))  # not bound: ignored
    h.svc.on_driver_event(BindingErrorEvent("fb", "/fb/warm", None))
    await h.settle()
    assert h.svc.broken() == {} and h.svc.report.ok
    state = h.state(STAGE)
    assert state.available and state.error is None
    assert (await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "warm")).ok


async def test_a_misconfigured_device_degrades_instead_of_crashing(make_harness: HarnessFactory) -> None:
    site = demo_site(audio={"latency_ms": -5})  # rejected by the sim's config model
    h = await make_harness(site)
    assert h.devices.get("audio") is None
    assert h.svc.health()["audio"].status is Health.ERROR
    assert [i.code for i in h.svc.report.errors] == ["device_error"]
    assert not h.state(VOLUME).available
    assert (await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.2)).code == "unavailable"
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok


# --------------------------------------------------------------------------- publishing
async def test_state_publishes_are_throttled_per_control(make_harness: HarnessFactory) -> None:
    h = await make_harness(demo_site(audio={"latency_ms": 1000}))
    await h.advance(1.1)  # start-up reads answered, and their publish slot passed
    h.publisher.clear()
    for i in range(1, 11):
        assert (await h.svc.command(user_actor(), MICS, CommandOp.SET, i / 10)).ok
    assert [s.value for s in h.publisher.of(MICS)] == [0.1]  # first at once, the rest held back
    await h.advance(0.05)
    assert [s.value for s in h.publisher.of(MICS)] == [0.1, 1.0]  # then only the latest
    await h.advance(0.05)
    assert len(h.publisher.of(MICS)) == 2


# --------------------------------------------------------------------------- configuration
async def test_reload_publishes_only_changed_panels(make_harness: HarnessFactory, repo: Repo) -> None:
    h = await make_harness()
    site = demo_site()
    lobby = Panel(slug="lobby", name="Lobby", placements=(Placement(control=STAGE), Placement(control=MICS)))
    repo.replace_site(site.model_copy(update={"panels": (site.panels[0], lobby)}))
    await h.svc.reload()
    assert h.publisher.reloads == ["lobby"]
    assert h.publisher.routes["lobby"] == {STAGE, MICS}
    h.publisher.clear()
    main = site.panels[0].model_copy(update={"theme": Theme.LIGHT})
    repo.replace_site(site.model_copy(update={"panels": (main, lobby)}))
    await h.svc.reload()
    assert h.publisher.reloads == [] and h.publisher.themes == [("main", Theme.LIGHT)]
    h.publisher.clear()
    renamed = site.controls[0].model_copy(update={"label": "Room lights"})
    repo.replace_site(
        site.model_copy(update={"controls": (renamed, *site.controls[1:]), "panels": (main, lobby)})
    )
    await h.svc.reload()
    assert h.publisher.reloads == ["main"]  # a placed control changed
    h.publisher.clear()
    repo.replace_site(site.model_copy(update={"panels": (main,)}))
    await h.svc.reload()
    assert "lobby" in h.publisher.reloads  # a removed panel's sockets reload (and land on /kiosk)


async def test_reload_drops_removed_controls(make_harness: HarnessFactory, repo: Repo) -> None:
    h = await make_harness()
    site = demo_site()
    main = site.panels[0].model_copy(
        update={"placements": tuple(p for p in site.panels[0].placements if p.control != MICS)}
    )
    repo.replace_site(
        site.model_copy(
            update={
                "controls": tuple(c for c in site.controls if c.id != MICS),
                "panels": (main, site.panels[1]),
            }
        )
    )
    await h.svc.reload()
    assert MICS not in h.svc.snapshot() and h.store.get(MICS) is None
    assert "/dca/1/fader" not in h.sim("audio").watched
    assert (await h.svc.command(user_actor(), MICS, CommandOp.SET, 0.1)).code == "unknown_control"


async def test_restart_device_rebuilds_the_driver_and_reasserts(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness()
    assert (await h.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.6)).ok
    old = h.sim("lights")
    device = repo.get_device("lights")
    assert device is not None
    repo.upsert_device(device.model_copy(update={"config": {"latency_ms": 0, "drop_rate": 0.0}}))
    health = await h.svc.restart_device("lights")
    assert health.status is Health.ONLINE
    new = h.sim("lights")
    assert new is not old and set(new.watched) == {"/look/full", "/look/half", "/look/off"}
    await h.settle()
    assert sent(new, "/master") == [("level", "/master", 0.6)]  # re-asserted on the new driver
    assert h.svc.site.device("lights") == repo.get_device("lights")


async def test_restart_device_reports_config_errors(make_harness: HarnessFactory, repo: Repo) -> None:
    h = await make_harness()
    device = repo.get_device("audio")
    assert device is not None
    repo.upsert_device(device.model_copy(update={"config": {"latency_ms": "slow"}}))
    health = await h.svc.restart_device("audio")
    assert health.status is Health.ERROR
    assert [i.code for i in h.svc.report.errors] == ["device_error"]
    assert not h.state(VOLUME).available
    repo.upsert_device(device)
    assert (await h.svc.restart_device("audio")).status is Health.ONLINE
    assert h.svc.report.ok and h.state(VOLUME).available


async def test_restart_unknown_device_raises(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    try:
        await h.svc.restart_device("ghost")
    except KeyError:
        pass
    else:  # pragma: no cover - the assertion message is the point
        raise AssertionError("restart_device must raise KeyError for an unknown device")


async def test_snapshot_and_queries(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    snap = h.svc.snapshot([VOLUME, "nope"])
    assert list(snap) == [VOLUME]
    assert set(h.svc.snapshot()) == {c.id for c in h.svc.site.controls}
    assert h.publisher.routes == {
        "main": {LIGHTS, VOLUME, MUTE, BRIGHTNESS, MICS},
        "lobby": {STAGE},
    }
    assert h.svc.site.panel("main") is not None
    assert {p.section for p in h.svc.site.panel("main").placements} == {Section.MAIN, Section.ADVANCED}  # type: ignore[union-attr]
