"""Applying a look cleanly (issue #13 part 2): mixed looks are reported, incomplete recalls are never
silent, and looks on drivers with ``idempotent_recall`` can be re-applied from the main screen."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

import pytest
from tests.core.support import (
    LIGHTS,
    MICS,
    STAGE,
    Hang,
    HarnessFactory,
    demo_site,
    panel_actor,
    sent,
    user_actor,
    with_control,
    with_panel,
)

from automation_server.core.controls import ALREADY_CONFIRMED, ALREADY_ON, APPLIED_LATE, NOT_ACKNOWLEDGED
from automation_server.core.model import (
    Binding,
    BindingRole,
    CommandOp,
    Control,
    ControlKind,
    Device,
    Option,
    Placement,
    Section,
    SiteConfig,
)
from automation_server.core.state import Status
from automation_server.db.repo import Repo
from automation_server.drivers.base import DeviceUnavailable, Health, RecallIncomplete
from automation_server.drivers.qlcplus.osc import QlcOscDriver
from automation_server.drivers.qlcplus.ws import QlcWsDriver
from automation_server.drivers.sim import SimConfig, SimDriver
from automation_server.drivers.x32 import X32Driver
from automation_server.simulators.qlcplus_ws import QlcWsSimulator

IDEMPOTENT = {"idempotent_recall": True}


# --------------------------------------------------------------------------- item 1: mixed looks
async def test_a_select_waits_for_the_previous_look_and_says_so_when_it_keeps_running(
    make_harness: HarnessFactory,
) -> None:
    """Confirmation needs the target running *and nothing else*: a previous look still running past
    the settle window (``settle_s``, 3 s by default: about the longest fade-out) is an ERROR naming it,
    which heals once it reports stopped. Until then the select stays PENDING, without an error."""
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)  # "Warm" runs (started at the desk)
    await h.settle()
    assert (h.state(STAGE).value, h.state(STAGE).status) == ("warm", Status.CONFIRMED)

    assert (await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "cool")).ok
    fb.inject_external("/fb/cool", True)  # the target runs, but Warm still does (a long fade-out)
    await h.settle()
    assert (h.state(STAGE).value, h.state(STAGE).status) == ("cool", Status.PENDING)
    await h.advance(2.0)  # the confirm window ends with Warm still running: a crossfade, maybe
    state = h.state(STAGE)
    assert (state.value, state.status, state.error) == ("cool", Status.PENDING, None)
    await h.advance(1.0)  # the settle window ends with Warm still running
    state = h.state(STAGE)
    assert (state.value, state.status) == ("cool", Status.ERROR)
    assert state.error == "Previous look still running: Warm"
    assert all(s.error is None for s in h.publisher.of(STAGE) if s.status is Status.PENDING)
    assert Status.CONFIRMED not in h.publisher.statuses(STAGE)[-3:]  # never a clean confirmed meanwhile
    await h.advance(0.1)  # the expiry's read-back agrees: nothing changes
    assert h.state(STAGE).error == "Previous look still running: Warm"

    fb.inject_external("/fb/warm", False)  # the fade finished
    await h.settle()
    state = h.state(STAGE)
    assert (state.value, state.status, state.error) == ("cool", Status.CONFIRMED, None)


async def test_a_previous_look_stopping_inside_the_window_confirms_the_select(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)
    await h.settle()
    assert (await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "cool")).ok
    fb.inject_external("/fb/cool", True)
    await h.settle()
    assert h.state(STAGE).status is Status.PENDING
    fb.inject_external("/fb/warm", False)
    await h.settle()
    state = h.state(STAGE)
    assert (state.value, state.status, state.error) == ("cool", Status.CONFIRMED, None)
    await h.advance(3.0)  # the timer was cancelled
    assert h.state(STAGE).status is Status.CONFIRMED


async def test_several_looks_running_without_a_command_are_an_error_until_one_remains(
    make_harness: HarnessFactory,
) -> None:
    """A desk crossfade (two looks reporting running) shows the newest look, ASSUMED and without an
    error, for the settle window; a mix that outlives it is "Several looks running"."""
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)
    fb.inject_external("/fb/cool", True)  # a second look pressed at the desk: the newest is shown
    await h.settle()
    state = h.state(STAGE)
    assert (state.value, state.status, state.error) == ("cool", Status.ASSUMED, None)
    await h.advance(2.9)
    assert h.state(STAGE).status is Status.ASSUMED
    assert Status.ERROR not in h.publisher.statuses(STAGE)  # nothing for a panel to toast
    await h.advance(0.1)
    state = h.state(STAGE)
    assert (state.value, state.status) == ("cool", Status.ERROR) and state.mixed
    assert state.error == "Several looks running: Cool, Warm"
    fb.inject_external("/fb/warm", True)  # a re-report (a resync) never reorders the looks
    await h.settle()
    assert h.state(STAGE).value == "cool"
    fb.inject_external("/fb/cool", False)  # the shown one stops: the other is shown, alone
    await h.settle()
    state = h.state(STAGE)
    assert (state.value, state.status, state.error) == ("warm", Status.CONFIRMED, None)


async def test_a_running_look_shown_in_error_is_never_re_pulsed_on_a_toggle_path(
    make_harness: HarnessFactory,
) -> None:
    """The mixed ERROR still means the shown look runs: on a toggle path (QLC+ OSC) a repeat select is
    a no-op and Re-send is refused, or the second pulse would turn the look off."""
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)
    fb.inject_external("/fb/cool", True)
    await h.settle()
    assert h.state(STAGE).status is Status.ASSUMED  # held while it may be a crossfade: never re-pulsed
    assert (await h.svc.command(user_actor(), STAGE, CommandOp.FORCE_SELECT, "cool")).noop
    await h.advance(3.0)
    assert h.state(STAGE).status is Status.ERROR
    again = await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "cool")
    assert again.ok and again.noop
    forced = await h.svc.command(user_actor(), STAGE, CommandOp.FORCE_SELECT, "cool")
    assert forced.noop and forced.error == ALREADY_CONFIRMED
    assert (await h.svc.resend(user_actor(), STAGE)).noop
    assert sent(h.sim("cmd")) == []
    assert STAGE not in h.svc.reapply_controls()


async def test_a_restart_that_finds_two_looks_running_reports_them_after_the_settle_window(
    make_harness: HarnessFactory,
) -> None:
    """The server (re)starts while two looks of a group run on the device: the read-back finds both.
    It is no crossfade the server started, but it may be one at the desk: the newest look is shown
    without an error for ``settle_s``, then "Several looks running" — worded per viewer: a panel whose
    placement hides one of them never sees its label or key."""
    site = with_panel(
        demo_site(),
        "main",
        Placement(control=LIGHTS, options=("full", "off")),
        Placement(control=LIGHTS, section=Section.ADVANCED),
    )
    h = await make_harness(site, start=False, publish_hz=0)
    lights = h.sim("lights")
    lights.inject_external("/look/half", True)  # both run on the device before the server starts
    lights.inject_external("/look/full", True)
    await h.start()
    await h.settle()
    state = h.state(LIGHTS)
    assert state.status is Status.ASSUMED and state.error is None and state.value in ("full", "half")
    await h.advance(3.0)
    state = h.state(LIGHTS)
    assert state.status is Status.ERROR and state.mixed and state.note is not None
    assert state.error in ("Several looks running: Half, Full", "Several looks running: Full, Half")
    main = h.svc.panel_state("main", LIGHTS, state, advanced=False)
    assert main.error == "Several looks running: Full, another look"
    assert main.other is (state.value == "half") and main.mixed
    assert "half" not in repr((main.value, main.error)).lower()
    advanced = h.svc.panel_state("main", LIGHTS, state, advanced=True)
    assert advanced.error == state.error and advanced.value == state.value  # every look is shown there
    # what a main socket is sent (the hub's per-viewer view) says the same
    assert h.publisher.views[LIGHTS]("main", False).error == main.error


# --------------------------------------------------------------------------- item 2: incomplete recalls
def _incomplete_recall(driver: SimDriver, unstopped: Sequence[str]) -> None:
    """Make ``driver.recall`` start the target and stop the group except ``unstopped``, then raise
    RecallIncomplete for those (an unresolvable member, or a socket that dropped mid-way)."""
    original = driver.recall

    async def recall(address: str, *, group: Sequence[str] = ()) -> None:
        await original(address, group=[g for g in group if g not in unstopped])
        raise RecallIncomplete("could not stop them", started=True, unstopped=unstopped)

    driver.recall = recall  # type: ignore[method-assign]


async def test_a_recall_that_could_not_stop_a_look_moves_the_state_and_warns(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness(publish_hz=0)
    lights = h.sim("lights")
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "off")).ok
    await h.settle()
    assert h.state(LIGHTS).status is Status.CONFIRMED
    _incomplete_recall(lights, ["/look/off"])

    result = await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")
    warning = "Look applied, but these could not be stopped: Off"
    assert result.ok and not result.noop and result.applied == "full" and result.error == warning
    assert result.state is not None and result.state.value == "full" and result.state.error == warning
    await h.settle()
    # Full confirms, but Off still reports running: never a clean CONFIRMED
    assert (h.state(LIGHTS).value, h.state(LIGHTS).status) == ("full", Status.PENDING)
    await h.advance(3.0)  # past the confirm and the settle window
    state = h.state(LIGHTS)
    assert (state.value, state.status, state.error) == (
        "full",
        Status.ERROR,
        "Previous look still running: Off",
    )

    await h.audit.drain()
    row = repo.query_audit(limit=1)[0]
    assert row.action == "control_command" and row.detail["value"] == "full"
    assert row.detail["warning"] == warning

    lights.inject_external("/look/off", False)  # someone stopped it (or it is reported stopped)
    await h.settle()
    state = h.state(LIGHTS)
    assert (state.value, state.status, state.error) == ("full", Status.CONFIRMED, None)


async def test_a_recall_that_started_nothing_still_fails_with_the_state_unchanged(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(publish_hz=0)
    lights = h.sim("lights")

    async def recall(address: str, *, group: Sequence[str] = ()) -> None:
        raise RecallIncomplete("nothing went out", started=False, unstopped=group)

    lights.recall = recall  # type: ignore[method-assign]
    result = await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")
    assert not result.ok and result.code == "device_error"
    assert h.state(LIGHTS).value is None


async def test_doubt_is_reported_until_feedback_or_a_complete_recall_clears_it(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(publish_hz=0)
    lights = h.sim("lights")
    original = lights.recall
    unstopped = "Look applied, but these could not be stopped: Off"
    _incomplete_recall(lights, ["/look/off"])
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    assert h.state(LIGHTS).status is Status.PENDING  # Full runs, but nothing says Off is stopped
    await h.advance(2.0)
    errors = [s for s in h.publisher.of(LIGHTS) if s.status is Status.ERROR]
    assert errors and errors[0].value == "full" and errors[0].error == unstopped
    # the expiry reads the feedback back: Off reports stopped, so the stage is clean after all
    state = h.state(LIGHTS)
    assert (state.value, state.status, state.error) == ("full", Status.CONFIRMED, None)

    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "half")).ok  # incomplete again
    await h.settle()
    assert h.state(LIGHTS).status is Status.PENDING
    lights.recall = original  # type: ignore[method-assign]
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok  # a complete recall
    await h.settle()
    state = h.state(LIGHTS)
    assert (state.value, state.status, state.error) == ("full", Status.CONFIRMED, None)


def fan_out_looks() -> Any:
    site = demo_site()
    controls = []
    for control in site.controls:
        if control.id == LIGHTS:
            options = tuple(
                Option(
                    key=o.key,
                    label=o.label,
                    bindings=(*o.bindings, Binding(device="audio", address=f"/snippet/{o.key}")),
                )
                for o in control.options
            )
            control = control.model_copy(update={"options": options})
        controls.append(control)
    return site.model_copy(update={"controls": tuple(controls)})


async def test_a_partial_fan_out_failure_is_a_visible_warning(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness(fan_out_looks(), publish_hz=0)
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "half")).ok
    await h.settle()
    h.sim("audio").set_online(False)  # the service has not seen the health event yet
    result = await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")
    assert result.ok and result.error == "Not sent to Audio console"
    assert result.state is not None and result.state.error == "Not sent to Audio console"
    await h.audit.drain()
    assert repo.query_audit(limit=1)[0].detail["warning"] == "Not sent to Audio console"
    # the audio console never got the stops: its looks stay in doubt until their feedback says they
    # stopped (Half reports stopped through its lighting feedback at once; Off only when read back)
    await h.settle()
    assert h.state(LIGHTS).status is Status.PENDING
    await h.advance(2.0)
    errors = [s for s in h.publisher.of(LIGHTS) if s.status is Status.ERROR]
    assert errors[-1].error == "Look applied, but these could not be stopped: Off"
    assert h.state(LIGHTS).status is Status.CONFIRMED  # the read-back says Off is stopped


async def test_a_binding_that_timed_out_next_to_a_delivered_one_is_not_acknowledged(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    """A fan-out where one binding was delivered and another timed out: the timed-out send may still
    land, so the warning says "Not acknowledged by", never "Not sent to" (kept for real failures)."""
    h = await make_harness(fan_out_looks(), publish_hz=0, send_timeout_s=1.0)
    hang = Hang(h.sim("audio"), "recall")
    task = asyncio.create_task(h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full"))
    await h.settle()
    await h.advance(1.0)
    result = await task
    assert result.ok and result.error == "Not acknowledged by Audio console"
    assert result.state is not None and result.state.error == "Not acknowledged by Audio console"
    await h.audit.drain()
    assert repo.query_audit(limit=1)[0].detail["warning"] == "Not acknowledged by Audio console"
    hang.release()
    await h.settle()
    # a real failure next to a timeout names both, each in its own words
    control = h.svc.site.control(LIGHTS)
    assert control is not None
    warning, _note = h.svc._send_warning(control, [], ["lights"], ["audio"])
    assert warning == "Not sent to Lighting. Not acknowledged by Audio console"


async def test_a_partial_level_fan_out_warns_and_still_confirms(make_harness: HarnessFactory) -> None:
    site = demo_site()
    controls = tuple(
        c.model_copy(update={"bindings": (*c.bindings, Binding(device="lights", address="/aux/mics"))})
        if c.id == MICS
        else c
        for c in site.controls
    )
    h = await make_harness(site.model_copy(update={"controls": controls}), publish_hz=0)
    h.sim("lights").set_online(False)
    result = await h.svc.command(user_actor(), MICS, CommandOp.SET, 0.3)
    assert result.ok and result.error == "Not sent to Lighting"
    await h.settle()
    state = h.state(MICS)
    assert (state.value, state.status, state.error) == (0.3, Status.CONFIRMED, None)


# --------------------------------------------------------------------------- item 3: re-apply
def test_drivers_declare_whether_a_recall_can_be_repeated() -> None:
    assert QlcWsDriver.idempotent_recall is True  # starting a running function is a no-op
    assert QlcOscDriver.idempotent_recall is False  # a second pulse toggles the look off
    assert X32Driver.idempotent_recall is False  # a scene load resets the console
    assert SimDriver("s", SimConfig()).idempotent_recall is True
    assert SimDriver("s", SimConfig(idempotent_recall=False)).idempotent_recall is False
    assert QlcOscDriver.recall_group_note and not QlcWsDriver.recall_group_note


async def test_a_repeat_select_re_applies_a_look_on_an_idempotent_driver(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(demo_site(lights=IDEMPOTENT), publish_hz=0)
    lights = h.sim("lights")
    assert LIGHTS in h.svc.reapply_controls() and STAGE not in h.svc.reapply_controls()
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    assert h.state(LIGHTS).status is Status.CONFIRMED
    lights.inject_external("/look/half", True)  # drift: another look came on at the desk
    await h.settle()
    assert h.state(LIGHTS).status is Status.ASSUMED and h.state(LIGHTS).value == "half"  # settling
    await h.advance(3.0)
    assert h.state(LIGHTS).status is Status.ERROR and h.state(LIGHTS).mixed

    again = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "half")
    assert again.ok and not again.noop  # shown (in error) but re-sent: it stops the others again
    await h.settle()
    state = h.state(LIGHTS)
    assert (state.value, state.status, state.error) == ("half", Status.CONFIRMED, None)
    assert lights.value("/look/full") is False

    repeat = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "half")
    assert repeat.ok and not repeat.noop  # confirmed and alone: still harmless to send again
    forced = await h.svc.command(panel_actor(elevated=True), LIGHTS, CommandOp.FORCE_SELECT, "half")
    assert forced.ok and not forced.noop and forced.error is None
    resent = await h.svc.resend(user_actor(), LIGHTS)
    assert resent.ok and not resent.noop
    assert [a for op, a, _ in sent(lights) if op == "recall"] == ["/look/full"] + ["/look/half"] * 4
    await h.settle()
    assert h.state(LIGHTS).status is Status.CONFIRMED


async def test_a_re_apply_that_changes_nothing_is_confirmed_from_what_is_known(
    make_harness: HarnessFactory,
) -> None:
    """A device that pushes nothing for a look that already runs (QLC+ for a running function): the
    confirm window ends with the look known to run alone, so it is CONFIRMED, not an error."""
    h = await make_harness(demo_site(lights=IDEMPOTENT), publish_hz=0)
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    h.sim("lights").set_drop_rate(1.0)  # nothing comes back this time
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    assert h.state(LIGHTS).status is Status.PENDING
    await h.advance(2.0)
    state = h.state(LIGHTS)
    assert (state.value, state.status, state.error) == ("full", Status.CONFIRMED, None)


async def test_a_mixed_driver_option_is_not_re_applied(make_harness: HarnessFactory) -> None:
    """Re-apply needs every command driver of the option to allow it."""
    site = demo_site(lights=IDEMPOTENT)
    controls = []
    for control in site.controls:
        if control.kind is ControlKind.SCENE_GROUP and control.id == LIGHTS:
            options = tuple(
                o.model_copy(update={"bindings": (*o.bindings, Binding(device="cmd", address=f"/x/{o.key}"))})
                if o.key == "full"
                else o
                for o in control.options
            )
            control = control.model_copy(update={"options": options})
        controls.append(control)
    h = await make_harness(site.model_copy(update={"controls": tuple(controls)}), publish_hz=0)
    assert LIGHTS not in h.svc.reapply_controls()
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).noop
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "half")).ok
    await h.settle()
    assert not (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "half")).noop


@pytest.mark.parametrize("op", [CommandOp.SELECT, CommandOp.FORCE_SELECT])
async def test_a_toggle_path_keeps_every_guard(make_harness: HarnessFactory, op: CommandOp) -> None:
    h = await make_harness(publish_hz=0)  # demo looks model QLC+ OSC Toggle buttons
    assert LIGHTS not in h.svc.reapply_controls()
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    assert (await h.svc.command(user_actor(), LIGHTS, op, "full")).noop
    assert len(sent(h.sim("lights"))) == 1


# --------------------------------------------------------------------------- end to end over qlcplus.ws
async def _until(predicate: Callable[[], bool], within: float = 5.0) -> None:
    """Poll in real time: the QLC+ simulator talks over a real localhost socket."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


