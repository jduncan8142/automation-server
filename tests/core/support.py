"""Helpers for the service-level tests: a real ``ControlService`` on SQLite with ``sim`` devices.

- :func:`demo_site` builds a small site: a scene group and a mute/volume pair on two sim devices, a
  command-only brightness level with ``reassert_on``, an advanced-only level, and a QLC+-like pair of
  devices (``cmd`` sends, ``fb`` reports, ``cmd.health_from = "fb"``). The looks' command devices
  (``lights``, ``cmd``) model QLC+ OSC Toggle buttons (``idempotent_recall = false``: an active look is
  never re-sent); pass ``lights={"idempotent_recall": True}`` for a ``qlcplus.ws``-like path.
- :class:`Harness` wires repo → DeviceManager → StateStore → ControlService with a
  :class:`RecordingPublisher`, starts the drivers and the event pump, and offers helpers to let the pump
  run (:meth:`Harness.settle`) and to move time (:meth:`Harness.advance`). The ``make_harness``
  fixture (``conftest.py``) builds them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from automation_server.audit import AuditLog
from automation_server.auth.permissions import Permission
from automation_server.clock import FakeClock
from automation_server.core.controls import Actor, ActorKind, ControlService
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
    Section,
    SiteConfig,
    Theme,
)
from automation_server.core.state import ControlState, StateStore, Status
from automation_server.db.repo import Repo
from automation_server.drivers.base import DeviceHealth
from automation_server.drivers.manager import DeviceManager
from automation_server.drivers.sim import SimDriver

# --------------------------------------------------------------------------- site
VOLUME = "room.volume"
MUTE = "room.mute"
LIGHTS = "room.lights"
BRIGHTNESS = "room.brightness"
MICS = "room.mics"
STAGE = "stage.looks"


def sim(device_id: str, name: str | None = None, **config: Any) -> Device:
    return Device(id=device_id, name=name or device_id.title(), driver="sim", config=config)


def demo_site(
    *, audio: Mapping[str, Any] | None = None, lights: Mapping[str, Any] | None = None
) -> SiteConfig:
    looks = tuple(
        Option(key=key, label=key.title(), bindings=(Binding(device="lights", address=f"/look/{key}"),))
        for key in ("full", "half", "off")
    )
    stage = tuple(
        Option(
            key=key,
            label=key.title(),
            bindings=(
                Binding(device="cmd", address=f"/stage/{key}", role=BindingRole.COMMAND),
                Binding(device="fb", address=f"/fb/{key}", role=BindingRole.FEEDBACK),
            ),
        )
        for key in ("warm", "cool")
    )
    controls = (
        Control(id=LIGHTS, kind=ControlKind.SCENE_GROUP, label="Lights", options=looks),
        Control(
            id=BRIGHTNESS,
            kind=ControlKind.LEVEL,
            label="Brightness",
            params=ControlParams(reassert_on=("lights",)),
            bindings=(Binding(device="lights", address="/master", role=BindingRole.COMMAND),),
        ),
        Control(
            id=VOLUME,
            kind=ControlKind.LEVEL,
            label="Volume",
            params=ControlParams(hard_max=0.9),
            bindings=(Binding(device="audio", address="/main/st/mix/fader"),),
        ),
        Control(
            id=MUTE,
            kind=ControlKind.MUTE,
            label="Mute",
            bindings=(Binding(device="audio", address="/main/st/mix/on"),),
        ),
        Control(
            id=MICS,
            kind=ControlKind.LEVEL,
            label="Mics",
            bindings=(Binding(device="audio", address="/dca/1/fader"),),
        ),
        Control(id=STAGE, kind=ControlKind.SCENE_GROUP, label="Stage", options=stage),
    )
    panels = (
        Panel(
            slug="main",
            name="Main",
            placements=(
                Placement(control=LIGHTS),
                Placement(control=VOLUME, mute=MUTE, max_level=0.75, position=1),
                Placement(control=LIGHTS, section=Section.ADVANCED),
                Placement(control=BRIGHTNESS, section=Section.ADVANCED, position=1),
                Placement(control=VOLUME, section=Section.ADVANCED, mute=MUTE, max_level=0.875, position=2),
                Placement(control=MICS, section=Section.ADVANCED, max_level=0.6, position=3),
            ),
        ),
        Panel(slug="lobby", name="Lobby", placements=(Placement(control=STAGE),)),
    )
    devices = (
        sim("lights", "Lighting", **{"idempotent_recall": False, **(lights or {})}),
        sim("audio", "Audio console", **(audio or {})),
        sim("cmd", "Stage commands", health_from="fb", idempotent_recall=False),
        sim("fb", "Stage feedback"),
    )
    return SiteConfig(devices=devices, controls=controls, panels=panels)


# --------------------------------------------------------------------------- actors
def panel_actor(slug: str = "main", *, elevated: bool = False, conn: str = "c1") -> Actor:
    return Actor(ActorKind.PANEL, conn_id=conn, panel_id=1, panel_slug=slug, elevated=elevated)


def user_actor(*perms: Permission, slug: str | None = None, name: str = "op") -> Actor:
    permissions = frozenset(perms) if perms else frozenset({Permission.CONTROLS_OPERATE})
    return Actor(ActorKind.USER, conn_id=f"u-{name}", user_id=1, username=name, panel_slug=slug,
                 permissions=permissions)  # fmt: skip


# --------------------------------------------------------------------------- publisher
@dataclass
class RecordingPublisher:
    """``core.controls.Publisher`` that records every call."""

    states: list[tuple[str, ControlState]] = field(default_factory=list)
    health: list[tuple[str, DeviceHealth]] = field(default_factory=list)
    reloads: list[str | None] = field(default_factory=list)
    themes: list[tuple[str, Theme]] = field(default_factory=list)
    routes: dict[str, frozenset[str]] = field(default_factory=dict)
    advanced_only: dict[str, frozenset[str]] = field(default_factory=dict)
    devices: dict[str, frozenset[str]] = field(default_factory=dict)
    broken_published: set[str] = field(default_factory=set)
    views: dict[str, Callable[[str, bool], ControlState]] = field(default_factory=dict)
    """The last panel view callable per control (scene groups)."""

    def publish_state(
        self,
        control_id: str,
        state: ControlState,
        *,
        broken: bool = False,
        view: Callable[[str, bool], ControlState] | None = None,
    ) -> None:
        self.states.append((control_id, replace(state)))
        if view is not None:
            self.views[control_id] = view
        if broken:
            self.broken_published.add(control_id)

    def publish_health(self, device_id: str, health: DeviceHealth) -> None:
        self.health.append((device_id, health))

    def publish_reload(self, panel_slug: str | None = None) -> None:
        self.reloads.append(panel_slug)

    def publish_theme(self, panel_slug: str, mode: Theme) -> None:
        self.themes.append((panel_slug, mode))

    def set_panel_controls(
        self,
        routes: Mapping[str, frozenset[str]],
        *,
        advanced_only: Mapping[str, frozenset[str]] | None = None,
        devices: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        self.routes = dict(routes)
        self.advanced_only = dict(advanced_only or {})
        self.devices = dict(devices or {})

    def of(self, control_id: str) -> list[ControlState]:
        return [s for cid, s in self.states if cid == control_id]

    def statuses(self, control_id: str) -> list[Status]:
        return [s.status for s in self.of(control_id)]

    def health_of(self, device_id: str) -> list[DeviceHealth]:
        return [h for did, h in self.health if did == device_id]

    def clear(self) -> None:
        self.states.clear()
        self.health.clear()
        self.reloads.clear()
        self.themes.clear()


# --------------------------------------------------------------------------- harness
@dataclass
class Harness:
    clock: FakeClock
    repo: Repo
    devices: DeviceManager
    store: StateStore
    publisher: RecordingPublisher
    audit: AuditLog
    svc: ControlService
    task: asyncio.Task[None] | None = None

    def sim(self, device_id: str) -> SimDriver:
        driver = self.devices.get(device_id)
        assert isinstance(driver, SimDriver), device_id
        return driver

    def state(self, control_id: str) -> ControlState:
        state = self.store.get(control_id)
        assert state is not None, control_id
        return state

    async def settle(self, rounds: int = 30) -> None:
        """Let the pump and helper tasks run (no clock movement)."""
        for _ in range(rounds):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        await self.clock.advance(seconds)
        await self.settle()

    async def start(self) -> None:
        await self.devices.start_all(sink=self.svc.on_driver_event)
        self.task = asyncio.create_task(self.svc.run())
        await self.settle()

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        await self.devices.stop_all()


async def wait_for(predicate: Callable[[], bool], *, within: float = 2.0) -> None:
    """Poll in real time (for work done in worker threads, e.g. DB writes)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


