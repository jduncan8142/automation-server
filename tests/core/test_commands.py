"""ControlService command path (architecture §6.5, §7.3) with ``sim`` devices and a FakeClock."""

from __future__ import annotations

import asyncio
import math

import pytest
from tests.core.support import (
    BRIGHTNESS,
    LIGHTS,
    MICS,
    MUTE,
    STAGE,
    VOLUME,
    Hang,
    HarnessFactory,
    demo_site,
    panel_actor,
    sent,
    user_actor,
    with_control,
    with_panel,
)

from automation_server.auth.permissions import Permission
from automation_server.core.controls import ALREADY_CONFIRMED, HIDDEN_OPTION, Actor, ActorKind
from automation_server.core.model import (
    Binding,
    BindingRole,
    CommandOp,
    ControlKind,
    Option,
    Placement,
    Section,
)
from automation_server.core.state import Status
from automation_server.db.repo import Repo

SLOW = {"latency_ms": 40}


# --------------------------------------------------------------------------- optimistic → confirmed
async def test_level_goes_pending_then_confirmed(make_harness: HarnessFactory) -> None:
    h = await make_harness(demo_site(audio=SLOW), publish_hz=0)
    await h.advance(0.05)  # let the start-up reads answer first
    result = await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.5)
    assert result.ok and result.applied == 0.5 and not result.noop
    assert result.state is not None and result.state.status is Status.PENDING
    assert result.state.origin == "c1"
    assert h.state(VOLUME).status is Status.PENDING
    await h.advance(0.04)  # the sim applies and confirms after its latency
    state = h.state(VOLUME)
    assert state.status is Status.CONFIRMED and state.value == 0.5 and state.origin == "device"
    assert h.publisher.statuses(VOLUME)[-2:] == [Status.PENDING, Status.CONFIRMED]
    seqs = [s.seq for s in h.publisher.of(VOLUME)]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    await h.advance(3.0)  # the confirm timer was cancelled: no ERROR later
    assert h.state(VOLUME).status is Status.CONFIRMED


async def test_scene_select_is_confirmed_and_siblings_report_inactive(make_harness: HarnessFactory) -> None:
    h = await make_harness(demo_site(lights=SLOW))
    await h.advance(0.05)
    first = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")
    assert first.ok and first.applied == "full" and h.state(LIGHTS).status is Status.PENDING
    await h.advance(0.05)
    assert h.state(LIGHTS).value == "full" and h.state(LIGHTS).status is Status.CONFIRMED
    second = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "half")
    assert second.ok
    await h.advance(0.05)
    assert h.state(LIGHTS).value == "half" and h.state(LIGHTS).status is Status.CONFIRMED
    lights = h.sim("lights")
    assert lights.value("/look/full") is False and lights.value("/look/half") is True
    assert sent(lights) == [("recall", "/look/full", True), ("recall", "/look/half", True)]


async def test_fast_confirmation_is_not_overwritten_by_the_pending_state(
    make_harness: HarnessFactory,
) -> None:
    """With zero latency the device confirms while the command is still being sent; the report is
    held back and applied after the optimistic state, so the control ends CONFIRMED with no timer."""
    h = await make_harness(publish_hz=0)
    for value in (0.2, 0.4, 0.6):
        assert (await h.svc.command(user_actor(), MICS, CommandOp.SET, value)).ok
        await h.settle()
        assert h.state(MICS).status is Status.CONFIRMED and h.state(MICS).value == value
    await h.advance(3.0)
    assert h.state(MICS).status is Status.CONFIRMED
    assert Status.ERROR not in h.publisher.statuses(MICS)


# --------------------------------------------------------------------------- timeout, assumed
async def test_unconfirmed_command_becomes_error_then_resyncs(make_harness: HarnessFactory) -> None:
    h = await make_harness(publish_hz=0)
    assert (await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.3)).ok
    await h.settle()
    assert h.state(VOLUME).value == 0.3
    h.sim("audio").set_drop_rate(1.0)  # every command is lost on the wire
    assert (await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.8)).ok
    assert h.state(VOLUME).status is Status.PENDING
    await h.advance(1.9)
    assert h.state(VOLUME).status is Status.PENDING
    await h.advance(0.2)
    errors = [s for s in h.publisher.of(VOLUME) if s.status is Status.ERROR]
    assert errors and errors[0].error == "Not confirmed by Audio console" and errors[0].value == 0.8
    # expiry reads the feedback point back: the device still has the old value
    state = h.state(VOLUME)
    assert state.status is Status.CONFIRMED and state.value == 0.3 and state.error is None


