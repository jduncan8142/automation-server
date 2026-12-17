"""``/admin`` dashboard (architecture §11.5, mockup B): guarded by ``status.view``, server-rendered
health/integrity/panels/live controls/activity, Run validation, Simulate (``config.edit``), Re-send,
the htmx partials and their session handling."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.api.support import HX, add_user, app_settings, assert_csp_clean, login, running, signed_in, svc_of

from automation_server.core.model import ActorType, PanelAuthMode
from automation_server.db.repo import AuditRecord
from automation_server.drivers.base import Health
from automation_server.drivers.sim import SimDriver
from automation_server.settings import Settings
from automation_server.web.pages.admin._shell import nav_badges
from automation_server.web.pages.admin.dashboard import (
    activity_summary,
    device_address,
    user_agent_label,
)


@pytest.fixture
def client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    with running(app_settings(make_settings)) as test_client:
        yield test_client


@pytest.fixture
def admin(client: TestClient) -> TestClient:
    signed_in(client, "alice", role="admin")
    return client


@pytest.fixture
def operator(client: TestClient) -> TestClient:
    signed_in(client, "olive", role="operator")
    return client


def _audit(client: TestClient, action: str) -> list[AuditRecord]:
    svc = svc_of(client)
    client.portal.call(svc.audit.flush)
    return svc.repo.query_audit(action=action)


def _sim(client: TestClient, device_id: str) -> SimDriver:
    driver = svc_of(client).devices.get(device_id)
    assert isinstance(driver, SimDriver)
    return driver


# --------------------------------------------------------------------------- guard
def test_anonymous_visitors_go_to_sign_in(client: TestClient) -> None:
    response = client.get("/admin", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert response.headers["cache-control"] == "no-store"


def test_htmx_requests_without_a_session_get_hx_redirect(client: TestClient) -> None:
    for path in ("/admin/dashboard/panels", "/admin/dashboard/activity", "/admin/dashboard/integrity"):
        response = client.get(path, headers={"hx-request": "true"}, follow_redirects=False)
        assert response.status_code == 401 and response.headers["hx-redirect"] == "/login", path
    response = client.post("/admin/validate", headers=HX, follow_redirects=False)
    assert response.status_code == 401 and response.headers["hx-redirect"] == "/login"


def test_operator_sees_the_dashboard_without_admin_actions(operator: TestClient) -> None:
    page = operator.get("/admin")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    html = page.text
    assert "Live controls" in html and "Connected panels" in html and "Recent activity" in html
    assert "Run validation" not in html  # config.edit only
    assert "/simulate" not in html
    assert "Pair a kiosk" not in html  # security.manage only
    assert 'href="/admin/controls"' not in html.split('id="dash-live-title"')[1]  # no Edit link
    assert 'data-can-operate="true"' in html  # operators have controls.operate


def test_admin_dashboard_content(admin: TestClient) -> None:
    html = admin.get("/admin").text
    svc = svc_of(admin)
    assert "<title>Dashboard · Control Panel</title>" in html
    assert "2 devices · 10 controls · 1 panel" in html
    for device in svc.controls.site.devices:
        assert f'data-device="{device.id}"' in html
        assert f'hx-post="/admin/devices/{device.id}/simulate"' in html
    for control in svc.controls.site.controls:
        assert f'data-control="{control.id}"' in html, control.id
    assert 'hx-post="/admin/validate"' in html and 'href="/admin/panels"' in html  # header actions
    assert 'data-option="half"' in html and 'role="slider"' in html and "data-mute" in html
    assert "Main Room" in html and "no kiosk paired" in html  # an offline panel row (pairing mode)
    assert 'id="dash-integrity"' in html and "Valid" in html
    assert re.search(r'<script type="module" src="/static/js/admin\.js\?v=[0-9a-f]+"', html)
    assert 'id="dash-config"' in html
    assert_csp_clean(html)


def test_admin_page_is_csp_clean_and_names_the_user(admin: TestClient) -> None:
    html = admin.get("/admin").text
    assert "alice" in html and 'action="/logout"' in html
    assert 'aria-current="page"' in html  # Dashboard is the active nav entry


def test_nav_badges_flag_devices_that_need_attention(admin: TestClient) -> None:
    svc = svc_of(admin)
    badges = nav_badges(svc, users=1)
    assert (
        badges["devices"] == 2 and badges["controls"] == 10 and badges["panels"] == 1 and badges["users"] == 1
    )
    _sim(admin, "audio").set_online(False)
    flagged = admin.portal.call(_after_events, svc, lambda: nav_badges(svc))
    badge = flagged["devices"]
    assert getattr(badge, "value", None) == 1 and getattr(badge, "tone", None) == "danger"
    assert "nav-flag is-danger" in admin.get("/admin").text


async def _after_events(svc: Any, fn: Callable[[], Any]) -> Any:
    import asyncio

    await asyncio.sleep(0.05)
    return fn()


def test_open_mode_panels_show_a_persistent_warning(admin: TestClient) -> None:
    svc = svc_of(admin)
    svc.repo.set_setting("panel.auth_mode", PanelAuthMode.OPEN.value)
    html = admin.get("/admin").text
    assert "Open mode: Main Room" in html


# --------------------------------------------------------------------------- run validation
def test_run_validation_swaps_the_integrity_card(admin: TestClient) -> None:
    response = admin.post("/admin/validate", headers=HX)
    assert response.status_code == 200
    assert response.text.lstrip().startswith("<article") and 'id="dash-integrity"' in response.text
    assert "Last validation" in response.text
    assert "Validation passed" in response.headers["hx-trigger"]
    live = response.text.split("<article", 2)[1]
    assert 'id="dash-live"' in live and 'hx-swap-oob="true"' in live  # live controls re-rendered too
    rows = _audit(admin, "validation_run")
    assert len(rows) == 1 and rows[0].detail == {"errors": 0, "warnings": 0}


def test_run_validation_reports_problems_of_the_saved_configuration(admin: TestClient) -> None:
    svc = svc_of(admin)
    with svc.db.connect() as conn:  # a bad address written behind the server's back
        conn.exec_driver_sql("UPDATE bindings SET address = 'bad address' WHERE address = '/dca/1/fader'")
    response = admin.post("/admin/validate", headers=HX)
    assert response.status_code == 200
    assert "1 error" in response.text and "Show 2 issues" in response.text
    assert "Saved changes are not live yet" in response.text
    assert '"kind":"error"' in response.headers["hx-trigger"]
    assert "room.mics" not in svc.controls.broken()  # read-only: nothing was applied
    assert _audit(admin, "validation_run")[0].detail == {"errors": 1, "warnings": 1}
    # the result stays on the card (it re-renders on every audit push) until another config is live
    again = admin.get("/admin/dashboard/integrity", headers={"hx-request": "true"})
    assert "1 error" in again.text and "Last validation" in again.text


def test_run_validation_never_swaps_in_an_unloadable_configuration(admin: TestClient) -> None:
    svc = svc_of(admin)
    with svc.db.connect() as conn:  # structurally invalid: the site cannot be loaded at all
        conn.exec_driver_sql("UPDATE bindings SET address = '' WHERE address = '/dca/1/fader'")
    response = admin.post("/admin/validate", headers=HX)
    assert response.status_code == 200
    assert "Load failed" in response.text and "cannot be loaded" in response.text
    assert "unchanged" in response.headers["hx-trigger"]
    assert len(svc.controls.site.controls) == 10 and not svc.controls.broken()  # still running
    assert _audit(admin, "validation_run")[0].detail["errors"] == 1


def test_run_validation_needs_config_edit(operator: TestClient) -> None:
    response = operator.post("/admin/validate", headers=HX)
    assert response.status_code == 403 and "permission" in response.headers["hx-trigger"]


# --------------------------------------------------------------------------- simulate
SWITCH = {"action": "switch", "view": "toast"}  # what the dashboard card's Online switch posts
INJECT = {"action": "inject", "view": "toast"}  # its Inject button


def test_simulate_offline_and_online(admin: TestClient) -> None:
    driver = _sim(admin, "lights")
    off = admin.post("/admin/devices/lights/simulate", data=SWITCH, headers=HX)
    assert off.status_code == 200 and "offline" in off.headers["hx-trigger"]
    assert driver.online is False
    assert (
        admin.portal.call(
            _after_events, svc_of(admin), lambda: svc_of(admin).controls.health()["lights"].status
        )
        is Health.OFFLINE
    )
    on = admin.post("/admin/devices/lights/simulate", data={**SWITCH, "online": "on"}, headers=HX)
    assert on.status_code == 200 and driver.online is True
    assert [r.detail["action"] for r in _audit(admin, "device_simulated")] == ["online", "offline"]


def test_simulate_inject_changes_a_control(admin: TestClient) -> None:
    svc = svc_of(admin)
    before = svc.controls.snapshot()
    response = admin.post("/admin/devices/audio/simulate", data=INJECT, headers=HX)
    assert response.status_code == 200 and "Simulated a change" in response.headers["hx-trigger"]
    after = admin.portal.call(_after_events, svc, svc.controls.snapshot)
    changed = [cid for cid in after if after[cid].value != before[cid].value]
    assert changed and all(svc.controls.site.control(c).device_ids() == {"audio"} for c in changed)  # type: ignore[union-attr]
    rows = _audit(admin, "device_simulated")
    assert rows[0].detail["action"] == "inject" and rows[0].target == "device:audio"


def test_simulate_inject_on_an_offline_device_warns(admin: TestClient) -> None:
    _sim(admin, "audio").set_online(False)
    response = admin.post("/admin/devices/audio/simulate", data=INJECT, headers=HX)
    assert response.status_code == 200 and '"kind":"warning"' in response.headers["hx-trigger"]


def test_simulate_needs_config_edit_and_a_sim_device(operator: TestClient) -> None:
    assert operator.post("/admin/devices/lights/simulate", data=SWITCH, headers=HX).status_code == 403
    assert _sim(operator, "lights").online is True


def test_simulate_unknown_device(admin: TestClient) -> None:
    for device in ("nope", "Bad_Id"):
        response = admin.post(f"/admin/devices/{device}/simulate", data=INJECT, headers=HX)
        assert response.status_code == 404 and "Unknown device" in response.headers["hx-trigger"]


# --------------------------------------------------------------------------- re-send
def test_resend_after_a_command(admin: TestClient) -> None:
    html = admin.get("/admin").text
    button = re.search(r'<button[^>]*hx-post="/admin/live/room\.brightness/resend"[^>]*>', html)
    assert button is not None and " disabled " in button.group(0)  # nothing to re-send yet
    nothing = admin.post("/admin/live/room.brightness/resend", headers=HX)
    assert '"kind":"error"' in nothing.headers["hx-trigger"]  # nothing commanded yet
    response = admin.post("/api/v1/controls/room.brightness/actions", json={"op": "set", "value": 0.5})
    assert response.status_code == 200
    resent = admin.post("/admin/live/room.brightness/resend", headers=HX)
    assert resent.status_code == 200 and "sent again" in resent.headers["hx-trigger"]
    assert admin.post("/admin/live/no.such.control/resend", headers=HX).status_code == 404


def test_resend_of_a_confirmed_scene_sends_nothing(admin: TestClient) -> None:
    """Wave 4 F02: re-pulsing a look the lighting confirms would toggle it off. The button is disabled
    for a confirmed scene and the route answers an info toast without sending (here the demo's
    simulated lighting is made to behave like QLC+ OSC Toggle buttons)."""
    svc = svc_of(admin)
    _sim(admin, "lights").idempotent_recall = False
    response = admin.post("/api/v1/controls/room.lights/actions", json={"op": "select", "value": "full"})
    assert response.status_code == 200, response.text
    state = admin.portal.call(_after_events, svc, lambda: svc.controls.snapshot(["room.lights"]))
    assert state["room.lights"].status.value == "confirmed"
    sim = _sim(admin, "lights")
    before = len(sim.history)
    html = admin.get("/admin").text
    button = re.search(r'<button[^>]*hx-post="/admin/live/room\.lights/resend"[^>]*>', html)
    assert button is not None and " disabled " in button.group(0)
    response = admin.post("/admin/live/room.lights/resend", headers=HX)
    assert response.status_code == 200 and '"kind":"info"' in response.headers["hx-trigger"]
    assert "nothing was sent" in response.headers["hx-trigger"]
    assert len(sim.history) == before


def test_a_confirmed_scene_is_re_sent_where_its_driver_re_applies_harmlessly(admin: TestClient) -> None:
    """The demo's simulated lighting re-applies a look harmlessly (``idempotent_recall``, like
    ``qlcplus.ws``): Re-send stays enabled for a confirmed scene and sends it again."""
    svc = svc_of(admin)
    response = admin.post("/api/v1/controls/room.lights/actions", json={"op": "select", "value": "full"})
    assert response.status_code == 200, response.text
    state = admin.portal.call(_after_events, svc, lambda: svc.controls.snapshot(["room.lights"]))
    assert state["room.lights"].status.value == "confirmed"
    sim = _sim(admin, "lights")
    before = len(sim.history)
    html = admin.get("/admin").text
    button = re.search(r'<button[^>]*hx-post="/admin/live/room\.lights/resend"[^>]*>', html)
    assert button is not None and " disabled " not in button.group(0)
    assert 'data-reapply="true"' in html
    response = admin.post("/admin/live/room.lights/resend", headers=HX)
    assert response.status_code == 200 and '"kind":"success"' in response.headers["hx-trigger"]
    assert len(sim.history) == before + 1


def test_resend_needs_a_session(client: TestClient) -> None:
    response = client.post("/admin/live/room.lights/resend", headers=HX)
    assert response.status_code == 401


# --------------------------------------------------------------------------- partials
def test_partials_render_their_cards(admin: TestClient) -> None:
    panels = admin.get("/admin/dashboard/panels", headers={"hx-request": "true"})
    assert panels.status_code == 200 and 'id="dash-panels"' in panels.text and "<html" not in panels.text
    assert 'hx-trigger="dash:presence from:body delay:300ms"' in panels.text
    admin.portal.call(svc_of(admin).audit.flush)
    activity = admin.get("/admin/dashboard/activity", headers={"hx-request": "true"})
    assert activity.status_code == 200 and 'id="dash-activity"' in activity.text
    assert "login_ok" in activity.text and "Signed in" in activity.text
    integrity = admin.get("/admin/dashboard/integrity", headers={"hx-request": "true"})
    assert integrity.status_code == 200 and "Active lockouts" in integrity.text


def test_activity_summaries(admin: TestClient) -> None:
    site = svc_of(admin).controls.site
    mute_of = {"room.music.mute": "room.music"}

    def row(action: str, **kw: Any) -> AuditRecord:
        from datetime import UTC, datetime

        return AuditRecord(ts=datetime.now(UTC), action=action, **kw)

    cases = [
        (row("control_command", actor_type=ActorType.PANEL, actor_id="main", target="room.lights",
             detail={"op": "select", "value": "full"}), "Lights → Full", "panel main"),
        (row("control_command", actor_type=ActorType.USER, actor_id="alice", target="room.music.mute",
             detail={"op": "set", "value": True, "conn": "c3"}), "Music → muted", "alice · dashboard"),
        (row("control_command", actor_type=ActorType.USER, actor_id="alice", target="room.volume",
             detail={"op": "set", "from": 0.6, "value": 0.75, "conn": "api"}), "Volume −6.0 dB → 0.0 dB",
         "alice · API"),
        (row("pin_fail", actor_type=ActorType.PANEL, actor_id="token:abc", target="main",
             detail={"failures": 2}), "Incorrect PIN", "panel main · attempt 2"),
        (row("login_ok", actor_type=ActorType.USER, actor_id="alice", ip="10.0.0.5"), "Signed in",
         "alice · 10.0.0.5"),
        (row("something_new", actor_type=ActorType.SYSTEM), "Something new", "system"),
        # Wave 4 F21: targets are ``panel:<slug>`` / ``device:<id>``; a holder id never shows
        (row("pin_fail", actor_type=ActorType.PANEL, actor_id="token:abc", target="panel:main",
             detail={"failures": 1}), "Incorrect PIN", "panel main · attempt 1"),
        (row("config_changed", actor_type=ActorType.PANEL, actor_id="token:3", target="panel:main",
             detail={"field": "theme", "value": "light"}), "Configuration changed", "panel main"),
        (row("device_changed", actor_type=ActorType.USER, actor_id="alice", target="device:lights",
             detail={"op": "restart", "health": "online"}), "Device restarted", "alice · lights"),
        (row("device_simulated", actor_type=ActorType.USER, actor_id="alice", target="device:lights",
             detail={"action": "offline"}), "Simulated device offline", "alice · lights"),
        (row("pairing_code_cancelled", actor_type=ActorType.USER, actor_id="alice", target="panel:main",
             detail={"codes": 1}), "Pairing code cancelled", "alice"),
        (row("pin_changed", actor_type=ActorType.SYSTEM, actor_id="cli:jason", target="site"), "PIN changed",
         "jason · command line"),  # Wave 4 F06: done over SSH
    ]  # fmt: skip
    for rec, what, who in cases:
        assert activity_summary(rec, site, mute_of) == (what, who)


def test_helpers() -> None:
    from automation_server.core.model import Device

    assert (
        device_address(Device(id="x", name="X", driver="x32.osc", config={"host": "10.0.0.2", "port": 10023}))
        == "10.0.0.2:10023"
    )
    assert (
        device_address(Device(id="q", name="Q", driver="qlcplus.ws", config={"url": "ws://h:9999/qlcplusWS"}))
        == "ws://h:9999/qlcplusWS"
    )
    assert (
        device_address(Device(id="s", name="S", driver="sim", config={"latency_ms": 40}))
        == "in-process · 40 ms latency"
    )
    chrome_linux = (
        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chromium/130.0 Chrome/130.0 Safari/537.36"
    )
    assert user_agent_label(chrome_linux) == "Chromium on Linux"
    assert user_agent_label("") == "Unknown device"


def test_dashboard_lists_connected_admin_sockets_only_as_presence(admin: TestClient) -> None:
    with admin.websocket_connect("/ws/admin") as ws:
        ws.send_json({"type": "hello", "build": ""})
        assert ws.receive_json()["type"] in ("presence", "snapshot")
        panels = admin.get("/admin/dashboard/panels", headers={"hx-request": "true"}).text
        assert "0 of 1 online" in panels  # admin sockets are not panels


def test_second_admin_can_sign_in_beside(client: TestClient) -> None:
    add_user(client, "bob", role="admin")
    assert login(client, "bob").status_code == 303
    assert client.get("/admin").status_code == 200


# --------------------------------------------------------------------------- Wave 4 review fixes
def test_an_option_the_wall_panel_holds_is_confirmed_on_the_dashboard(admin: TestClient) -> None:
    """F28: "Off" (confirm = "hold") is asked about before it is sent; the other scenes are one click."""
    import re

    html = admin.get("/admin").text
    buttons = dict(re.findall(r'<button[^>]*data-option="(\w+)"([^>]*)>', html))
    assert "data-confirm=" in buttons["off"] and 'data-confirm-ok="Off"' in buttons["off"]
    assert all("data-confirm" not in attrs for key, attrs in buttons.items() if key != "off")


def test_live_notes_show_mixed_looks_and_incomplete_sends() -> None:
    """The scene line says what is wrong in plain words: the ERROR message, or the warning of a
    command that was sent but not completely (mirrored by controlNote in admin.js)."""
    from automation_server.core.model import Control, ControlKind, Option
    from automation_server.core.state import ControlState, Status
    from automation_server.web.pages.admin._dashboard.live import _note

    looks = Control(id="l", kind=ControlKind.SCENE_GROUP, label="L", options=(Option(key="a", label="A"),))
    mixed = ControlState(value="a", status=Status.ERROR, error="Previous look still running: B")
    assert _note(looks, mixed, None) == ("Previous look still running: B", "warn")
    pending = ControlState(
        value="a", status=Status.PENDING, error="Look applied, but these could not be stopped: B"
    )
    assert _note(looks, pending, None) == ("Look applied, but these could not be stopped: B", "warn")
    assert _note(looks, ControlState(value="a", status=Status.CONFIRMED), None) == ("", "")
