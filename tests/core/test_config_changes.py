"""Configuration changes while the service runs: reload, "Apply" (``restart_device``), overlapping
changes, and what they do to runtime state (rebinds, PENDING controls, remembered values, caps)."""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from tests.core.support import (
    BRIGHTNESS,
    LIGHTS,
    MUTE,
    STAGE,
    VOLUME,
    HarnessFactory,
    demo_site,
    panel_actor,
    sent,
    user_actor,
    wait_for,
    with_control,
    with_device,
)

from automation_server.auth.secrets import SecretStore
from automation_server.core.model import Binding, CommandOp, ControlKind, Option, SiteConfig
from automation_server.core.state import Status
from automation_server.db.repo import Repo
from automation_server.drivers.base import (
    AddressKind,
    BindingErrorEvent,
    Capability,
    Health,
    InvalidAddress,
)
from automation_server.drivers.registry import DriverRegistry, load_registry
from automation_server.drivers.sim import SimDriver


class StrictSim(SimDriver):
    """A sim whose address allowlist accepts nothing (like a strict real driver)."""

    kind: ClassVar[str] = "strict"

    def check_address(self, address: str, kind: AddressKind) -> None:
        raise InvalidAddress(f"strict: {address!r} not allowlisted")


class MuteOnly(SimDriver):
    kind: ClassVar[str] = "mute.only"
    base_capabilities: ClassVar[Capability] = Capability.MUTE | Capability.READ | Capability.HEALTH


class LazySim(SimDriver):
    """A sim that, like a real network driver, reports nothing (UNKNOWN) and refuses commands until
    :meth:`connect` — then goes straight to ONLINE."""

    kind: ClassVar[str] = "lazy"
    connected = False

    def _answering(self) -> bool:
        return super()._answering() and self.connected

    def _refresh_health(self) -> None:
        if self.connected:
            super()._refresh_health()

    def connect(self) -> None:
        self.connected = True
        self._refresh_health()


@pytest.fixture
def registry() -> DriverRegistry:
    registry = load_registry(include_entry_points=False)
    registry.register("strict", StrictSim)
    registry.register("mute.only", MuteOnly)
    registry.register("lazy", LazySim)
    return registry


def looks_on(device: str, prefix: str, keys: tuple[str, ...] = ("full", "half", "off")) -> tuple[Option, ...]:
    return tuple(
        Option(key=key, label=key.title(), bindings=(Binding(device=device, address=f"{prefix}{key}"),))
        for key in keys
    )


# --------------------------------------------------------------------------- hard_max is absolute
def capped_brightness(site: SiteConfig, hard_max: float) -> SiteConfig:
    return with_control(site, BRIGHTNESS, params={"hard_max": hard_max})


async def test_reassert_never_exceeds_a_lowered_hard_max(make_harness: HarnessFactory, repo: Repo) -> None:
    h = await make_harness()
    assert (await h.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.9)).ok
    repo.replace_site(capped_brightness(demo_site(), 0.5))
    await h.svc.reload()
    lights = h.sim("lights")
    lights.set_online(False)
    await h.settle()
    lights.set_online(True)
    await h.settle()
    assert sent(lights, "/master") == [("level", "/master", 0.9), ("level", "/master", 0.5)]
    assert h.state(BRIGHTNESS).value == 0.5
    resend = await h.svc.resend(user_actor(), BRIGHTNESS)
    assert resend.ok and resend.applied == 0.5


async def test_remembered_values_respect_a_lowered_hard_max_after_a_restart(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    first = await make_harness()
    assert (await first.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.9)).ok
    await wait_for(lambda: repo.get_control_memory(BRIGHTNESS) == 0.9)
    await first.stop()
    repo.replace_site(capped_brightness(demo_site(), 0.5))
    second = await make_harness(write_site=False, start=False)
    state = second.state(BRIGHTNESS)
    assert (state.value, state.status) == (0.5, Status.ASSUMED)  # never shown above the cap
    await second.start()
    assert sent(second.sim("lights"), "/master") == [("level", "/master", 0.5)]