async def test_one_way_binding_is_assumed_and_never_times_out(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    result = await h.svc.command(panel_actor(elevated=True), BRIGHTNESS, CommandOp.SET, 0.4)
    assert result.ok and result.state is not None and result.state.status is Status.ASSUMED
    await h.advance(5.0)
    assert h.state(BRIGHTNESS).status is Status.ASSUMED and h.state(BRIGHTNESS).value == 0.4
    assert sent(h.sim("lights"), "/master") == [("level", "/master", 0.4)]


async def test_driver_can_confirm_hint_makes_a_write_only_point_assumed(
    make_harness: HarnessFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wave 2 integration: a driver may expose ``can_confirm(address)`` (qlcplus.ws says False for the
    write-only ``gm``; qlcplus.osc without a feedback listener says False everywhere). Such a command
    is ASSUMED at once instead of PENDING until the confirm timer marks it ERROR."""
    h = await make_harness()
    await h.settle()
    audio = h.sim("audio")
    monkeypatch.setattr(
        type(audio), "can_confirm", lambda self, address: address != "/main/st/mix/fader", raising=False
    )
    result = await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.4)
    assert result.ok and result.state is not None and result.state.status is Status.ASSUMED
    await h.advance(3.0)
    assert Status.ERROR not in h.publisher.statuses(VOLUME)
    # other addresses on the same device still confirm
    assert (await h.svc.command(user_actor(), MICS, CommandOp.SET, 0.3)).state.status is Status.PENDING


async def test_feedback_device_offline_means_assumed(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    h.sim("fb").set_online(False)
    await h.settle()
    result = await h.svc.command(panel_actor("lobby"), "stage.looks", CommandOp.SELECT, "warm")
    assert result.ok and h.state("stage.looks").status is Status.ASSUMED
    assert sent(h.sim("cmd")) == [("recall", "/stage/warm", True)]


# --------------------------------------------------------------------------- idempotent select
async def test_select_of_the_active_option_is_a_noop_and_force_select_never_repulses_a_confirmed_look(
    make_harness: HarnessFactory,
) -> None:
    """Wave 4 F02: scene options are often pulses to QLC+ toggle buttons, so re-sending a look the
    device already confirms turns it **off**. A force_select of the confirmed option is refused as a
    noop with a message, and nothing is sent."""
    h = await make_harness()
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    assert h.state(LIGHTS).status is Status.CONFIRMED
    again = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")
    assert again.ok and again.noop and again.applied == "full"
    assert len(sent(h.sim("lights"))) == 1
    refused = await h.svc.command(panel_actor(), LIGHTS, CommandOp.FORCE_SELECT, "full")
    assert not refused.ok and refused.code == "forbidden"
    forced = await h.svc.command(panel_actor(elevated=True), LIGHTS, CommandOp.FORCE_SELECT, "full")
    assert forced.ok and forced.noop and forced.error == ALREADY_CONFIRMED
    by_admin = await h.svc.command(user_actor(), LIGHTS, CommandOp.FORCE_SELECT, "full")
    assert by_admin.ok and by_admin.noop
    resent = await h.svc.resend(user_actor(), LIGHTS)
    assert resent.ok and resent.noop and resent.error == ALREADY_CONFIRMED
    assert len(sent(h.sim("lights"))) == 1  # never re-pulsed
    other = await h.svc.command(user_actor(), LIGHTS, CommandOp.FORCE_SELECT, "half")
    assert other.ok and not other.noop  # a different option is an ordinary command
    assert len(sent(h.sim("lights"))) == 2
    await h.settle()
    assert h.state(LIGHTS).value == "half" and h.state(LIGHTS).status is Status.CONFIRMED


async def test_force_select_resends_an_assumed_look(make_harness: HarnessFactory) -> None:
    """Re-send is for recovering a wrong *assumed* state (architecture §7.3): with the feedback device
    down the look is ASSUMED, and force_select / resend do pulse it again."""
    h = await make_harness()
    h.sim("fb").set_online(False)
    await h.settle()
    assert (await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "warm")).ok
    assert h.state(STAGE).status is Status.ASSUMED
    forced = await h.svc.command(user_actor(), STAGE, CommandOp.FORCE_SELECT, "warm")
    assert forced.ok and not forced.noop
    resent = await h.svc.resend(user_actor(), STAGE)
    assert resent.ok and not resent.noop and resent.applied == "warm"
    assert sent(h.sim("cmd")) == [("recall", "/stage/warm", True)] * 3


async def test_select_while_assumed_is_also_a_noop(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    h.sim("fb").set_online(False)
    await h.settle()
    actor = panel_actor("lobby")
    assert (await h.svc.command(actor, "stage.looks", CommandOp.SELECT, "cool")).ok
    assert h.state("stage.looks").status is Status.ASSUMED
    assert (await h.svc.command(actor, "stage.looks", CommandOp.SELECT, "cool")).noop
    assert len(sent(h.sim("cmd"))) == 1


async def test_second_select_while_pending_sends_exactly_one_pulse(make_harness: HarnessFactory) -> None:
    h = await make_harness(demo_site(lights={"latency_ms": 500}))
    first, second = await asyncio.gather(
        h.svc.command(panel_actor(conn="c1"), LIGHTS, CommandOp.SELECT, "full"),
        h.svc.command(panel_actor(conn="c2"), LIGHTS, CommandOp.SELECT, "full"),
    )
    assert first.ok and not first.noop
    assert second.ok and second.noop  # serialized behind the first, then saw it PENDING
    assert h.state(LIGHTS).status is Status.PENDING
    third = await h.svc.command(panel_actor(conn="c3"), LIGHTS, CommandOp.SELECT, "full")
    assert third.noop
    assert sent(h.sim("lights")) == [("recall", "/look/full", True)]
    await h.advance(0.5)
    assert h.state(LIGHTS).status is Status.CONFIRMED


# --------------------------------------------------------------------------- authorization and caps
async def test_caps_per_section_and_actor(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    main = await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 1.0)
    assert main.ok and main.applied == 0.75  # main placement max_level
    await h.settle()
    await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.1)  # bring it down again
    await h.settle()
    advanced = await h.svc.command(panel_actor(elevated=True), VOLUME, CommandOp.SET, 1.0)
    assert advanced.ok and advanced.applied == 0.875  # the advanced placement wins when elevated
    await h.settle()
    admin = await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 1.0)
    assert admin.ok and admin.applied == 0.9  # hard_max binds everyone, admin included
    assert h.svc.effective_cap(panel_actor(), VOLUME) == 0.75
    assert h.svc.effective_cap(panel_actor(elevated=True), VOLUME) == 0.875
    assert h.svc.effective_cap(user_actor(), VOLUME) == 0.9
    assert h.svc.effective_cap(user_actor(), "nope") == 1.0
    # the device received the capped values, not the requested ones
    assert [v for _, _, v in sent(h.sim("audio"), "/main/st/mix/fader")] == [0.75, 0.1, 0.875, 0.9]


async def test_never_raise_above_the_cap(make_harness: HarnessFactory) -> None:
    """Critic R1: a capped touch can lower a level set higher by someone else, never raise it."""
    h = await make_harness()
    audio = h.sim("audio")
    audio.inject_external("/main/st/mix/fader", 0.85)  # the engineer pushed it to +4 dB at the desk
    await h.settle()
    assert h.state(VOLUME).value == 0.85
    keep = await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 1.0)
    assert keep.applied == 0.85  # min(1.0, max(0.75, 0.85)): not raised, and not clamped down to 0.75
    await h.settle()
    lower = await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.8)
    assert lower.applied == 0.8
    await h.settle()
    raise_ = await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.95)
    assert raise_.applied == 0.8  # the ceiling is now max(cap, current) = 0.8
    await h.settle()
    assert (await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.5)).applied == 0.5
    await h.settle()
    assert (await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.9)).applied == 0.75
    await h.settle()
    audio.inject_external("/main/st/mix/fader", 0.97)  # above hard_max at the desk
    await h.settle()
    assert (await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 1.0)).applied == 0.9


async def test_advanced_placements_need_elevation(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    denied = await h.svc.command(panel_actor(), MICS, CommandOp.SET, 0.5)
    assert not denied.ok and denied.code == "forbidden"
    allowed = await h.svc.command(panel_actor(elevated=True), MICS, CommandOp.SET, 0.9)
    assert allowed.ok and allowed.applied == 0.6
    assert not (await h.svc.command(panel_actor(), BRIGHTNESS, CommandOp.SET, 0.5)).ok
    assert not (await h.svc.command(panel_actor("lobby", elevated=True), MICS, CommandOp.SET, 0.5)).ok
    assert not (await h.svc.command(panel_actor("nowhere"), VOLUME, CommandOp.SET, 0.5)).ok
    # the paired mute is operable wherever its fader is placed
    assert (await h.svc.command(panel_actor(), MUTE, CommandOp.SET, True)).ok
    assert h.svc.visible_controls("main", elevated=False) == {LIGHTS, VOLUME, MUTE}
    assert MICS in h.svc.visible_controls("main", elevated=True)
    assert h.svc.visible_controls("nowhere", elevated=True) == set()


async def test_user_permissions(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    nobody = await h.svc.command(user_actor(Permission.STATUS_VIEW), VOLUME, CommandOp.SET, 0.2)
    assert nobody.code == "forbidden"
    panel_user = user_actor(Permission.PANEL_USE, slug="main")
    assert (await h.svc.command(panel_user, VOLUME, CommandOp.SET, 1.0)).applied == 0.75
    assert (await h.svc.command(panel_user, MICS, CommandOp.SET, 0.2)).code == "forbidden"
    advanced_user = user_actor(Permission.PANEL_USE, Permission.PANEL_ADVANCED, slug="main")
    assert (await h.svc.command(advanced_user, MICS, CommandOp.SET, 0.9)).applied == 0.6
    api = Actor(ActorKind.API, username="script", permissions=frozenset({Permission.CONTROLS_OPERATE}))
    result = await h.svc.command(api, MICS, CommandOp.SET, 0.9)
    assert result.ok and result.applied == 0.9 and result.state is not None and result.state.origin == "api"
    assert (await h.svc.command(Actor.system(), MICS, CommandOp.SET, 0.3)).ok


async def test_toggle_is_for_api_callers_only(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    refused = await h.svc.command(panel_actor(), MUTE, CommandOp.TOGGLE)
    assert not refused.ok and refused.code == "invalid"
    first = await h.svc.command(user_actor(), MUTE, CommandOp.TOGGLE)
    assert first.ok and first.applied is True
    await h.settle()
    second = await h.svc.command(user_actor(), MUTE, CommandOp.TOGGLE)
    assert second.ok and second.applied is False


@pytest.mark.parametrize(
    ("control", "op", "value"),
    [
        (VOLUME, CommandOp.SET, "loud"),
        (VOLUME, CommandOp.SET, True),
        (VOLUME, CommandOp.SET, math.nan),
        (VOLUME, CommandOp.SET, None),
        (VOLUME, CommandOp.SELECT, "full"),
        (MUTE, CommandOp.SET, 1),
        (MUTE, CommandOp.TOGGLE, True),
        (LIGHTS, CommandOp.SELECT, "disco"),
        (LIGHTS, CommandOp.SET, 0.5),
    ],
)
async def test_invalid_commands(
    make_harness: HarnessFactory, control: str, op: CommandOp, value: object
) -> None:
    h = await make_harness()
    result = await h.svc.command(user_actor(), control, op, value)
    assert not result.ok and result.code == "invalid"
    assert sent(h.sim("audio")) == [] and sent(h.sim("lights")) == []


async def test_unknown_control_and_op(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    assert (await h.svc.command(user_actor(), "nope", CommandOp.SET, 0.1)).code == "unknown_control"
    assert (await h.svc.command(user_actor(), VOLUME, "explode", 0.1)).code == "invalid"  # type: ignore[arg-type]


async def test_levels_are_clamped_not_rejected(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    assert (await h.svc.command(user_actor(), MICS, CommandOp.SET, -3)).applied == 0.0
    await h.settle()
    assert (await h.svc.command(user_actor(), MICS, CommandOp.SET, 7)).applied == 1.0


# --------------------------------------------------------------------------- unavailable / device errors
async def test_offline_device_refuses_commands_without_queueing(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    h.sim("audio").set_online(False)
    await h.settle()
    assert h.state(VOLUME).available is False
    result = await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.4)
    assert not result.ok and result.code == "unavailable" and result.error == "Volume offline"
    h.sim("audio").set_online(True)
    await h.settle()
    assert h.state(VOLUME).available is True
    assert sent(h.sim("audio")) == []  # nothing was queued and replayed


async def test_device_unavailable_leaves_state_unchanged(make_harness: HarnessFactory) -> None:
    h = await make_harness(publish_hz=0)
    before = h.state(MICS)
    h.sim("audio").set_online(False)  # the health event is queued; the service has not seen it yet
    assert h.state(MICS).available  # so the command is sent, and the driver refuses it
    result = await h.svc.command(user_actor(), MICS, CommandOp.SET, 0.7)
    assert not result.ok and result.code == "unavailable" and result.error == "Mics offline"
    after = h.state(MICS)
    # the value stays; the status only follows the OFFLINE health event (CONFIRMED -> ASSUMED, F27)
    assert after.value == before.value and before.status is Status.CONFIRMED
    assert after.status is Status.ASSUMED
    assert all(s.value != 0.7 and s.status is not Status.PENDING for s in h.publisher.of(MICS))


async def test_commands_are_audited(make_harness: HarnessFactory, repo: Repo) -> None:
    h = await make_harness()
    actor = Actor(ActorKind.PANEL, conn_id="c9", panel_slug="main", ip="10.0.0.9")
    assert (await h.svc.command(actor, LIGHTS, CommandOp.SELECT, "full")).ok
    assert (await h.svc.command(actor, LIGHTS, CommandOp.SELECT, "full")).noop  # noops are not audited
    assert not (await h.svc.command(actor, MICS, CommandOp.SET, 0.1)).ok  # refusals are not audited
    await h.audit.drain()
    rows = repo.query_audit(limit=10)
    assert [(r.action, r.actor_type, r.actor_id, r.target, r.ip) for r in rows] == [
        ("control_command", "panel", "main", LIGHTS, "10.0.0.9")
    ]
    assert rows[0].detail["value"] == "full" and rows[0].detail["op"] == "select"


async def test_resend(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    nothing = await h.svc.resend(user_actor(), BRIGHTNESS)
    assert not nothing.ok and nothing.code == "invalid"
    assert (await h.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.7)).ok
    assert (await h.svc.resend(panel_actor(), BRIGHTNESS)).code == "forbidden"
    again = await h.svc.resend(panel_actor(elevated=True), BRIGHTNESS)
    assert again.ok and again.applied == 0.7
    assert sent(h.sim("lights"), "/master") == [("level", "/master", 0.7)] * 2
    assert (await h.svc.resend(user_actor(), "nope")).code == "unknown_control"


async def test_resend_of_a_scene_group_sends_the_option_shown_not_the_last_commanded(
    make_harness: HarnessFactory,
) -> None:
    """Wave 4 F04: the dashboard's Re-send says "Re-send the active scene". After a look changed at
    the desk it must re-send the look the operator sees, never the one the server last commanded
    (that would switch the room to an old look). (The shown look is re-sent only once it is no longer
    confirmed, F02: here because the feedback device went down.)"""
    h = await make_harness()
    cmd, fb = h.sim("cmd"), h.sim("fb")
    assert (await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "warm")).ok
    fb.inject_external("/fb/warm", True)  # the feedback device reports the look
    await h.settle()
    assert h.state(STAGE).value == "warm" and h.state(STAGE).status is Status.CONFIRMED
    fb.inject_external("/fb/cool", True)  # someone changed the look at the lighting desk
    fb.inject_external("/fb/warm", False)
    await h.settle()
    assert h.state(STAGE).value == "cool" and h.state(STAGE).status is Status.CONFIRMED
    assert (await h.svc.resend(user_actor(), STAGE)).noop  # confirmed: never re-pulsed
    fb.set_online(False)
    await h.settle()
    assert h.state(STAGE).value == "cool" and h.state(STAGE).status is Status.ASSUMED
    result = await h.svc.resend(user_actor(), STAGE)
    assert result.ok and not result.noop and result.applied == "cool"
    assert sent(cmd) == [("recall", "/stage/warm", True), ("recall", "/stage/cool", True)]


async def test_resend_with_nothing_shown_sends_nothing(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    lights = h.sim("lights")
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    lights.inject_external("/look/full", False)  # the desk turned every look off: nothing is shown
    await h.settle()
    assert h.state(LIGHTS).value is None and h.state(LIGHTS).status is Status.CONFIRMED
    nothing = await h.svc.resend(user_actor(), LIGHTS)
    assert not nothing.ok and nothing.code == "invalid"
    assert len(sent(lights)) == 1  # the old "full" is not re-sent behind the operator's back


# --------------------------------------------------------------------------- mis-typed mute pairings
async def test_a_mute_pairing_that_is_not_a_mute_grants_nothing(make_harness: HarnessFactory) -> None:
    """``mute_pairing_kind`` is a panel-level error: the pairing must not open a level (or a scene
    group) to the panel, uncapped and without elevation, nor route its state there."""
    site = with_panel(
        demo_site(),
        "main",
        Placement(control=LIGHTS),
        Placement(control=VOLUME, mute=MICS, max_level=0.75, position=1),  # MICS is a level
        Placement(control=BRIGHTNESS, mute=STAGE, section=Section.ADVANCED),  # STAGE is a scene group
    )
    h = await make_harness(site)
    assert "mute_pairing_kind" in [i.code for i in h.svc.report.errors]
    for actor in (panel_actor(), panel_actor(elevated=True)):
        assert (await h.svc.command(actor, MICS, CommandOp.SET, 1.0)).code == "forbidden"
    assert (await h.svc.command(panel_actor(elevated=True), STAGE, CommandOp.SELECT, "warm")).code == (
        "forbidden"
    )
    assert sent(h.sim("audio"), "/dca/1/fader") == [] and sent(h.sim("cmd")) == []
    assert h.publisher.routes["main"] == {LIGHTS, VOLUME, BRIGHTNESS}
    assert h.svc.visible_controls("main", elevated=True) == {LIGHTS, VOLUME, BRIGHTNESS}
    assert h.svc.effective_cap(panel_actor(), MICS) == 1.0  # no access: just hard_max
    assert (await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 1.0)).applied == 0.75


# --------------------------------------------------------------------------- fan-out
def fan_out_site() -> object:
    site = with_control(
        demo_site(),
        MICS,
        bindings=(
            Binding(device="audio", address="/dca/1/fader"),
            Binding(device="lights", address="/aux/mics", role=BindingRole.COMMAND, min=0.2, max=0.6),
        ),
    )
    looks = tuple(
        Option(
            key=key,
            label=key.title(),
            bindings=(
                Binding(device="lights", address=f"/look/{key}"),
                Binding(device="audio", address=f"/snippet/{key}", role=BindingRole.COMMAND),
            ),
        )
        for key in ("full", "half", "off")
    )
    return with_control(site, LIGHTS, options=looks)


async def test_commands_fan_out_to_every_command_binding(make_harness: HarnessFactory) -> None:
    h = await make_harness(fan_out_site())
    result = await h.svc.command(user_actor(), MICS, CommandOp.SET, 0.5)
    assert result.ok and result.applied == 0.5
    assert sent(h.sim("audio"), "/dca/1/fader") == [("level", "/dca/1/fader", 0.5)]
    assert sent(h.sim("lights"), "/aux/mics") == [("level", "/aux/mics", pytest.approx(0.4))]  # 0.2 + 0.5·0.4
    await h.settle()
    assert h.state(MICS).status is Status.CONFIRMED  # by the primary (audio) feedback
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "half")).ok
    assert sent(h.sim("lights"), "/look/half") == [("recall", "/look/half", True)]
    assert sent(h.sim("audio"), "/snippet/half") == [("recall", "/snippet/half", True)]


async def test_a_partial_fan_out_failure_is_ok_with_the_delivered_state(make_harness: HarnessFactory) -> None:
    """Documented semantics: the command succeeds when at least one binding was delivered."""
    h = await make_harness(fan_out_site(), publish_hz=0)
    h.sim("lights").set_online(False)  # the service has not seen the health event yet
    result = await h.svc.command(user_actor(), MICS, CommandOp.SET, 0.3)
    assert result.ok and result.applied == 0.3
    assert sent(h.sim("audio"), "/dca/1/fader") == [("level", "/dca/1/fader", 0.3)]
    assert sent(h.sim("lights"), "/aux/mics") == []
    await h.settle()
    assert h.state(MICS).value == 0.3 and h.state(MICS).status is Status.CONFIRMED
    h.sim("audio").set_online(False)
    await h.settle()
    assert (await h.svc.command(user_actor(), MICS, CommandOp.SET, 0.9)).code == "unavailable"


# --------------------------------------------------------------------------- hung devices
async def test_a_hung_send_times_out_on_the_clock(make_harness: HarnessFactory) -> None:
    h = await make_harness(publish_hz=0)
    hang = Hang(h.sim("audio"), "set_level")
    task = asyncio.create_task(h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.4))
    await h.settle()
    await h.advance(4.9)
    assert not task.done()
    await h.advance(0.1)
    result = await task
    assert not result.ok and result.code == "device_error"
    assert h.state(VOLUME).status is not Status.PENDING
    hang.release()  # the send was never cancelled half-way: it still completes
    await h.settle()
    assert hang.finished == 1


async def test_a_partly_hung_fan_out_counts_what_was_delivered(make_harness: HarnessFactory) -> None:
    h = await make_harness(fan_out_site(), publish_hz=0)
    Hang(h.sim("lights"), "set_level")
    task = asyncio.create_task(h.svc.command(user_actor(), MICS, CommandOp.SET, 0.6))
    await h.settle()
    await h.advance(5.0)
    result = await task
    assert result.ok and result.applied == 0.6
    assert h.state(MICS).value == 0.6 and h.state(MICS).status is Status.CONFIRMED


async def test_a_command_waits_briefly_for_a_busy_control_then_is_refused(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(publish_hz=0)
    hang = Hang(h.sim("audio"), "set_level")
    first = asyncio.create_task(h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.4))
    await h.settle()
    second = asyncio.create_task(h.svc.command(panel_actor(conn="c2"), VOLUME, CommandOp.SET, 0.2))
    await h.settle()
    await h.advance(0.9)
    assert not second.done()
    await h.advance(0.1)  # lock_wait_s
    refused = await second
    assert not refused.ok and refused.code == "unavailable" and refused.error == "Busy, try again"
    hang.release()
    assert (await first).ok
    assert [c[1] for c in hang.calls] == [0.4]  # the refused command was never sent late


async def test_grants_are_checked_again_after_waiting_for_the_lock(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    """A panel command queued behind a slow one must not run with a placement a reload removed."""
    h = await make_harness(publish_hz=0)
    hang = Hang(h.sim("audio"), "set_level")
    admin = asyncio.create_task(h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.5))
    await h.settle()
    panel = asyncio.create_task(h.svc.command(panel_actor(conn="c2"), VOLUME, CommandOp.SET, 0.75))
    await h.settle()
    site = demo_site()
    main = site.panels[0]
    repo.replace_site(
        with_panel(site, "main", *(p for p in main.placements if p.section is Section.ADVANCED))
    )
    await h.svc.reload()
    assert (await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.1)).code == "forbidden"
    hang.release()
    assert (await admin).ok
    assert (await panel).code == "forbidden"
    assert [c[1] for c in hang.calls] == [0.5]


async def test_a_cancelled_caller_never_cuts_a_command_short(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness(publish_hz=0)
    hang = Hang(h.sim("audio"), "set_level")
    task = asyncio.create_task(h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.45))
    await h.settle()
    task.cancel()  # the socket handler went away mid-command
    await asyncio.gather(task, return_exceptions=True)
    hang.release()
    await h.settle()
    assert hang.finished == 1
    assert h.state(VOLUME).value == 0.45 and h.state(VOLUME).status is Status.CONFIRMED
    await h.audit.drain()
    assert [r.detail["value"] for r in repo.query_audit(limit=10)] == [0.45]


# --------------------------------------------------------------------------- R1 and odd values
async def test_an_unconfirmed_error_value_is_not_a_known_current(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    h.store.apply(VOLUME, value=0.85, status=Status.ERROR, error="Not confirmed by Audio console")
    result = await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.8)
    assert result.ok and result.applied == 0.75  # not held at the never-confirmed 0.85
    await h.settle()
    held = await h.svc.command(panel_actor(), VOLUME, CommandOp.SET, 0.7)
    assert held.applied == 0.7


async def test_huge_integers_are_invalid_not_a_crash(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    result = await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 10**400)
    assert not result.ok and result.code == "invalid"
    assert ControlKind.LEVEL  # (the reconcile side is covered in test_reconcile)


# --------------------------------------------------------------------------- look filter (issue #13)
def filtered_site(*shown: str) -> object:
    """The demo site with the main panel's ``main`` lights placement showing only ``shown``; the
    advanced placement of the same control shows every look."""
    site = demo_site()
    main = site.panels[0]
    placements = tuple(
        p.model_copy(update={"options": shown}) if p.control == LIGHTS and p.section is Section.MAIN else p
        for p in main.placements
    )
    return with_panel(site, "main", *placements)


async def test_a_main_actor_cannot_select_a_hidden_look(make_harness: HarnessFactory) -> None:
    h = await make_harness(filtered_site("full", "off"))
    refused = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "half")
    assert not refused.ok and refused.code == "forbidden" and refused.error == HIDDEN_OPTION
    # force_select is advanced-only anyway; an elevated actor whose advanced placement hides the look
    # is covered by test_resend_of_a_hidden_look_is_refused
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.FORCE_SELECT, "half")).code == "forbidden"
    # an unknown key is refused the same way: a main screen cannot probe for hidden keys
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "disco")).code == "forbidden"
    assert sent(h.sim("lights")) == []
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    # the advanced placement (no filter), admins, API callers and the system reach every look
    await h.settle()
    assert (await h.svc.command(panel_actor(elevated=True), LIGHTS, CommandOp.SELECT, "half")).ok
    await h.settle()
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "off")).ok
    await h.settle()
    api = Actor(ActorKind.API, username="script", permissions=frozenset({Permission.CONTROLS_OPERATE}))
    assert (await h.svc.command(api, LIGHTS, CommandOp.SELECT, "half")).ok
    await h.settle()
    assert (await h.svc.command(Actor.system(), LIGHTS, CommandOp.SELECT, "full")).ok
    # a panel user without controls.operate is held to the placement like the kiosk
    panel_user = user_actor(Permission.PANEL_USE, slug="main")
    assert (await h.svc.command(panel_user, LIGHTS, CommandOp.SELECT, "half")).code == "forbidden"


async def test_a_visible_look_chosen_on_main_stops_a_hidden_look(make_harness: HarnessFactory) -> None:
    """The control's options are never filtered: the exclusivity group is built from every look, so
    a look chosen on the main screen also stops one only the advanced page shows."""
    h = await make_harness(filtered_site("full", "off"))
    lights = h.sim("lights")
    hidden = await h.svc.command(panel_actor(elevated=True, conn="adv"), LIGHTS, CommandOp.SELECT, "half")
    assert hidden.ok
    await h.settle()
    assert h.state(LIGHTS).value == "half" and lights.value("/look/half") is True
    visible = await h.svc.command(panel_actor(conn="main"), LIGHTS, CommandOp.SELECT, "full")
    assert visible.ok and not visible.noop
    await h.settle()
    assert lights.value("/look/half") is False and lights.value("/look/full") is True
    state = h.state(LIGHTS)
    assert state.value == "full" and state.status is Status.CONFIRMED
    for op in (CommandOp.SELECT, CommandOp.FORCE_SELECT):
        assert (await h.svc.command(panel_actor(), LIGHTS, op, "half")).code == "forbidden"
    assert lights.value("/look/half") is False


async def test_resend_of_a_hidden_look_is_refused(make_harness: HarnessFactory) -> None:
    """Re-send repeats the shown look: refused when the actor's placement does not show it."""
    site = filtered_site("full", "off")
    main = site.panels[0]
    advanced_only = tuple(
        p.model_copy(update={"options": ("full",)})
        if p.control == LIGHTS and p.section is Section.ADVANCED
        else p
        for p in main.placements
    )
    h = await make_harness(with_panel(site, "main", *advanced_only))
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "half")).ok
    await h.settle()
    refused = await h.svc.resend(panel_actor(elevated=True), LIGHTS)
    assert not refused.ok and refused.code == "forbidden" and refused.error == HIDDEN_OPTION
    forced = await h.svc.command(panel_actor(elevated=True), LIGHTS, CommandOp.FORCE_SELECT, "half")
    assert forced.code == "forbidden" and forced.error == HIDDEN_OPTION
    assert (await h.svc.resend(user_actor(), LIGHTS)).ok  # controls.operate: every look
    assert sent(h.sim("lights")) == [("recall", "/look/half", True)]


