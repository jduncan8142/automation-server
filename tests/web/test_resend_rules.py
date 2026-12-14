"""When a scene group's Re-send is disabled: the Python rules agree with ``tests/fixtures/resend_rules.json``,
the table ``tests/js/resend_rules.test.mjs`` checks their JavaScript mirrors against (panel: SceneTiles vs
panel.js; admin dashboard: the live card vs admin.js). The two rules differ on purpose (the panel also
checks the looks its placement shows), so each surface has its own table."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fasthtml.common import to_xml

from automation_server.core.model import Control, ControlKind, Option, Placement
from automation_server.core.state import ControlState, Status
from automation_server.web.components.controls import SceneTiles, resend_disabled
from automation_server.web.pages.admin._dashboard.live import scene_resend_disabled

CASES = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "resend_rules.json").read_text(encoding="utf-8")
)


def _state(raw: dict[str, Any]) -> ControlState:
    return ControlState(
        value=raw["value"],
        status=Status(raw["status"]),
        available=raw.get("available", True),
        other=raw.get("other", False),
    )


@pytest.mark.parametrize("case", CASES["panel"], ids=lambda c: c["name"])
def test_the_panel_rule_matches_the_shared_table(case: dict[str, Any]) -> None:
    state = _state(case["state"])
    disabled = resend_disabled(
        case["keys"], state, available=state.available, broken=case["broken"], reapply=case["reapply"]
    )
    assert disabled is case["disabled"]


@pytest.mark.parametrize("case", CASES["admin"], ids=lambda c: c["name"])
def test_the_admin_rule_matches_the_shared_table(case: dict[str, Any]) -> None:
    disabled = scene_resend_disabled(_state(case["state"]), usable=case["usable"], reapply=case["reapply"])
    assert disabled is case["disabled"]


def test_scene_tiles_render_the_panel_rule() -> None:
    """The advanced page's Re-send button is disabled exactly when the rule says so."""
    looks = tuple(Option(key=k, label=k.title()) for k in ("full", "half", "off"))
    control = Control(id="room.lights", kind=ControlKind.SCENE_GROUP, label="Lights", options=looks)
    placement = Placement(control=control.id, options=("full", "off"))
    for status, expected in ((Status.ASSUMED, False), (Status.CONFIRMED, True)):
        state = ControlState(value="full", status=status)
        html = to_xml(SceneTiles(control, state, placement=placement, resend=True))
        button = re.search(r"<button[^>]*data-resend[^>]*>", html)
        assert button is not None
        assert (" disabled" in button.group(0)) is expected, status