async def test_a_ws_look_that_cannot_be_resolved_needs_setup_before_the_show(
    make_harness: HarnessFactory,
) -> None:
    """A look whose only binding is a command to a QLC+ function that no longer exists is reported when
    the driver connects (``command_points``), not when someone picks another look: the control is
    "Needs setup" from the start, and fixing the show file clears it."""
    sim = QlcWsSimulator(functions={1: "Full", 2: "Half"}, username=None, password=None)
    await sim.start()
    try:
        site = SiteConfig(
            devices=(Device(id="qlc", name="QLC+", driver="qlcplus.ws", config={"url": sim.url}),),
            controls=(
                Control(
                    id="looks",
                    kind=ControlKind.SCENE_GROUP,
                    label="Looks",
                    options=(
                        Option(
                            key="full",
                            label="Full",
                            bindings=(Binding(device="qlc", address="function:Full"),),
                        ),
                        Option(
                            key="half",
                            label="Half",
                            bindings=(Binding(device="qlc", address="function:Half"),),
                        ),
                        Option(
                            key="old",
                            label="Old look",
                            bindings=(
                                Binding(device="qlc", address="function:Renamed", role=BindingRole.COMMAND),
                            ),
                        ),
                    ),
                ),
            ),
        )
        h = await make_harness(site, publish_hz=0)
        await _until(lambda: h.svc.health()["qlc"].status is Health.ONLINE)
        await _until(lambda: "looks" in h.svc.broken())
        assert "no function named 'Renamed'" in h.svc.broken()["looks"]
        assert "binding_error" in [i.code for i in h.svc.report.issues if i.control_id == "looks"]
        assert sim.received.count("QLC+API|setFunctionStatus|1|1") == 0  # nothing was sent for it
        refused = await h.svc.command(user_actor(), "looks", CommandOp.SELECT, "full")
        assert not refused.ok and refused.code == "broken"
        sim.functions = {1: "Full", 2: "Half", 3: "Renamed"}  # the show file is fixed
        await h.svc.restart_device("qlc")  # (a reconnect or the next catalog refresh does the same)
        await _until(lambda: "looks" not in h.svc.broken())
    finally:
        await sim.stop()