async def test_a_reload_that_hides_a_look_applies_to_a_queued_select(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    """The look filter is checked again under the control's lock, like every other grant."""
    h = await make_harness(publish_hz=0)
    hang = Hang(h.sim("lights"), "recall")
    admin = asyncio.create_task(h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full"))
    await h.settle()
    panel = asyncio.create_task(h.svc.command(panel_actor(conn="c2"), LIGHTS, CommandOp.SELECT, "half"))
    await h.settle()
    repo.replace_site(filtered_site("full", "off"))
    await h.svc.reload()
    hang.release()
    assert (await admin).ok
    refused = await panel
    assert refused.code == "forbidden" and refused.error == HIDDEN_OPTION
    assert [c[0] for c in hang.calls] == ["/look/full"]


async def test_a_stale_look_filter_fails_closed(make_harness: HarnessFactory) -> None:
    """A filter whose keys all disappeared (an option was renamed) shows no look on that placement and
    grants none — every select through it is refused — with a panel-scoped ``placement_options``
    warning; the control is not broken and the other placement keeps working."""
    h = await make_harness(filtered_site("gone"))
    warnings = [i for i in h.svc.report.warnings if i.code == "placement_options"]
    assert warnings and all(i.control_id is None and i.panel_slug == "main" for i in warnings)
    assert "placement_options" not in [i.code for i in h.svc.report.errors]
    assert LIGHTS not in h.svc.broken()
    for key in ("full", "half", "off", "gone"):
        refused = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, key)
        assert refused.code == "forbidden" and refused.error == HIDDEN_OPTION, key
    assert h.svc.viewer_options("main", LIGHTS, advanced=False).fails_closed
    assert sent(h.sim("lights")) == []
    # an elevated actor whose *advanced* placement fails closed cannot re-send through it either
    adv = with_panel(
        demo_site(),
        "main",
        Placement(control=LIGHTS),
        Placement(control=LIGHTS, section=Section.ADVANCED, options=("gone",)),
    )
    h2 = await make_harness(adv)
    resend = await h2.svc.resend(panel_actor(elevated=True), LIGHTS)
    assert (resend.code, resend.error) == ("forbidden", HIDDEN_OPTION)
    forced = await h2.svc.command(panel_actor(elevated=True), LIGHTS, CommandOp.FORCE_SELECT, "full")
    assert forced.code == "forbidden"
    # the advanced placement (no filter) and admins still reach every look
    assert (await h.svc.command(panel_actor(elevated=True), LIGHTS, CommandOp.SELECT, "half")).ok
    assert h.svc.viewer_options("main", LIGHTS, advanced=True).shows_all


async def test_a_partly_stale_look_filter_keeps_working_with_the_rest(make_harness: HarnessFactory) -> None:
    h = await make_harness(filtered_site("gone", "off"))
    assert h.svc.viewer_options("main", LIGHTS, advanced=False).keys == frozenset({"off"})
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "off")).ok
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).code == "forbidden"