HarnessFactory = Callable[..., Awaitable[Harness]]
"""``make_harness(site=None, *, start=True, write_site=True, **ControlService options)``."""


def sent(driver: SimDriver, address: str | None = None) -> list[tuple[str, str, Any]]:
    """The commands a sim device received, as ``(op, address, value)`` tuples."""
    return [(c.op, c.address, c.value) for c in driver.history if address is None or c.address == address]


def with_control(site: SiteConfig, control_id: str, **updates: Any) -> SiteConfig:
    """``site`` with one control's fields replaced (``params=`` takes a dict of param updates)."""
    controls = []
    for control in site.controls:
        if control.id == control_id:
            fields = dict(updates)
            if isinstance(fields.get("params"), dict):
                fields["params"] = control.params.model_copy(update=fields["params"])
            control = control.model_copy(update=fields)
        controls.append(control)
    return SiteConfig.model_validate(site.model_copy(update={"controls": tuple(controls)}).model_dump())


def with_device(site: SiteConfig, device_id: str, **updates: Any) -> SiteConfig:
    """``site`` with one device's fields replaced."""
    devices = tuple(d.model_copy(update=updates) if d.id == device_id else d for d in site.devices)
    return SiteConfig.model_validate(site.model_copy(update={"devices": devices}).model_dump())


def with_panel(site: SiteConfig, slug: str, *placements: Placement) -> SiteConfig:
    """``site`` with one panel's placements replaced."""
    panels = tuple(
        p.model_copy(update={"placements": placements}) if p.slug == slug else p for p in site.panels
    )
    return SiteConfig.model_validate(site.model_copy(update={"panels": panels}).model_dump())


@dataclass
class Hang:
    """Makes one sim method hang until :meth:`release` (a device that stopped answering)."""

    driver: SimDriver
    method: str
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    finished: int = 0

    def __post_init__(self) -> None:
        original = getattr(self.driver, self.method)

        async def hung(*args: Any, **kwargs: Any) -> None:
            self.calls.append(args)
            await self.gate.wait()
            await original(*args, **kwargs)
            self.finished += 1

        setattr(self.driver, self.method, hung)

    def release(self) -> None:
        self.gate.set()
