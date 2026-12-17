"""The engine as the lifespan wires it: demo instance, real clock, sim devices, hub routes."""

from __future__ import annotations

import time
from collections.abc import Callable

from fastapi.testclient import TestClient

from automation_server.core.controls import Actor, ActorKind
from automation_server.core.model import CommandOp, Section
from automation_server.core.state import Status
from automation_server.drivers.base import Health
from automation_server.services import Services


def services_of(client: TestClient) -> Services:
    """The lifespan's services (TestClient keeps the lifespan state in ``app_state``)."""
    return client.app_state["services"]


def eventually(predicate: Callable[[], bool], *, within: float = 2.0) -> bool:
    deadline = time.monotonic() + within
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_demo_instance_runs_commands_end_to_end(client: TestClient) -> None:
    svc = services_of(client)
    controls = svc.controls
    portal = client.portal
    assert portal is not None
    assert controls.broken() == {} and controls.report.ok
    assert eventually(lambda: {h.status for h in controls.health().values()} == {Health.ONLINE})

    panel = Actor(ActorKind.PANEL, conn_id="c1", panel_slug="main")
    result = portal.call(controls.command, panel, "room.volume", CommandOp.SET, 1.0)
    assert result.ok and result.applied == 0.75  # the demo main-section cap
    assert eventually(lambda: controls.snapshot()["room.volume"].status is Status.CONFIRMED)
    assert controls.snapshot()["room.volume"].value == 0.75

    lights = portal.call(controls.command, panel, "room.lights", CommandOp.SELECT, "full")
    assert lights.ok and lights.state is not None and lights.state.status is Status.PENDING
    assert eventually(lambda: controls.snapshot()["room.lights"].status is Status.CONFIRMED)
    # the demo's looks are sim devices, which re-apply harmlessly: a repeat select is sent again
    again = portal.call(controls.command, panel, "room.lights", CommandOp.SELECT, "full")
    assert again.ok and not again.noop and "room.lights" in controls.reapply_controls()
    assert eventually(lambda: controls.snapshot()["room.lights"].status is Status.CONFIRMED)

    assert controls.visible_controls("main", elevated=False) == {"room.lights", "room.volume", "room.mute"}
    assert {p.section for p in controls.site.panel("main").placements} == set(Section)  # type: ignore[union-attr]
