"""``core.reconcile``: reverse index, confirm timers, settle windows and point-event application (pure
logic)."""

from __future__ import annotations

from automation_server.clock import FakeClock
from automation_server.core.model import (
    Binding,
    BindingRole,
    Control,
    ControlKind,
    ControlParams,
    Device,
    Option,
    SiteConfig,
)
from automation_server.core.reconcile import (
    ConfirmTimers,
    ReverseIndex,
    SceneTracker,
    SettleWindows,
    apply_point_event,
    finite_float,
    point_value,
)
from automation_server.core.state import ControlState, LookIssue, LookNote, StateStore, Status
from automation_server.drivers.base import AddressKind, PointEvent


def site() -> SiteConfig:
    return SiteConfig(
        devices=(
            Device(id="osc", name="osc", driver="sim"),
            Device(id="ws", name="ws", driver="sim"),
            Device(id="x32", name="x32", driver="sim"),
        ),
        controls=(
            Control(
                id="lights",
                kind=ControlKind.SCENE_GROUP,
                label="Lights",
                options=tuple(
                    Option(
                        key=key,
                        label=key,
                        bindings=(
                            Binding(device="osc", address=f"/look/{key}", role=BindingRole.COMMAND),
                            Binding(device="ws", address=f"function:{key}", role=BindingRole.FEEDBACK),
                            Binding(device="ws", address=f"function:{key}-copy", role=BindingRole.FEEDBACK),
                        ),
                    )
                    for key in ("full", "off")
                ),
            ),
            Control(
                id="gm",
                kind=ControlKind.LEVEL,
                label="GM",
                bindings=(Binding(device="osc", address="/gm", role=BindingRole.COMMAND, min=0.2, max=0.8),),
            ),
            Control(
                id="vol",
                kind=ControlKind.LEVEL,
                label="Vol",
                bindings=(
                    Binding(device="x32", address="/main/st/mix/fader", min=0.0, max=0.5),
                    Binding(device="x32", address="/bus/01/mix/fader"),
                ),
            ),
            Control(
                id="mute",
                kind=ControlKind.MUTE,
                label="Mute",
                bindings=(Binding(device="x32", address="/main/st/mix/on"),),
            ),
            Control(
                id="mirror",
                kind=ControlKind.LEVEL,
                label="Mirror",
                bindings=(Binding(device="x32", address="/main/st/mix/fader"),),
            ),
        ),
    )


def test_reverse_index() -> None:
    index = ReverseIndex.build(site())
    refs = index.lookup("ws", "function:full")
    assert [(r.control_id, r.option_key, r.primary) for r in refs] == [("lights", "full", True)]
    assert [r.primary for r in index.lookup("ws", "function:full-copy")] == [False]
    assert index.lookup("osc", "/look/full") == ()  # command-only bindings are not read
    shared = index.lookup("x32", "/main/st/mix/fader")
    assert [(r.control_id, r.primary) for r in shared] == [("vol", True), ("mirror", True)]
    assert [r.primary for r in index.lookup("x32", "/bus/01/mix/fader")] == [False]
    assert index.watch_sets() == {
        "ws": {"function:full": AddressKind.RECALL, "function:off": AddressKind.RECALL},
        "x32": {"/main/st/mix/fader": AddressKind.LEVEL, "/main/st/mix/on": AddressKind.MUTE},
    }
    assert index.primary("lights", "off") is not None and index.primary("lights") is None
    assert index.primary("gm") is None
    lights = site().control("lights")
    assert lights is not None
    assert index.feedback_points(lights) == [("ws", "function:full"), ("ws", "function:off")]
    assert index.bound("osc", "/look/full") == {"lights"}
    assert index.device_controls("x32") == {"vol", "mute", "mirror"}
    assert index.device_controls("nope") == frozenset()


def test_broken_controls_are_not_indexed_but_still_bound() -> None:
    index = ReverseIndex.build(site(), broken=frozenset({"vol"}))
    assert [r.control_id for r in index.lookup("x32", "/main/st/mix/fader")] == ["mirror"]
    assert "vol" in index.bound("x32", "/main/st/mix/fader")
    assert "vol" in index.device_controls("x32")


async def test_confirm_timers() -> None:
    clock = FakeClock()
    timers = ConfirmTimers(clock, timeout_s=2.0)
    assert timers.next_deadline() is None and timers.expired() == []
    timers.arm("a")
    await clock.advance(1.0)
    timers.arm("b")
    await clock.advance(0.5)
    timers.arm("a")  # re-armed: now due after b
    assert "a" in timers and timers.next_deadline() == clock.monotonic() + 1.5
    await clock.advance(1.5)
    assert timers.expired() == ["b"]
    await clock.advance(0.5)
    assert timers.expired() == ["a"]
    timers.arm("c")
    timers.cancel("c")
    timers.arm("d")
    timers.retain(["x"])
    assert timers.next_deadline() is None