# --------------------------------------------------------------------------- per-viewer wording (review)
async def test_an_ack_warning_names_only_the_looks_the_actor_may_see(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    """A recall that could not stop a look the actor's placement hides: the ack (and its state) say
    "another look"; the audit row, the stored state and admin callers keep the label."""
    site = with_panel(
        demo_site(),
        "main",
        Placement(control=LIGHTS, options=("full", "off")),
        Placement(control=LIGHTS, section=Section.ADVANCED),
    )
    h = await make_harness(site, publish_hz=0)
    lights = h.sim("lights")
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "half")).ok
    await h.settle()
    _incomplete_recall(lights, ["/look/half"])
    result = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")
    generic = "Look applied, but another look could not be stopped"
    assert result.ok and result.error == generic
    assert (
        result.state is not None and result.state.error == generic and "Half" not in repr(result.state.error)
    )
    assert h.state(LIGHTS).error == "Look applied, but these could not be stopped: Half"
    await h.audit.drain()
    assert (
        repo.query_audit(limit=1)[0].detail["warning"] == "Look applied, but these could not be stopped: Half"
    )
    # an actor that sees every look (the elevated advanced placement, an admin) gets the full text
    full = await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "off")
    assert full.error == "Look applied, but these could not be stopped: Half"


def test_look_notes_are_worded_per_viewer() -> None:
    from automation_server.core.looks import note_text, panel_view
    from automation_server.core.model import EVERY_LOOK, NO_LOOK, LookFilter
    from automation_server.core.state import ControlState, LookIssue, LookNote

    control = demo_site().control(LIGHTS)
    assert control is not None
    full_only = LookFilter.only({"full"})
    several = LookNote(LookIssue.SEVERAL_RUNNING, ("half", "full", "off"), extra="Not sent to Audio")
    assert note_text(control, several) == "Several looks running: Half, Full, Off. Not sent to Audio"
    assert (
        note_text(control, several, full_only)
        == "Several looks running: Full, other looks. Not sent to Audio"
    )
    assert note_text(control, several, NO_LOOK) == "Several looks running. Not sent to Audio"
    previous = LookNote(LookIssue.PREVIOUS_RUNNING, ("half",))
    assert note_text(control, previous, full_only) == "Previous look still running"
    unstopped = LookNote(LookIssue.UNSTOPPED, ("/look/x",))  # an address no option has: never shown
    assert note_text(control, unstopped) == "Look applied, but these could not be stopped: /look/x"
    assert note_text(control, unstopped, full_only) == "Look applied, but another look could not be stopped"
    state = ControlState(value="half", status=Status.ERROR, error="x", note=previous)
    view = panel_view(control, state, full_only)
    assert (view.value, view.other, view.error, view.mixed) == (
        None,
        True,
        "Previous look still running",
        True,
    )
    assert panel_view(control, state, EVERY_LOOK) == replace(state, error="Previous look still running: Half")


