"""BaseDriver defaults: NotSupported, change-only health events, task bookkeeping."""

from __future__ import annotations

import asyncio

import pytest

from automation_server.drivers.base import (
    AddressKind,
    BaseDriver,
    BindingErrorEvent,
    DeviceHealth,
    Driver,
    DriverContext,
    DriverEvent,
    EmptyConfig,
    Health,
    HealthEvent,
    InvalidAddress,
    NotSupported,
    PointEvent,
)


async def test_unsupported_operations_raise() -> None:
    driver = BaseDriver("d1", EmptyConfig())
    with pytest.raises(InvalidAddress):
        driver.check_address("/x", AddressKind.LEVEL)
    for call in (
        driver.set_level("/x", 0.5),
        driver.set_mute("/x", True),
        driver.read("/x"),
        driver.discover(),
    ):
        with pytest.raises(NotSupported):
            await call
    with pytest.raises(NotSupported):
        await driver.recall("/x")


async def test_events_and_health_changes() -> None:
    events: list[DriverEvent] = []
    driver = BaseDriver("d1", EmptyConfig())
    await driver.start(events.append)
    assert driver.health().status is Health.UNKNOWN
    assert driver._set_health(Health.ONLINE)
    assert not driver._set_health(Health.ONLINE)  # unchanged: no event
    assert driver._set_health(Health.DEGRADED, "no live updates")
    driver._emit_point("/main/st/mix/fader", 0.75)
    assert events == [
        HealthEvent("d1", DeviceHealth(Health.ONLINE)),
        HealthEvent("d1", driver.health()),
        PointEvent("d1", "/main/st/mix/fader", 0.75, True),
    ]
    driver.watch({"/a": AddressKind.LEVEL})
    assert dict(driver.watched) == {"/a": AddressKind.LEVEL}
    await driver.stop()


async def test_broken_sink_does_not_raise() -> None:
    def sink(event: DriverEvent) -> None:
        raise RuntimeError("boom")

    driver = BaseDriver("d1", EmptyConfig())
    await driver.start(sink)
    driver._emit_point("/a", 1.0)  # logged, not raised


async def test_spawned_tasks_are_cancelled_on_stop() -> None:
    driver = BaseDriver("d1", EmptyConfig())
    await driver.start(lambda e: None)
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.sleep(3600)

    task = driver._spawn(forever())
    await started.wait()
    await driver.stop()
    assert task.cancelled()


async def test_binding_errors_are_reported_and_cleared_on_change_only() -> None:
    events: list[DriverEvent] = []
    driver = BaseDriver("qlc", EmptyConfig())
    await driver.start(events.append)
    driver._emit_binding_error("function:Full", "two QLC+ functions are named 'Full'")
    driver._emit_binding_error("function:Full", "two QLC+ functions are named 'Full'")  # unchanged
    assert dict(driver.binding_errors) == {"function:Full": "two QLC+ functions are named 'Full'"}
    driver._emit_binding_error("function:Full", None)
    driver._emit_binding_error("function:Full", None)  # already clear
    assert events == [
        BindingErrorEvent("qlc", "function:Full", "two QLC+ functions are named 'Full'"),
        BindingErrorEvent("qlc", "function:Full", None),
    ]
    assert driver.binding_errors == {}


def test_driver_context_never_shows_the_secret() -> None:
    ctx = DriverContext(secret="hunter2-value")
    assert "hunter2-value" not in repr(ctx)
    assert ctx.secret == "hunter2-value"


def test_base_driver_satisfies_the_protocol() -> None:
    driver = BaseDriver("d1", EmptyConfig())
    assert isinstance(driver, Driver)
    driver.sibling_health_changed("other", DeviceHealth(Health.ONLINE))  # default: ignored
