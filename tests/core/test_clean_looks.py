"""Applying a look cleanly (issue #13 part 2): mixed looks are reported, incomplete recalls are never
silent, and looks on drivers with ``idempotent_recall`` can be re-applied from the main screen."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from tests.core.support import (
    LIGHTS,
    MICS,
    STAGE,
    HarnessFactory,
    demo_site,
    panel_actor,
    sent,
    user_actor,
)

from automation_server.core.controls import ALREADY_CONFIRMED
from automation_server.core.model import (
    Binding,
    BindingRole,
    CommandOp,
    Control,
    ControlKind,
    Device,
    Option,
    SiteConfig,
)
from automation_server.core.state import Status
from automation_server.db.repo import Repo
from automation_server.drivers.base import Health, RecallIncomplete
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
    the confirm window is an ERROR naming it, which heals once it reports stopped."""
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)  # "Warm" runs (started at the desk)
    await h.settle()
    assert (h.state(STAGE).value, h.state(STAGE).status) == ("warm", Status.CONFIRMED)

    assert (await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "cool")).ok
    fb.inject_external("/fb/cool", True)  # the target runs, but Warm still does (a long fade-out)
    await h.settle()
    assert (h.state(STAGE).value, h.state(STAGE).status) == ("cool", Status.PENDING)
    await h.advance(2.0)  # the confirm window ends with Warm still running
    state = h.state(STAGE)
    assert (state.value, state.status) == ("cool", Status.ERROR)
    assert state.error == "Previous look still running: Warm"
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
    h = await make_harness(publish_hz=0)
    fb = h.sim("fb")
    fb.inject_external("/fb/warm", True)
    fb.inject_external("/fb/cool", True)  # a second look pressed at the desk: the newest is shown
    await h.settle()
    state = h.state(STAGE)
    assert (state.value, state.status) == ("cool", Status.ERROR)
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
    assert h.state(STAGE).status is Status.ERROR
    again = await h.svc.command(user_actor(), STAGE, CommandOp.SELECT, "cool")
    assert again.ok and again.noop
    forced = await h.svc.command(user_actor(), STAGE, CommandOp.FORCE_SELECT, "cool")
    assert forced.noop and forced.error == ALREADY_CONFIRMED
    assert (await h.svc.resend(user_actor(), STAGE)).noop
    assert sent(h.sim("cmd")) == []
    assert STAGE not in h.svc.reapply_controls()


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
    await h.advance(2.0)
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
    assert h.state(LIGHTS).status is Status.ERROR and h.state(LIGHTS).value == "half"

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


async def test_a_ws_recall_with_an_unresolvable_member_warns_and_needs_setup(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    """A look whose only binding is a command to a QLC+ function that no longer exists: choosing another
    look still starts it and stops the rest, the service records the new look with a warning, and the
    missing function becomes a binding error ("Needs setup"), like a watched one."""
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
        assert "looks" in h.svc.reapply_controls()
        await sim.external_set_function(2, True)
        await _until(lambda: h.state("looks").value == "half")

        result = await h.svc.command(user_actor(), "looks", CommandOp.SELECT, "full")
        warning = "Look applied, but these could not be stopped: Old look"
        assert result.ok and result.error == warning and result.state is not None
        assert result.state.value == "full" and result.state.error == warning
        await _until(lambda: sim.running == {1})  # Full started, Half stopped
        assert sim.received[-2:] == ["QLC+API|setFunctionStatus|1|1", "QLC+API|setFunctionStatus|2|0"]
        await _until(lambda: "looks" in h.svc.broken())
        assert "no function named 'Renamed'" in h.svc.broken()["looks"]
        assert "binding_error" in [i.code for i in h.svc.report.issues if i.control_id == "looks"]
        await h.audit.drain()
        assert repo.query_audit(limit=1)[0].detail["warning"] == warning
    finally:
        await sim.stop()