def test_a_look_filter_says_what_it_shows() -> None:
    """``LookFilter`` replaces the three meanings of a bare key set: every look, some, or none."""
    from automation_server.core.model import EVERY_LOOK, NO_LOOK, LookFilter

    assert EVERY_LOOK.shows_all and not EVERY_LOOK.fails_closed and EVERY_LOOK.allows("anything")
    assert NO_LOOK.fails_closed and not NO_LOOK.shows_all and not NO_LOOK.allows("full")
    some = LookFilter.only(["full", "off"])
    assert not some.shows_all and not some.fails_closed
    assert some.allows("full") and not some.allows("half") and some.keys == {"full", "off"}
    assert LookFilter.only([]) == NO_LOOK


# --------------------------------------------------------------------------- item 7: toggle hazard
async def test_a_running_look_that_is_not_shown_is_never_pulsed_on_a_toggle_path(
    make_harness: HarnessFactory,
) -> None:
    """ "Several looks running: Cool, Warm" on QLC+ OSC Toggle buttons, then someone taps Warm: Warm
    runs already, and a pulse would turn it **off**. Nothing is sent; the actor is told why."""
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)
    fb.inject_external("/fb/cool", True)
    await h.advance(3.0)
    assert (h.state(STAGE).value, h.state(STAGE).status) == ("cool", Status.ERROR)
    for op in (CommandOp.SELECT, CommandOp.FORCE_SELECT):
        result = await h.svc.command(user_actor(), STAGE, op, "warm")
        assert result.ok and result.noop and result.error == ALREADY_ON, op
    lobby = await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "warm")
    assert lobby.noop and lobby.error == ALREADY_ON
    assert sent(h.sim("cmd")) == []
    fb.inject_external("/fb/warm", False)  # once Warm is really off, selecting it sends again
    await h.settle()
    assert (await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "warm")).noop is False
    assert [a for _, a, _ in sent(h.sim("cmd"))] == ["/stage/warm"]