# --------------------------------------------------------------------------- PENDING never gets stuck
async def test_a_pending_control_that_breaks_is_settled_and_recovers(make_harness: HarnessFactory) -> None:
    """Tap "Warm", then the feedback driver reports the function missing; once it is fixed the
    control must accept the tap again (not answer noop forever)."""
    h = await make_harness(publish_hz=0)
    lobby = panel_actor("lobby")
    assert (await h.svc.command(lobby, STAGE, CommandOp.SELECT, "warm")).ok
    assert h.state(STAGE).status is Status.PENDING  # cmd sends, fb has not reported yet
    h.svc.on_driver_event(BindingErrorEvent("fb", "/fb/warm", "function 'Warm' not found"))
    await h.settle()
    state = h.state(STAGE)
    assert state.status is Status.ERROR and state.error == "stage.looks: function 'Warm' not found"
    h.svc.on_driver_event(BindingErrorEvent("fb", "/fb/warm", None))
    await h.settle()  # cleared: the feedback points are read back
    state = h.state(STAGE)
    assert state.error is None and state.status is Status.CONFIRMED and state.value is None
    await h.advance(30.0)
    again = await h.svc.command(lobby, STAGE, CommandOp.SELECT, "warm")
    assert again.ok and not again.noop
    assert sent(h.sim("cmd")) == [("recall", "/stage/warm", True)] * 2


async def test_a_pending_control_broken_by_a_reload_is_settled_and_recovers(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    site = demo_site(lights={"drop_rate": 1.0})
    h = await make_harness(site, publish_hz=0)
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    assert h.state(LIGHTS).status is Status.PENDING
    repo.replace_site(with_device(site, "lights", enabled=False))  # every command device disabled
    await h.svc.reload()
    assert h.svc.broken()[LIGHTS].endswith("every command binding is on a disabled device ('lights')")
    assert h.state(LIGHTS).status is Status.ERROR
    repo.replace_site(demo_site())
    await h.svc.reload()
    await h.settle()
    assert h.state(LIGHTS).status is Status.CONFIRMED and h.state(LIGHTS).value is None
    again = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")
    assert again.ok and not again.noop
    assert sent(h.sim("lights")) == [("recall", "/look/full", True)]  # on the new driver instance


# --------------------------------------------------------------------------- rebinding
async def test_rebinding_resets_the_state_and_reads_the_new_points(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness()
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    assert h.state(LIGHTS).status is Status.CONFIRMED and h.state(LIGHTS).value == "full"
    audio = h.sim("audio")
    audio.inject_external("/snippet/half", True)  # what the new device really runs
    repo.replace_site(with_control(demo_site(), LIGHTS, options=looks_on("audio", "/snippet/")))
    await h.svc.reload()
    await h.settle()
    state = h.state(LIGHTS)
    assert (state.value, state.status) == ("half", Status.CONFIRMED)  # read from the new points
    result = await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")
    assert result.ok and not result.noop
    assert sent(audio, "/snippet/full") == [("recall", "/snippet/full", True)]


async def test_a_removed_option_never_comes_back_as_the_value(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness()
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "half")).ok
    await h.settle()
    repo.replace_site(
        with_control(demo_site(), LIGHTS, options=looks_on("lights", "/look/", ("full", "off")))
    )
    await h.svc.reload()
    await h.settle()
    lights = h.sim("lights")
    lights.inject_external("/look/full", True)
    await h.settle()
    lights.inject_external("/look/full", False)
    await h.settle()
    assert h.state(LIGHTS).value is None  # never the removed "half"


async def test_a_redefined_control_keeps_no_value_of_its_old_kind(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness()
    assert (await h.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.4)).ok
    site = with_control(
        demo_site(),
        BRIGHTNESS,
        kind=ControlKind.MUTE,
        bindings=(Binding(device="lights", address="/master/on"),),
    )
    repo.replace_site(site)
    await h.svc.reload()
    await h.settle()
    assert h.state(BRIGHTNESS).value is False  # read back as a mute, not 0.4
    resend = await h.svc.resend(user_actor(), BRIGHTNESS)  # the old 0.4 is forgotten, not re-sent
    assert resend.ok and resend.applied is False
    assert sent(h.sim("lights"), "/master/on") == [("mute", "/master/on", False)]


# --------------------------------------------------------------------------- reload recovers devices
async def test_reload_retries_a_device_whose_secret_was_missing(
    make_harness: HarnessFactory, repo: Repo, secrets_store: SecretStore
) -> None:
    site = with_device(demo_site(), "audio", secret="file:audio_pw")
    h = await make_harness(site)
    assert h.svc.health()["audio"].status is Health.ERROR and not h.state(VOLUME).available
    secrets_store.write("audio_pw", "provisioned")
    await h.svc.reload()
    await h.settle()
    assert h.svc.health()["audio"].status is Health.ONLINE and h.state(VOLUME).available
    assert h.svc.report.ok
    assert (await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.3)).ok