async def test_settle_windows() -> None:
    """A window opens on a select or on the first mix (``hold``), ends after ``settle_s`` and is then
    remembered until the group settles, so a mix that outlived it is never held again."""
    clock = FakeClock()
    opened: list[int] = []
    windows = SettleWindows(clock, on_open=lambda: opened.append(1))
    looks = Control(id="g", kind=ControlKind.SCENE_GROUP, label="G", params=ControlParams(settle_s=3.0))
    assert windows.next_deadline() is None and not windows.is_open("g")
    assert windows.hold(looks)  # the first mix opens the window and is held
    assert windows.is_open("g") and opened == [1]
    await clock.advance(2.0)
    assert windows.hold(looks)  # still inside it
    await clock.advance(1.0)
    assert windows.expired() == ["g"] and not windows.is_open("g")
    assert not windows.hold(looks)  # outlived the window: an error at once, never re-opened
    windows.close_if_settled(
        "g",
        ControlState(value="a", status=Status.ERROR, note=LookNote(LookIssue.SEVERAL_RUNNING, ("a", "b"))),
    )
    assert not windows.hold(looks)  # a mixed error is not settled
    windows.close_if_settled("g", ControlState(value="a", status=Status.CONFIRMED))
    assert windows.hold(looks) and opened == [1, 1]  # settled: the next mix gets a new window
    windows.open(looks.model_copy(update={"params": ControlParams(settle_s=0.0)}))  # 0: no window
    assert not windows.is_open("g") and windows.next_deadline() is None
    assert not windows.hold(looks.model_copy(update={"params": ControlParams(settle_s=0.0)}))
    windows.open(looks)
    windows.retain([])
    assert windows.next_deadline() is None and windows.hold(looks)  # forgotten: a fresh window


def test_scene_tracker() -> None:
    tracker = SceneTracker()
    tracker.report("s", "a", True)
    tracker.report("s", "b", True)
    assert tracker.latest("s") == "b"
    tracker.report("s", "b", False)
    assert tracker.latest("s") == "a"
    tracker.retain([])
    assert tracker.latest("s") is None
    tracker.report("s", "a", True)
    tracker.report("s", "gone", True)
    tracker.keep_options("s", {"a"})  # a reload removed "gone"
    assert tracker.latest("s") == "a"
    tracker.keep_options("other", {"a"})  # unknown group: nothing to do
    tracker.forget("s")
    assert tracker.latest("s") is None


def test_point_value() -> None:
    s = site()
    vol, mute, lights = s.control("vol"), s.control("mute"), s.control("lights")
    assert vol is not None and mute is not None and lights is not None
    b = vol.bindings[0]
    assert point_value(vol, b, 0.25) == 0.5  # inverse of min/max mapping
    assert point_value(vol, b, 9) == 1.0
    assert point_value(vol, b, True) is None and point_value(vol, b, float("nan")) is None
    assert point_value(mute, mute.bindings[0], 1) is True and point_value(mute, mute.bindings[0], "x") is None
    assert point_value(lights, b, 0) is False and point_value(lights, b, None) is None
    assert point_value(vol, b, 10**400) is None and point_value(mute, mute.bindings[0], 10**400) is None
    assert finite_float(3) == 3.0 and finite_float(True) is None and finite_float(float("inf")) is None


def test_apply_point_event_levels_and_scenes() -> None:
    s = site()
    clock = FakeClock()
    store = StateStore(clock)
    index = ReverseIndex.build(s)
    tracker = SceneTracker()
    changes = apply_point_event(store, index, PointEvent("x32", "/main/st/mix/fader", 0.25, True), site=s)
    assert [(cid, st.value, st.status) for cid, st in changes] == [
        ("vol", 0.5, Status.CONFIRMED),
        ("mirror", 0.25, Status.CONFIRMED),
    ]
    assert apply_point_event(store, index, PointEvent("x32", "/main/st/mix/fader", 0.25, True), site=s) == []
    assert apply_point_event(store, index, PointEvent("x32", "/bus/01/mix/fader", 0.9, True), site=s) == []

    def scene(address: str, value: bool) -> object:
        apply_point_event(store, index, PointEvent("ws", address, value, True), site=s, scenes=tracker)
        state = store.get("lights")
        return None if state is None else state.value

    assert scene("function:off", False) is None and store.get("lights") is None  # nothing to change
    assert scene("function:full", True) == "full"
    assert scene("function:off", True) == "off"
    assert scene("function:off", False) == "full"  # full still reports running
    assert scene("function:full", False) is None
    assert scene("function:full-copy", True) is None  # non-primary feedback is never applied


def test_unconfirmed_reports_only_fill_gaps() -> None:
    s = site()
    store = StateStore(FakeClock())
    index = ReverseIndex.build(s)
    event = PointEvent("x32", "/main/st/mix/on", True, False)
    [(_, state)] = apply_point_event(store, index, event, site=s)
    assert state.value is True and state.status is Status.ASSUMED
    store.apply("mute", status=Status.PENDING, value=False)
    assert apply_point_event(store, index, event, site=s) == []
    confirmed = PointEvent("x32", "/main/st/mix/on", True, True)
    [(_, state)] = apply_point_event(store, index, confirmed, site=s)
    assert state.status is Status.CONFIRMED and state.origin == "device" and state.error is None


def test_an_inactive_report_never_settles_a_pending_select() -> None:
    """While "full" is PENDING, a confirmed ``False`` for full (a resync racing the pulse) is "not yet":
    accepting it would clear the scene and let a second tap send a second (toggling) pulse."""
    s = site()
    store = StateStore(FakeClock())
    index = ReverseIndex.build(s)
    tracker = SceneTracker()
    store.apply("lights", value="full", status=Status.PENDING)
    event = PointEvent("ws", "function:full", False, True)
    assert apply_point_event(store, index, event, site=s, scenes=tracker) == []
    state = store.get("lights")
    assert state is not None and (state.value, state.status) == ("full", Status.PENDING)
    store.apply("lights", status=Status.ERROR)  # the confirm timer expired: now the report counts
    [(_, state)] = apply_point_event(store, index, event, site=s, scenes=tracker)
    assert (state.value, state.status) == (None, Status.CONFIRMED)