async def test_a_running_unshown_look_is_re_applied_where_that_is_harmless(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(demo_site(lights=IDEMPOTENT), publish_hz=0)
    lights = h.sim("lights")
    lights.inject_external("/look/full", True)
    lights.inject_external("/look/half", True)
    await h.advance(3.0)
    assert h.state(LIGHTS).value == "half"
    result = await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full")
    assert result.ok and not result.noop  # qlcplus.ws-like: starting it again stops the others
    await h.settle()
    assert (h.state(LIGHTS).value, h.state(LIGHTS).status) == ("full", Status.CONFIRMED)


# --------------------------------------------------------------------------- item 8: recall timeouts
async def test_a_recall_that_times_out_is_not_silent_and_its_late_outcome_applies(
    make_harness: HarnessFactory,
) -> None:
    h = await make_harness(publish_hz=0, send_timeout_s=1.0)
    lights = h.sim("lights")
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "off")).ok
    await h.settle()
    hang = Hang(lights, "recall")
    task = asyncio.create_task(h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full"))
    await h.settle()
    reads_before = len(lights.history)
    await h.advance(1.0)
    result = await task
    assert not result.ok and result.code == "device_error" and "not acknowledged" in (result.error or "")
    state = h.state(LIGHTS)
    assert (state.value, state.error) == ("off", NOT_ACKNOWLEDGED)  # said so, never silently unchanged
    assert len(lights.history) == reads_before  # reads are not commands: nothing else was sent
    hang.release()  # the device answers after all: the look went out
    await h.settle()
    state = h.state(LIGHTS)
    assert state.value == "full" and state.error is None
    assert state.status in (Status.PENDING, Status.CONFIRMED)
    await h.advance(2.0)
    assert (h.state(LIGHTS).value, h.state(LIGHTS).status) == ("full", Status.CONFIRMED)


async def test_a_late_recall_outcome_is_audited_like_the_command(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    """A recall that timed out wrote no audit row (the command failed); when it lands after all, the
    look it applied gets the row the command would have had: same actor and op, from the value shown
    when it was sent, with the warning "Applied after a timeout"."""
    h = await make_harness(publish_hz=0, send_timeout_s=1.0)
    lights = h.sim("lights")
    assert (await h.svc.command(user_actor(name="ann"), LIGHTS, CommandOp.SELECT, "off")).ok
    await h.settle()
    hang = Hang(lights, "recall")
    task = asyncio.create_task(h.svc.command(user_actor(name="ann"), LIGHTS, CommandOp.SELECT, "full"))
    await h.settle()
    await h.advance(1.0)
    assert not (await task).ok
    await h.audit.drain()
    assert [r.detail["value"] for r in repo.query_audit(limit=5) if r.action == "control_command"] == ["off"]
    hang.release()
    await h.settle()
    await h.audit.drain()
    row = repo.query_audit(limit=1)[0]
    assert (row.action, row.target, row.actor_id) == ("control_command", LIGHTS, "ann")
    assert (row.detail["op"], row.detail["from"], row.detail["value"]) == ("select", "off", "full")
    assert row.detail["warning"] == APPLIED_LATE == "Applied after a timeout"


async def test_a_fanned_out_late_recall_is_audited_once(make_harness: HarnessFactory, repo: Repo) -> None:
    """Both sends of a fan-out look time out and both land later: one tap, one audit row."""
    h = await make_harness(fan_out_looks(), publish_hz=0, send_timeout_s=1.0)
    hangs = [Hang(h.sim("lights"), "recall"), Hang(h.sim("audio"), "recall")]
    task = asyncio.create_task(h.svc.command(user_actor(name="ann"), LIGHTS, CommandOp.SELECT, "full"))
    await h.settle()
    await h.advance(1.0)
    assert not (await task).ok
    for hang in hangs:
        hang.release()
        await h.settle()
    await h.audit.drain()
    late = [r for r in repo.query_audit(limit=10) if r.detail.get("warning", "").startswith(APPLIED_LATE)]
    assert len(late) == 1 and late[0].detail["value"] == "full"


async def test_a_late_recall_outcome_never_overrides_a_newer_command(make_harness: HarnessFactory) -> None:
    h = await make_harness(publish_hz=0, send_timeout_s=1.0)
    lights = h.sim("lights")
    hang = Hang(lights, "recall")
    task = asyncio.create_task(h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full"))
    await h.settle()
    await h.advance(1.0)
    assert not (await task).ok
    assert h.state(LIGHTS).error == NOT_ACKNOWLEDGED
    lights.recall = type(lights).recall.__get__(lights)  # the device answers again
    assert (await h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "half")).ok
    hang.release()  # the old, timed-out recall finishes last
    await h.settle()
    await h.advance(3.0)
    # the device did run it (feedback shows whatever really runs), but it is not recorded as a command
    assert h.svc._scenes.commanded(LIGHTS) == "half"
    assert h.state(LIGHTS).error != NOT_ACKNOWLEDGED


async def test_a_late_failed_recall_clears_the_not_acknowledged_note(make_harness: HarnessFactory) -> None:
    h = await make_harness(publish_hz=0, send_timeout_s=1.0)
    lights = h.sim("lights")
    gate = asyncio.Event()

    async def recall(address: str, *, group: Sequence[str] = ()) -> None:
        await gate.wait()
        raise DeviceUnavailable("gone")

    lights.recall = recall  # type: ignore[method-assign]
    task = asyncio.create_task(h.svc.command(user_actor(), LIGHTS, CommandOp.SELECT, "full"))
    await h.settle()
    await h.advance(1.0)
    assert not (await task).ok and h.state(LIGHTS).error == NOT_ACKNOWLEDGED
    gate.set()
    await h.settle()
    assert (h.state(LIGHTS).value, h.state(LIGHTS).error) == (None, None)


async def test_a_settle_time_of_zero_reports_a_mix_at_once(make_harness: HarnessFactory) -> None:
    site = with_control(demo_site(), STAGE, params={"settle_s": 0.0})
    h = await make_harness(site, publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)
    fb.inject_external("/fb/cool", True)
    await h.settle()
    assert h.state(STAGE).status is Status.ERROR  # no crossfade allowance
    assert (await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "warm")).noop  # Warm runs (toggle)
    fb.inject_external("/fb/cool", False)
    await h.settle()
    assert (await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "cool")).ok
    fb.inject_external("/fb/cool", True)  # Warm keeps running: the confirm window alone decides
    await h.settle()
    await h.advance(2.0)
    assert (h.state(STAGE).status, h.state(STAGE).error) == (
        Status.ERROR,
        "Previous look still running: Warm",
    )


async def test_a_long_settle_time_keeps_a_select_pending_without_an_error(
    make_harness: HarnessFactory,
) -> None:
    site = with_control(demo_site(), STAGE, params={"settle_s": 8.0})
    h = await make_harness(site, publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)
    await h.settle()
    assert (await h.svc.command(panel_actor("lobby"), STAGE, CommandOp.SELECT, "cool")).ok
    fb.inject_external("/fb/cool", True)
    await h.advance(7.9)
    assert (h.state(STAGE).status, h.state(STAGE).error) == (Status.PENDING, None)
    fb.inject_external("/fb/warm", False)  # the slow fade finished in time: never an error
    await h.settle()
    assert h.state(STAGE).status is Status.CONFIRMED
    assert Status.ERROR not in h.publisher.statuses(STAGE)
