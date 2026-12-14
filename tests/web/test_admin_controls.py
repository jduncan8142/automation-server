"""Admin → Controls: permissions, CRUD with options and bindings, validation, placement protection, Test."""

from __future__ import annotations

import json
import re
import time
from base64 import b64encode
from typing import Any

import itsdangerous
import pytest
from fastapi.testclient import TestClient

from automation_server.core.mapping import x32_db_to_float
from automation_server.core.model import Binding, BindingRole, Control, ControlKind, DisplayLaw, Section
from automation_server.services import Services
from automation_server.web.pages.admin._config.control_form import (
    BindingDraft,
    ControlDraft,
    OptionDraft,
    apply_op,
    attach_issues,
    build_control,
    draft_from_control,
)

HX = {"HX-Request": "true"}


# --------------------------------------------------------------------------- helpers
def svc_of(client: TestClient) -> Services:
    return client.app_state["services"]


def sign_in(client: TestClient, role: str = "admin") -> None:
    svc = svc_of(client)
    user = svc.repo.get_user_by_username(role) or svc.repo.create_user(role, role=role, pw_hash="x")
    sid = svc.auth.sessions.create(user.id)
    signer = itsdangerous.TimestampSigner(str(svc.secrets.session_key))
    client.cookies.set("as_session", signer.sign(b64encode(json.dumps({"sid": sid}).encode())).decode())