# --------------------------------------------------------------------------- "Apply" re-validates
async def test_restart_device_revalidates_against_the_new_driver(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    h = await make_harness()
    device = repo.get_device("audio")
    assert device is not None
    repo.upsert_device(device.model_copy(update={"driver": "strict"}))
    await h.svc.restart_device("audio")
    broken = h.svc.broken()
    assert "not allowlisted" in broken[VOLUME]
    assert h.state(VOLUME).error == broken[VOLUME] and not h.state(VOLUME).available
    assert (await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.5)).code == "broken"
    strict = h.sim("audio")
    assert isinstance(strict, StrictSim) and sent(strict) == []
    assert strict.watched == {}  # nothing its allowlist refused is watched either
    assert "main" in h.publisher.reloads  # a placed control's broken state changed
    repo.upsert_device(device.model_copy(update={"driver": "mute.only"}))
    await h.svc.restart_device("audio")
    broken = h.svc.broken()
    assert "cannot level" in broken[VOLUME] and MUTE not in broken
    repo.upsert_device(device)
    await h.svc.restart_device("audio")
    assert h.svc.broken() == {} and h.state(VOLUME).available
    assert (await h.svc.command(user_actor(), VOLUME, CommandOp.SET, 0.5)).ok


async def test_enabling_a_device_through_apply_validates_its_bindings(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    site = with_device(demo_site(), "audio", enabled=False)
    h = await make_harness(site)
    assert VOLUME in h.svc.broken() and h.svc.health()["audio"].status is Health.DISABLED
    device = repo.get_device("audio")
    assert device is not None
    repo.upsert_device(device.model_copy(update={"enabled": True, "driver": "strict"}))
    await h.svc.restart_device("audio")
    assert "not allowlisted" in h.svc.broken()[VOLUME]  # checked before anything is routed to it


# --------------------------------------------------------------------------- overlapping changes
async def test_overlapping_configuration_changes_are_serialized(make_harness: HarnessFactory) -> None:
    h = await make_harness()
    site_a = demo_site(lights={"latency_ms": 100})
    site_b = demo_site(lights={"latency_ms": 200})
    await asyncio.gather(h.svc.apply_site(site_a), h.svc.apply_site(site_b), h.svc.restart_device("audio"))
    assert h.svc.site.device("lights") == site_b.devices[0]
    assert h.sim("lights").latency_ms == 200
    assert set(h.devices.drivers()) == {"lights", "audio", "cmd", "fb"}


async def test_a_late_online_from_a_replaced_driver_never_stands_in_for_the_new_one(
    make_harness: HarnessFactory, repo: Repo
) -> None:
    """The old driver's ONLINE (queued before the restart) must not use up the came-online re-assert
    that belongs to the new driver once it really connects."""
    h = await make_harness()
    assert (await h.svc.command(user_actor(), BRIGHTNESS, CommandOp.SET, 0.6)).ok
    assert h.task is not None
    h.task.cancel()  # pause the pump so the old driver's events are still queued at the restart
    await asyncio.gather(h.task, return_exceptions=True)
    old = h.sim("lights")
    old.set_online(False)
    old.set_online(True)  # queued, tagged with the old instance
    device = repo.get_device("lights")
    assert device is not None
    repo.upsert_device(device.model_copy(update={"driver": "lazy"}))
    await h.svc.restart_device("lights")
    new = h.sim("lights")
    assert isinstance(new, LazySim) and new is not old
    h.task = asyncio.create_task(h.svc.run())
    await h.settle()
    assert h.svc.health()["lights"].status is Health.UNKNOWN  # the old ONLINE was not adopted
    new.connect()
    await h.settle()
    assert sent(new, "/master") == [("level", "/master", 0.6)]  # re-asserted once it really connected


# --------------------------------------------------------------------------- reassert_on and scenes
async def test_reassert_on_never_re_pulses_a_scene_group(make_harness: HarnessFactory, repo: Repo) -> None:
    site = with_control(demo_site(), LIGHTS, params={"reassert_on": ("lights",)})
    h = await make_harness(site)
    assert "reassert_scene_group" in [i.code for i in h.svc.report.warnings]
    assert (await h.svc.command(panel_actor(), LIGHTS, CommandOp.SELECT, "full")).ok
    await h.settle()
    lights = h.sim("lights")
    lights.set_online(False)
    await h.settle()
    lights.set_online(True)
    await h.settle()
    assert sent(lights, "/look/full") == [("recall", "/look/full", True)]  # one pulse, never two
    await h.stop()
    assert repo.get_control_memory(LIGHTS) is None