class Recorder:
    def __init__(self, svc: Services, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reloads = 0
        self.audit: list[tuple[str, str | None, dict[str, Any]]] = []
        original_reload = svc.controls.reload
        original_record = svc.audit.record

        async def reload() -> Any:
            self.reloads += 1
            return await original_reload()

        def record(action: str, **kwargs: Any) -> None:
            self.audit.append((action, kwargs.get("target"), dict(kwargs.get("detail") or {})))
            original_record(action, **kwargs)

        monkeypatch.setattr(svc.controls, "reload", reload)
        monkeypatch.setattr(svc.audit, "record", record)


@pytest.fixture
def admin(client: TestClient) -> TestClient:
    sign_in(client, "admin")
    return client


@pytest.fixture
def rec(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    return Recorder(svc_of(client), monkeypatch)


def wait_for(predicate: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def level_form(**overrides: str) -> dict[str, str]:
    data = {
        "id": "room.stage",
        "kind": "level",
        "label": "Stage",
        "icon": "speaker",
        "display": "x32_db",
        "step": "1",
        "hard_max": "",
        "b-count": "1",
        "b-0-device": "audio",
        "b-0-address": "/bus/01/mix/fader",
        "b-0-role": "both",
        "b-0-min": "0",
        "b-0-max": "1",
    }
    data.update(overrides)
    return data


def scene_form() -> dict[str, str]:
    data = {"id": "room.blinds", "kind": "scene_group", "label": "Blinds", "icon": "", "opt-count": "2"}
    for i, (key, label, confirm) in enumerate((("up", "Up", "none"), ("down", "Down", "hold"))):
        data |= {
            f"opt-{i}-key": key,
            f"opt-{i}-label": label,
            f"opt-{i}-icon": "sun" if key == "up" else "",
            f"opt-{i}-confirm": confirm,
            f"opt-{i}-b-count": "1",
            f"opt-{i}-b-0-device": "lights",
            f"opt-{i}-b-0-address": f"/blinds/{key}",
            f"opt-{i}-b-0-role": "both",
        }
    return data


# --------------------------------------------------------------------------- permissions
POSTS = [
    "/admin/controls/new",
    "/admin/controls/room.volume",
    "/admin/controls/room.volume/test",
    "/admin/controls/room.volume/delete",
]


def test_permission_matrix(client: TestClient) -> None:
    for path in ("/admin/controls", "/admin/controls/room.volume"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
    for path in POSTS:
        assert client.post(path, follow_redirects=False).status_code == 303, path
    sign_in(client, "operator")
    page = client.get("/admin/controls/room.volume")
    assert page.status_code == 200 and "View only." in page.text and "Save control" not in page.text
    assert "Testing needs the config.edit permission" in page.text
    assert client.get("/admin/controls").status_code == 200
    assert client.get("/admin/controls/room.volume/state").status_code == 200
    assert client.get("/admin/controls/new").status_code == 403
    for path in POSTS:
        assert client.post(path, headers=HX).status_code == 403, path
    sign_in(client, "admin")
    assert client.get("/admin/controls/new").status_code == 200


def test_unknown_controls_are_404(admin: TestClient) -> None:
    assert admin.get("/admin/controls/room.nope").status_code == 404
    assert admin.get("/admin/controls/Bad%20Id").status_code == 404
    assert admin.post("/admin/controls/room.nope", headers=HX).status_code == 404


# --------------------------------------------------------------------------- list
def test_list_groups_by_kind_with_status(admin: TestClient) -> None:
    svc = svc_of(admin)
    broken = Control(
        id="room.broken",
        kind=ControlKind.LEVEL,
        label="Broken",
        bindings=(Binding(device="audio", address="has spaces!", role=BindingRole.BOTH),),
    )
    svc.repo.upsert_control(broken)
    admin.portal.call(svc.controls.reload)  # type: ignore[union-attr]
    page = admin.get("/admin/controls").text
    for heading in ("Scene groups", "Levels", "Mutes"):
        assert f"<h2>{heading}</h2>" in page
    assert page.index("Scene groups") < page.index("Levels") < page.index("Mutes")
    assert "Needs setup" in page and "1 control needs setup" in page and "invalid address" in page
    assert 'href="/admin/controls/room.broken"' in page and "Ready" in page and "Main Room" in page
    assert "11 controls · 1 needs setup" in page


# --------------------------------------------------------------------------- create / edit
def test_create_level_control(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    response = admin.post("/admin/controls/new", data=level_form(hard_max="5"), headers=HX)
    assert response.status_code == 204, response.text
    assert response.headers["hx-redirect"] == "/admin/controls/room.stage?created=1"
    control = svc.repo.get_control("room.stage")
    assert control is not None and control.kind is ControlKind.LEVEL and control.icon == "speaker"
    assert control.params.display is DisplayLaw.X32_DB and control.params.hard_max == pytest.approx(
        x32_db_to_float(5.0)
    )
    assert control.bindings == (Binding(device="audio", address="/bus/01/mix/fader"),)
    assert svc.controls.site.control("room.stage") is not None
    assert rec.reloads == 1 and rec.audit[-1][:2] == ("config_changed", "control:room.stage")
    page = admin.get("/admin/controls/room.stage?created=1").text
    assert "Control created." in page and re.search(r'name="hard_max"[^>]*value="5"', page)


def test_create_scene_group_with_options_and_bindings(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    response = admin.post("/admin/controls/new", data=scene_form(), headers=HX)
    assert response.status_code == 204, response.text
    control = svc.repo.get_control("room.blinds")
    assert control is not None and [o.key for o in control.options] == ["up", "down"]
    up, down = control.options
    assert up.icon == "sun" and up.confirm.value == "none" and down.confirm.value == "hold"
    assert down.bindings == (Binding(device="lights", address="/blinds/down"),)
    page = admin.get("/admin/controls/room.blinds").text
    assert 'name="opt-1-key"' in page and 'value="/blinds/down"' in page
    assert 'hx-get="/admin/devices/lights/points?kind=recall"' in page  # lazy address suggestions
    assert 'list="dl-lights-recall"' in page


def test_a_scene_group_s_settle_time_is_edited_and_validated(admin: TestClient) -> None:
    """Issue #13: ``settle_s`` (about the longest fade-out between looks) is a scene-group setting of
    the control editor: empty = the default (3 s), 0–60 s, kept through a save."""
    svc = svc_of(admin)
    assert admin.post("/admin/controls/new", data=scene_form(), headers=HX).status_code == 204
    control = svc.repo.get_control("room.blinds")
    assert control is not None and control.params.settle_s == 3.0
    page = admin.get("/admin/controls/room.blinds").text
    assert 'name="settle_s"' in page and "longest fade-out" in page
    bad = admin.post("/admin/controls/room.blinds", data={**scene_form(), "settle_s": "90"}, headers=HX)
    assert "Enter 0–60 seconds" in bad.text
    ok = admin.post("/admin/controls/room.blinds", data={**scene_form(), "settle_s": "6.5"}, headers=HX)
    assert ok.status_code in (200, 204), ok.text
    assert svc.repo.get_control("room.blinds").params.settle_s == 6.5  # type: ignore[union-attr]
    assert 'value="6.5"' in admin.get("/admin/controls/room.blinds").text
    level = admin.get("/admin/controls/room.volume").text
    assert 'id="f-settle_s"' not in level  # levels and mutes have no settle time


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"id": "Bad Id"}, "Lowercase dotted id"),
        ({"id": "new"}, "reserved"),
        ({"id": "room.volume"}, "already uses this id"),
        ({"label": ""}, "Enter a label"),
        ({"icon": "not-an-icon"}, "Pick an icon"),
        ({"hard_max": "11"}, "tops out at +10 dB"),
        ({"step": "0"}, "Enter 0.01–100 %"),
        ({"b-0-device": ""}, "Pick a device"),
        ({"b-0-address": ""}, "Enter an address"),
        ({"b-0-min": "x"}, "Enter 0–1"),
        ({"b-0-min": "0.5", "b-0-max": "0.5"}, "must differ"),
    ],
)
def test_validation_errors_are_shown_and_nothing_is_saved(
    admin: TestClient, rec: Recorder, overrides: dict[str, str], message: str
) -> None:
    before = svc_of(admin).repo.list_controls()
    response = admin.post("/admin/controls/new", data=level_form(**overrides), headers=HX)
    assert response.status_code == 200 and message in response.text
    assert "aria-invalid" in response.text or "error-summary" in response.text
    assert '"kind":"error"' in response.headers["hx-trigger"]
    assert svc_of(admin).repo.list_controls() == before and rec.reloads == 0


def test_a_failed_save_focuses_a_linked_error_summary(admin: TestClient) -> None:
    response = admin.post("/admin/controls/new", data=level_form(label="", icon="not-an-icon"), headers=HX)
    html = response.text
    assert re.search(r'<div[^>]*\bautofocus\b[^>]*class="error-summary"', html)
    assert re.search(r'<li>\s*<a href="#f-label">Enter a label</a>', html) and 'id="f-label"' in html
    assert re.search(r'<li>\s*<a href="#f-icon-btn">', html) and 'id="f-icon-btn"' in html


def test_scene_option_errors(admin: TestClient, rec: Recorder) -> None:
    data = scene_form() | {"opt-1-key": "up", "opt-0-label": ""}
    response = admin.post("/admin/controls/new", data=data, headers=HX)
    assert "Each option needs its own key" in response.text and "Enter a label" in response.text
    assert svc_of(admin).repo.get_control("room.blinds") is None and rec.reloads == 0


def test_new_validation_errors_block_until_save_anyway(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    data = level_form(**{"b-0-address": "not a path!"})
    blocked = admin.post("/admin/controls/new", data=data, headers=HX)
    assert (
        blocked.status_code == 200
        and "Not saved: this change would leave the control unusable" in blocked.text
    )
    assert "invalid address" in blocked.text and "Save anyway" in blocked.text
    assert svc.repo.get_control("room.stage") is None and rec.reloads == 0
    forced = admin.post("/admin/controls/new", data={**data, "force": "1"}, headers=HX)
    assert forced.status_code == 204
    assert svc.repo.get_control("room.stage") is not None
    assert "room.stage" in svc.controls.broken() and rec.audit[-1][2]["forced"] is True
    page = admin.get("/admin/controls/room.stage").text
    assert "Needs setup." in page and "invalid address" in page


def test_existing_problems_do_not_block_an_unrelated_edit(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    admin.post(
        "/admin/controls/new", data={**level_form(**{"b-0-address": "bad path!"}), "force": "1"}, headers=HX
    )
    response = admin.post(
        "/admin/controls/room.stage",
        data=level_form(**{"label": "Stage left", "b-0-address": "bad path!"}),
        headers=HX,
    )
    assert (
        response.status_code == 200
        and "Saved · needs setup" in json.loads(response.headers["hx-trigger"])["toast"]["message"]
    )
    control = svc.repo.get_control("room.stage")
    assert control is not None and control.label == "Stage left"
    assert "inline-issue" in response.text  # the issue sits next to its binding


def test_edit_level_control_and_hard_max_in_db(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    data = level_form(
        id="ignored", label="Main volume", hard_max="0", **{"b-0-address": "/main/st/mix/fader"}
    )
    response = admin.post("/admin/controls/room.volume", data=data, headers=HX)
    assert response.status_code == 200 and "Control saved" in response.headers["hx-trigger"]
    control = svc.repo.get_control("room.volume")
    assert control is not None and control.id == "room.volume" and control.label == "Main volume"
    assert control.params.hard_max == pytest.approx(x32_db_to_float(0.0))
    assert svc.controls.site.control("room.volume").label == "Main volume"  # type: ignore[union-attr]
    assert re.search(r'name="hard_max"[^>]*value="0"', response.text)
    assert rec.reloads == 1


def test_percent_hard_max_and_display_switch_keeps_the_cap(admin: TestClient) -> None:
    switched = admin.post(
        "/admin/controls/room.volume",
        data=level_form(display="percent", hard_max="5", hard_max_law="x32_db", op="refresh"),
        headers=HX,
    )
    assert re.search(r'name="hard_max"[^>]*value="87.49"', switched.text)  # +5 dB = 895/1023 of travel
    saved = admin.post(
        "/admin/controls/room.brightness", data=level_form(display="percent", hard_max="60"), headers=HX
    )
    assert saved.status_code == 200
    control = svc_of(admin).repo.get_control("room.brightness")
    assert control is not None and control.params.hard_max == pytest.approx(0.6)


def test_editor_operations_do_not_save(admin: TestClient, rec: Recorder) -> None:
    before = svc_of(admin).repo.get_control("room.lights")
    page = admin.get("/admin/controls/room.lights").text
    assert 'name="opt-count" value="4"' in page
    added = admin.post("/admin/controls/room.lights", data={**scene_form(), "op": "add-opt"}, headers=HX)
    assert 'name="opt-count" value="3"' in added.text and 'id="opt-2-key"' in added.text
    moved = admin.post("/admin/controls/room.lights", data={**scene_form(), "op": "down-opt:0"}, headers=HX)
    assert moved.text.index('value="down"') < moved.text.index('value="up"')
    binding = admin.post("/admin/controls/room.lights", data={**scene_form(), "op": "add-ob:1"}, headers=HX)
    assert 'name="opt-1-b-count" value="2"' in binding.text
    removed = admin.post("/admin/controls/room.lights", data={**scene_form(), "op": "rm-ob:1:0"}, headers=HX)
    assert 'name="opt-1-b-count" value="0"' in removed.text
    to_level = admin.post(
        "/admin/controls/room.lights", data={**scene_form(), "kind": "level", "op": "refresh"}, headers=HX
    )
    assert (
        "<h2>Bindings</h2>" in to_level.text and 'type="hidden" name="opt-0-key" value="up"' in to_level.text
    )
    assert svc_of(admin).repo.get_control("room.lights") == before and rec.reloads == 0


def test_qlc_osc_bindings_show_the_input_channel(admin: TestClient) -> None:
    from automation_server.drivers.qlcplus.hashing import qlc_ui_channel

    svc = svc_of(admin)
    from automation_server.core.model import Device

    svc.repo.upsert_device(
        Device(id="qlc", name="QLC+ OSC", driver="qlcplus.osc", config={"host": "127.0.0.1"})
    )
    admin.portal.call(svc.controls.reload)  # type: ignore[union-attr]
    data = scene_form() | {"opt-0-b-0-device": "qlc", "opt-0-b-0-address": "/look/full", "op": "refresh"}
    response = admin.post("/admin/controls/room.lights", data=data, headers=HX)
    assert f"QLC+ input channel {qlc_ui_channel('/look/full')}" in response.text
    assert 'hx-get="/admin/devices/qlc/address-hint?kind=recall&amp;field=opt-0-b-0-address"' in response.text


# --------------------------------------------------------------------------- delete
def test_delete_refuses_while_placed_unless_confirmed(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    refused = admin.post("/admin/controls/room.volume/delete", headers=HX)
    assert refused.status_code == 409 and "Main Room" in refused.headers["hx-trigger"]
    assert svc.repo.get_control("room.volume") is not None and rec.reloads == 0
    page = admin.get("/admin/controls/room.volume").text
    assert "is on Main Room" in page and '"force": "1"' in page
    deleted = admin.post("/admin/controls/room.volume/delete", data={"force": "1"}, headers=HX)
    assert (
        deleted.status_code == 204 and deleted.headers["hx-redirect"] == "/admin/controls?deleted=room.volume"
    )
    assert svc.repo.get_control("room.volume") is None
    panel = svc.repo.get_panel("main")
    assert panel is not None and "room.volume" not in panel.control_ids()
    assert rec.reloads == 1 and rec.audit[-1][2]["removed_from"] == ["main"]


def test_delete_unplaced_control(admin: TestClient) -> None:
    admin.post("/admin/controls/new", data=level_form(), headers=HX)
    page = admin.get("/admin/controls/room.stage").text
    assert "It is not on any panel." in page
    assert admin.post("/admin/controls/room.stage/delete", headers=HX).status_code == 204
    assert svc_of(admin).repo.get_control("room.stage") is None


def test_deleting_a_paired_mute_clears_the_pairing(admin: TestClient) -> None:
    svc = svc_of(admin)
    assert admin.post("/admin/controls/room.mute/delete", data={"force": "1"}, headers=HX).status_code == 204
    panel = svc.repo.get_panel("main")
    assert panel is not None
    volume = panel.placement("room.volume", Section.MAIN)
    assert volume is not None and volume.mute is None


# --------------------------------------------------------------------------- test fire
def test_fire_a_level_through_the_control_service(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = svc_of(admin)
    commands: list[dict[str, Any]] = []
    original = svc.audit.record_command

    def record_command(**kwargs: Any) -> None:
        commands.append(kwargs)
        original(**kwargs)

    monkeypatch.setattr(svc.audit, "record_command", record_command)
    response = admin.post("/admin/controls/room.volume/test", data={"op": "set", "value": "-10"}, headers=HX)
    assert response.status_code == 200 and "Sent · applied −10.0 dB" in response.text
    assert 'id="test-state"' in response.text and 'hx-swap-oob="true"' in response.text
    driver = svc.devices.get("audio")
    assert driver is not None
    assert wait_for(lambda: any(c.address == "/main/st/mix/fader" for c in driver.history))  # type: ignore[attr-defined]
    assert commands and commands[0]["control_id"] == "room.volume" and commands[0]["actor_id"] == "admin"
    assert commands[0]["actor_type"].value == "user"
    state = admin.get("/admin/controls/room.volume/state", headers=HX).text
    assert "−10.0 dB" in state


def test_fire_scene_and_mute(admin: TestClient) -> None:
    scene = admin.post("/admin/controls/room.lights/test", data={"op": "select", "key": "half"}, headers=HX)
    assert "Sent · applied Half Room" in scene.text
    mute = admin.post("/admin/controls/room.mute/test", data={"op": "mute", "value": "on"}, headers=HX)
    assert "Sent · applied Muted" in mute.text
    bad = admin.post("/admin/controls/room.lights/test", data={"op": "select", "key": "nope"}, headers=HX)
    assert "Not sent" in bad.text and "ack-error" in bad.text
    wrong = admin.post("/admin/controls/room.volume/test", data={"op": "set", "value": "loud"}, headers=HX)
    assert "Enter a number" in wrong.text


def test_fire_reports_an_offline_device(admin: TestClient) -> None:
    svc = svc_of(admin)
    driver = svc.devices.get("audio")
    driver.set_online(False)  # type: ignore[union-attr]
    assert wait_for(lambda: not svc.controls.snapshot(["room.volume"])["room.volume"].available)
    response = admin.post("/admin/controls/room.volume/test", data={"op": "set", "value": "-20"}, headers=HX)
    assert "Not sent" in response.text and "unavailable" in response.text


# --------------------------------------------------------------------------- pure helpers
def test_draft_round_trip_and_issue_attachment() -> None:
    from automation_server.core.issues import Issue, Severity
    from automation_server.core.model import Device, Option

    devices = {"lights": Device(id="lights", name="Lights", driver="sim")}
    option = Option(key="on", label="On", bindings=(Binding(device="lights", address="/on"),))
    control = Control(id="a.scene", kind=ControlKind.SCENE_GROUP, label="Scene", options=(option,))
    draft = draft_from_control(control)
    assert build_control(draft, devices, creating=False) == control
    issue = Issue(
        Severity.ERROR,
        "bad_address",
        "a.scene option 'on': nope",
        control_id="a.scene",
        option_key="on",
        device_id="lights",
        address="/on",
    )
    other = Issue(Severity.WARNING, "x", "panel 'p': y", panel_slug="p")
    assert attach_issues(draft, [issue, other]) == [other]
    assert draft.options[0].bindings[0].issues == [issue]
    assert apply_op(draft, "rm-opt:0", []) == "add-opt" and draft.options == []
    assert apply_op(draft, "rm-opt:9", []) is None and apply_op(draft, "bogus:x", []) is None


def test_build_control_drops_the_other_kinds_rows() -> None:
    from automation_server.core.model import Device

    devices = {"audio": Device(id="audio", name="Audio", driver="sim")}
    draft = ControlDraft(
        id="a.mute",
        kind="mute",
        label="Mute",
        options=[OptionDraft(key="x", label="X")],
        bindings=[BindingDraft(device="audio", address="/m", role="both", min="0.2", max="0.4")],
    )
    control = build_control(draft, devices, creating=True)
    assert control is not None and control.options == ()
    assert control.bindings == (Binding(device="audio", address="/m"),)  # min/max only for levels


# --------------------------------------------------------------------------- gate fixes
def _many_bindings(n: int) -> Control:
    return Control(
        id="room.stagebox",
        kind=ControlKind.MUTE,
        label="Stage box",
        bindings=tuple(Binding(device="audio", address=f"/ch/{i:02d}/mix/on") for i in range(1, n + 1)),
    )


def test_a_long_binding_list_is_refused_not_truncated(admin: TestClient, rec: Recorder) -> None:
    from automation_server.web.pages.admin._config.control_form import MAX_BINDINGS

    svc = svc_of(admin)
    control = _many_bindings(MAX_BINDINGS + 1)
    svc.repo.upsert_control(control)
    page = admin.get("/admin/controls/room.stagebox").text
    assert f'name="b-count" value="{MAX_BINDINGS + 1}"' in page  # shown in full
    data = {"id": control.id, "kind": "mute", "label": control.label, "b-count": str(MAX_BINDINGS + 1)}
    for j, b in enumerate(control.bindings):
        data |= {f"b-{j}-device": b.device, f"b-{j}-address": b.address, f"b-{j}-role": "both"}
    response = admin.post("/admin/controls/room.stagebox", data=data, headers=HX)
    assert response.status_code == 200 and f"the editor handles at most {MAX_BINDINGS}" in response.text
    assert "Not saved" in json.loads(response.headers["hx-trigger"])["toast"]["message"]
    assert svc.repo.get_control("room.stagebox") == control and rec.reloads == 0  # nothing lost
    full = {**data, "b-count": str(MAX_BINDINGS)}
    refused = admin.post("/admin/controls/room.stagebox", data={**full, "op": "add-b"}, headers=HX)
    assert f"A control holds at most {MAX_BINDINGS} bindings." in refused.text


def test_binding_params_and_exact_hard_max_survive_a_save(admin: TestClient) -> None:
    from starlette.datastructures import FormData

    from automation_server.core.model import ControlParams, Device
    from automation_server.web.pages.admin._config.control_form import draft_from_form

    stored = Control(
        id="room.stage",
        kind=ControlKind.LEVEL,
        label="Stage",
        params=ControlParams(display=DisplayLaw.X32_DB, hard_max=0.75),
        bindings=(Binding(device="audio", address="/bus/01/mix/fader", params={"pulse_ms": 40}),),
    )
    svc_of(admin).repo.upsert_control(stored)
    page = admin.get("/admin/controls/room.stage").text
    assert 'name="b-0-params"' in page and "pulse_ms" in page
    assert re.search(r'name="hard_max"[^>]*value="0"', page)
    form = FormData(
        [
            ("kind", "level"),
            ("label", "Stage"),
            ("display", "x32_db"),
            ("step", "1"),
            ("hard_max", "0"),
            ("b-count", "1"),
            ("b-0-device", "audio"),
            ("b-0-address", "/bus/01/mix/fader"),
            ("b-0-role", "both"),
            ("b-0-params", '{"pulse_ms": 40}'),
        ]
    )
    draft = draft_from_form(form, fixed_id="room.stage")
    audio = Device(id="audio", name="Audio", driver="sim")
    built = build_control(draft, {"audio": audio}, creating=False, existing=stored)
    assert built is not None
    assert built.params.hard_max == 0.75  # not re-quantized to 767/1023
    assert built.bindings[0].params == {"pulse_ms": 40}


@pytest.mark.parametrize(
    ("hard_max", "message"), [("-100", "Enter −90 to +10 dB"), ("-90", "locks the control at the bottom")]
)
def test_hard_max_refuses_the_floor(admin: TestClient, rec: Recorder, hard_max: str, message: str) -> None:
    response = admin.post("/admin/controls/room.volume", data=level_form(hard_max=hard_max), headers=HX)
    assert message in response.text and rec.reloads == 0


def test_blocked_issues_are_listed_once_with_a_fitting_hint(admin: TestClient, rec: Recorder) -> None:
    data = {"id": "room.volume", "kind": "scene_group", "label": "Volume", "opt-count": "1"}
    data |= {
        "opt-0-key": "on",
        "opt-0-label": "On",
        "opt-0-confirm": "none",
        "opt-0-b-count": "1",
        "opt-0-b-0-device": "audio",
        "opt-0-b-0-address": "/look/on",
        "opt-0-b-0-role": "both",
    }
    response = admin.post("/admin/controls/room.volume", data=data, headers=HX)
    assert "Not saved" in response.text
    sentences = re.findall(r'class="inline-issue is-error">.*?<span>([^<]+)</span>', response.text, re.S)
    assert sentences and len(sentences) == len(set(sentences))  # every problem once
    count = int(re.search(r"Not saved: (\d+) new problem", response.headers["hx-trigger"]).group(1))  # type: ignore[union-attr]
    assert count == len(sentences)
    assert "a panel layout is fixed in Panels" in response.text and rec.reloads == 0


def test_a_forced_save_reports_the_panel_problems_it_caused(admin: TestClient) -> None:
    data = {
        "id": "room.mute",
        "kind": "level",
        "label": "Mute",
        "display": "percent",
        "step": "1",
        "b-count": "1",
        "b-0-device": "audio",
        "b-0-address": "/main/st/mix/on",
        "b-0-role": "both",
        "b-0-min": "0",
        "b-0-max": "1",
        "force": "1",
    }
    response = admin.post("/admin/controls/room.mute", data=data, headers=HX)
    toast = json.loads(response.headers["hx-trigger"])["toast"]
    assert toast["kind"] == "warning" and toast["message"].startswith("Saved with")
    assert "main" in toast["message"]


def test_renaming_a_look_a_panel_shows_warns_but_saves(admin: TestClient) -> None:
    """Issue #13: a placement's look filter refers to option keys; renaming or removing one of them is
    allowed (the placement ignores the missing key) but the toast names the panels to check."""
    svc = svc_of(admin)
    panel = svc.repo.get_panel("main")
    assert panel is not None
    placements = tuple(
        p.model_copy(update={"options": ("full", "off")}) if p.control == "room.lights" else p
        for p in panel.placements
    )
    svc.repo.upsert_panel(panel.model_copy(update={"placements": placements}))
    admin.portal.call(svc.controls.reload)  # type: ignore[union-attr]
    lights = svc.repo.get_control("room.lights")
    assert lights is not None
    data = {"kind": "scene_group", "label": "Lights", "icon": "", "opt-count": str(len(lights.options))}
    for i, o in enumerate(lights.options):
        key = "dark" if o.key == "off" else o.key
        data |= {
            f"opt-{i}-key": key,
            f"opt-{i}-label": o.label,
            f"opt-{i}-icon": o.icon or "",
            f"opt-{i}-confirm": o.confirm.value,
            f"opt-{i}-b-count": "1",
            f"opt-{i}-b-0-device": o.bindings[0].device,
            f"opt-{i}-b-0-address": o.bindings[0].address,
            f"opt-{i}-b-0-role": o.bindings[0].role.value,
        }
    response = admin.post("/admin/controls/room.lights", data=data, headers=HX)
    toast = json.loads(response.headers["hx-trigger"])["toast"]
    assert toast["kind"] == "warning" and "Main Room" in toast["message"], toast
    assert "renamed or removed look" in toast["message"]
    assert [o.key for o in svc.repo.get_control("room.lights").options][-1] == "dark"  # type: ignore[union-attr]
    warnings = [i for i in svc.controls.report.warnings if i.code == "placement_options"]
    assert warnings and warnings[0].panel_slug == "main"
    assert "room.lights" not in svc.controls.broken()
    layout = admin.get("/admin/panels/main").text
    assert "unknown options &#x27;off&#x27;" in layout or "unknown options 'off'" in layout


def test_list_and_status_show_an_offline_device(admin: TestClient) -> None:
    svc = svc_of(admin)
    svc.devices.get("audio").set_online(False)  # type: ignore[union-attr]
    assert wait_for(lambda: not svc.controls.snapshot(["room.volume"])["room.volume"].available)
    listing = admin.get("/admin/controls").text
    assert "Device offline" in listing
    page = admin.get("/admin/controls/room.volume").text
    assert "Device offline." in page and "panels show it as unavailable" in page
    assert "Ready: configured" not in page


def test_operator_on_the_create_page_gets_a_styled_403(client: TestClient) -> None:
    sign_in(client, "operator")
    response = client.get("/admin/controls/new")
    assert (
        response.status_code == 403 and "Back to controls" in response.text and "View only." in response.text
    )


def test_hold_options_ask_before_a_test_fire(admin: TestClient) -> None:
    page = admin.get("/admin/controls/room.lights").text
    assert re.search(r'hx-confirm="Send “Off” to the device now\?"', page)
    assert 'id="f-kind-scene_group"' in page


def test_test_input_starts_from_the_live_level(admin: TestClient) -> None:
    admin.post("/admin/controls/room.volume/test", data={"op": "set", "value": "-inf"}, headers=HX)
    page = admin.get("/admin/controls/room.volume").text
    assert re.search(r'id="f-test-value"[^>]*value="−∞"|value="−∞"[^>]*id="f-test-value"', page)


def test_a_stale_control_link_shows_the_admin_shell(admin: TestClient) -> None:
    """Wave 4 F15: a deleted or renamed control used to answer one raw text/plain line."""
    page = admin.get("/admin/controls/room.nope")
    assert page.status_code == 404 and "text/html" in page.headers["content-type"]
    assert "admin-shell" in page.text and "This control doesn't exist" in page.text
    assert 'href="/admin"' in page.text
    refused = admin.post("/admin/controls/room.nope/delete", headers={"HX-Request": "true"})
    assert refused.status_code == 404 and '"kind":"error"' in refused.headers["hx-trigger"]
