"""Admin → Devices: permissions, CRUD, the config_model form, secret references, Apply/Discover, Simulate."""

from __future__ import annotations

import json
import re
import time
from base64 import b64encode
from typing import Any

import itsdangerous
import pytest
from fastapi.testclient import TestClient

from automation_server.core.model import Device
from automation_server.drivers.qlcplus.hashing import qlc_ui_channel
from automation_server.drivers.qlcplus.ws import QlcWsConfig
from automation_server.drivers.sim import SimConfig
from automation_server.drivers.x32 import X32Config
from automation_server.services import Services
from automation_server.web.pages.admin._config.device_form import field_specs, parse_config, secret_error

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


def toast(response: Any) -> str:
    return json.loads(response.headers["hx-trigger"])["toast"]["message"]


def sim_form(**overrides: str) -> dict[str, str]:
    data = {
        "id": "video",
        "name": "Video switcher",
        "driver": "sim",
        "enabled": "on",
        "group": "Video",
        "secret": "",
        "cfg-latency_ms": "15",
        "cfg-drop_rate": "",
        "cfg-start_offline": "off",
        "cfg-health_from": "",
    }
    data.update(overrides)
    return data


# --------------------------------------------------------------------------- permissions
POSTS = [
    "/admin/devices/new",
    "/admin/devices/audio",
    "/admin/devices/audio/apply",
    "/admin/devices/audio/discover",
    "/admin/devices/audio/simulate",
    "/admin/devices/audio/delete",
]


def test_permission_matrix(client: TestClient) -> None:
    for path in ("/admin/devices", "/admin/devices/audio"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
    for path in POSTS:
        assert client.post(path, follow_redirects=False).status_code == 303, path
    sign_in(client, "operator")
    page = client.get("/admin/devices/audio")
    assert page.status_code == 200 and "View only." in page.text and ">Save<" not in page.text
    assert client.get("/admin/devices").status_code == 200
    assert client.get("/admin/devices/new").status_code == 403
    assert client.get("/admin/devices/audio/points?kind=level").status_code == 403
    for path in POSTS:
        assert client.post(path, headers=HX).status_code == 403, path


def test_unknown_devices_are_404(admin: TestClient) -> None:
    assert admin.get("/admin/devices/nope").status_code == 404
    assert admin.get("/admin/devices/Bad!").status_code == 404
    assert admin.post("/admin/devices/nope/apply", headers=HX).status_code == 404
    assert admin.post("/admin/devices/nope/delete", headers=HX).status_code == 404


# --------------------------------------------------------------------------- list
def test_list_shows_health_badges_and_detail(admin: TestClient) -> None:
    svc = svc_of(admin)
    page = admin.get("/admin/devices").text
    assert "Lighting (simulated)" in page and "Audio console (simulated)" in page
    assert page.count('data-status="online"') >= 2 and "Online" in page
    assert ">Lights<" in page or "Lights</span>" in page
    assert "8 controls" in page and "2 devices · all healthy" in page
    svc.devices.get("audio").set_online(False)  # type: ignore[union-attr]
    assert wait_for(lambda: svc.controls.health()["audio"].status.value == "offline")
    page = admin.get("/admin/devices").text
    assert "Offline" in page and "simulated offline" in page and "1 needs attention" in page


# --------------------------------------------------------------------------- create / edit
def test_create_sim_device(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    response = admin.post("/admin/devices/new", data=sim_form(), headers=HX)
    assert response.status_code == 204, response.text
    assert response.headers["hx-redirect"] == "/admin/devices/video?created=1"
    device = svc.repo.get_device("video")
    assert device == Device(
        id="video", name="Video switcher", driver="sim", group="Video", config={"latency_ms": 15}
    )  # defaults are not stored
    assert svc.devices.get("video") is not None and svc.controls.health()["video"].status.value == "online"
    assert rec.reloads == 1 and rec.audit[-1][:2] == ("device_changed", "device:video")
    page = admin.get("/admin/devices/video?created=1").text
    assert (
        "Device created." in page and "Nothing uses this device yet." in page and "<h2>Simulate</h2>" in page
    )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"id": "Bad Id"}, "Lowercase letters"),
        ({"id": "audio"}, "already uses this id"),
        ({"id": "new"}, "reserved"),
        ({"name": ""}, "Enter a name"),
        ({"driver": "nope"}, "Pick a driver"),
        ({"cfg-latency_ms": "abc"}, "Enter a whole number"),
        ({"cfg-latency_ms": "-5"}, "greater than or equal to 0"),
        ({"cfg-drop_rate": "150"}, "Enter 0–100 %"),
    ],
)
def test_config_model_validation(
    admin: TestClient, rec: Recorder, overrides: dict[str, str], message: str
) -> None:
    before = svc_of(admin).repo.list_devices()
    response = admin.post("/admin/devices/new", data=sim_form(**overrides), headers=HX)
    assert response.status_code == 200 and message in response.text
    assert "Not saved" in toast(response)
    assert svc_of(admin).repo.list_devices() == before and rec.reloads == 0


def test_a_failed_save_focuses_a_linked_error_summary(admin: TestClient) -> None:
    """After the htmx swap focus would fall to <body>: the summary takes it (htmx honours autofocus)
    and each entry links to its field."""
    response = admin.post(
        "/admin/devices/new", data=sim_form(id="", name="", **{"cfg-latency_ms": "abc"}), headers=HX
    )
    html = response.text
    assert re.search(r'<div[^>]*\bautofocus\b[^>]*class="error-summary"', html)
    assert html.count("autofocus") == 1
    for field in ("f-id", "f-name", "cfg-latency_ms"):
        assert re.search(rf'<li>\s*<a href="#{field}">', html) and f'id="{field}"' in html, field
    assert "Please fix the following" in html


def test_x32_form_is_generated_from_its_config_model(admin: TestClient) -> None:
    page = admin.get("/admin/devices/new?driver=x32.osc").text
    assert 'name="cfg-host"' in page and 'name="cfg-port"' in page and 'placeholder="10023"' in page
    assert "1–65535 · default 10023" in page and "Advanced timing and tuning" in page
    assert re.search(r'name="cfg-keepalive_s".*?input-suffix[^>]*>s<', page, re.S)
    assert 'name="cfg-connected_socket"' in page and 'role="switch"' in page
    missing = admin.post(
        "/admin/devices/new", data={"id": "x32", "name": "Desk", "driver": "x32.osc"}, headers=HX
    )
    assert "Host: Required" in missing.text
    created = admin.post(
        "/admin/devices/new",
        data={
            "id": "x32",
            "name": "Desk",
            "driver": "x32.osc",
            "enabled": "on",
            "cfg-host": "127.0.0.1",
            "cfg-port": "10023",
            "cfg-connected_socket": "on",
            "cfg-keepalive_s": "3",
            "cfg-load_resend": "off",
        },
        headers=HX,
    )
    assert created.status_code == 204
    device = svc_of(admin).repo.get_device("x32")
    assert device is not None and device.enabled
    assert device.config == {"host": "127.0.0.1", "keepalive_s": 3.0, "load_resend": False}


def test_switching_the_driver_rerenders_the_fields(admin: TestClient, rec: Recorder) -> None:
    response = admin.post(
        "/admin/devices/audio", data=sim_form(id="audio", driver="qlcplus.ws", op="refresh"), headers=HX
    )
    assert 'name="cfg-url"' in response.text and 'name="cfg-username"' in response.text
    assert 'name="cfg-latency_ms"' not in response.text and rec.reloads == 0


def test_secret_must_be_a_reference_and_is_never_echoed(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    raw = admin.post("/admin/devices/new", data=sim_form(secret="hunter2-super-secret"), headers=HX)
    assert raw.status_code == 200 and "never the password itself" in raw.text
    assert "hunter2-super-secret" not in raw.text and svc.repo.get_device("video") is None
    internal = admin.post("/admin/devices/new", data=sim_form(secret="file:session_key"), headers=HX)
    assert "never the password itself" in internal.text
    env = admin.post("/admin/devices/new", data=sim_form(secret="env:HOME"), headers=HX)
    assert "never the password itself" in env.text and rec.reloads == 0
    ok = admin.post("/admin/devices/new", data=sim_form(secret="file:video_password"), headers=HX)
    assert ok.status_code == 204
    device = svc.repo.get_device("video")
    assert device is not None and device.secret == "file:video_password"
    page = admin.get("/admin/devices/video").text
    assert "Not found on this server" in page
    (svc.settings.secrets_dir / "video_password").write_text("pw\n")
    assert "Found" in admin.get("/admin/devices/video").text


@pytest.mark.parametrize("path", ["/admin/devices/new", "/admin/devices/audio"])
def test_raw_secrets_and_url_passwords_are_not_echoed_by_edit_operations(
    admin: TestClient, rec: Recorder, path: str
) -> None:
    data = sim_form(
        id="audio",
        driver="qlcplus.ws",
        secret="hunter2-raw-pw",
        op="refresh",
        **{"cfg-url": "ws://admin:pw-in-url@10.0.0.5:9999/qlcplusWS"},
    )
    response = admin.post(path, data=data, headers=HX)
    assert response.status_code == 200 and "never the password itself" in response.text
    assert "hunter2-raw-pw" not in response.text and "pw-in-url" not in response.text
    assert "ws://admin@10.0.0.5:9999/qlcplusWS" in response.text
    saved = admin.post(path, data={**data, "op": ""}, headers=HX)
    assert "hunter2-raw-pw" not in saved.text and "pw-in-url" not in saved.text
    assert "Put the password in the device" in saved.text and rec.reloads == 0


def test_credentials_card_only_for_drivers_that_log_in(admin: TestClient) -> None:
    assert "Secret reference" not in admin.get("/admin/devices/new?driver=sim").text
    assert "Secret reference" not in admin.get("/admin/devices/new?driver=x32.osc").text
    assert "Secret reference" in admin.get("/admin/devices/new?driver=qlcplus.ws").text


def test_drop_rate_is_shown_and_typed_in_percent(admin: TestClient) -> None:
    svc = svc_of(admin)
    created = admin.post("/admin/devices/new", data=sim_form(**{"cfg-drop_rate": "5"}), headers=HX)
    assert created.status_code == 204
    device = svc.repo.get_device("video")
    assert device is not None and device.config["drop_rate"] == pytest.approx(0.05)
    page = admin.get("/admin/devices/video").text
    assert re.search(r'name="cfg-drop_rate"[^>]*value="5"', page)
    assert re.search(r'name="cfg-drop_rate".*?input-suffix[^>]*>%<', page, re.S)


def test_group_changes_reload_the_kiosks(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = svc_of(admin)
    reloads: list[str | None] = []
    monkeypatch.setattr(svc.hub, "publish_reload", lambda panel_slug=None: reloads.append(panel_slug))
    same = sim_form(id="x", name="Audio console (simulated)", group="Sound", **{"cfg-latency_ms": "20"})
    admin.post("/admin/devices/audio", data=same, headers=HX)
    assert reloads == []  # nothing a kiosk header shows changed
    admin.post("/admin/devices/audio", data={**same, "group": "Audio"}, headers=HX)
    assert reloads == [None]  # every panel
    admin.post("/admin/devices/new", data=sim_form(), headers=HX)
    admin.post("/admin/devices/video/delete", headers=HX)
    assert reloads == [None, None, None]


def test_operators_get_no_secret_oracle_and_a_disabled_sim_card(client: TestClient) -> None:
    svc = svc_of(client)
    device = svc.repo.get_device("audio")
    assert device is not None
    svc.repo.upsert_device(device.model_copy(update={"secret": "file:audio_pw"}))
    sign_in(client, "operator")
    page = client.get("/admin/devices/audio").text
    assert (
        "Not found on this server" not in page and "pill-ok" not in page.split("Secret reference")[-1][:400]
    )
    assert re.search(r'<fieldset disabled class="plain-fieldset sim-controls"', page)
    response = client.get("/admin/devices/new")
    assert response.status_code == 403 and "Back to devices" in response.text


def test_edit_device_restarts_its_driver(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    before = svc.devices.get("audio")
    response = admin.post(
        "/admin/devices/audio",
        data=sim_form(id="x", name="Audio desk", group="Sound", **{"cfg-latency_ms": "5"}),
        headers=HX,
    )
    assert response.status_code == 200 and toast(response) == "Device saved · driver restarted"
    device = svc.repo.get_device("audio")
    assert device is not None and device.name == "Audio desk" and device.config == {"latency_ms": 5}
    assert svc.devices.get("audio") is not before and 'id="health-card"' in response.text
    assert 'hx-swap-oob="true"' in response.text and rec.reloads == 1
    renamed = admin.post(
        "/admin/devices/audio",
        data=sim_form(id="x", name="Audio", group="Sound", **{"cfg-latency_ms": "5"}),
        headers=HX,
    )
    assert toast(renamed) == "Device saved"


def test_disabling_a_device_in_use_needs_save_anyway(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    data = sim_form(
        id="x", name="Audio console (simulated)", group="Sound", enabled="", **{"cfg-latency_ms": "20"}
    )
    blocked = admin.post("/admin/devices/audio", data=data, headers=HX)
    assert "would break controls that use the device" in blocked.text and "Save anyway" in blocked.text
    assert "every command binding is on a disabled device" in blocked.text
    device = svc.repo.get_device("audio")
    assert device is not None and device.enabled and rec.reloads == 0
    forced = admin.post("/admin/devices/audio", data={**data, "force": "1"}, headers=HX)
    assert forced.status_code == 200
    device = svc.repo.get_device("audio")
    assert device is not None and not device.enabled
    assert (
        svc.controls.health()["audio"].status.value == "disabled" and "room.volume" in svc.controls.broken()
    )


# --------------------------------------------------------------------------- delete
def test_delete_is_refused_while_referenced(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    page = admin.get("/admin/devices/audio").text
    assert "8 references" in page and "Volume → /main/st/mix/fader" in page
    assert re.search(r"<button[^>]*disabled[^>]*>.*?Delete device", page, re.S)
    refused = admin.post("/admin/devices/audio/delete", headers=HX)
    assert refused.status_code == 409 and "still used by" in toast(refused)
    assert svc.repo.get_device("audio") is not None and rec.reloads == 0


def test_delete_unreferenced_device(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    admin.post("/admin/devices/new", data=sim_form(), headers=HX)
    response = admin.post("/admin/devices/video/delete", headers=HX)
    assert response.status_code == 204 and response.headers["hx-redirect"] == "/admin/devices?deleted=video"
    assert svc.repo.get_device("video") is None and svc.devices.get("video") is None
    assert rec.reloads == 2 and rec.audit[-1][2] == {"op": "delete", "driver": "sim"}
    assert "Device “video” was deleted." in admin.get("/admin/devices?deleted=video").text


def test_health_from_reference_blocks_delete(admin: TestClient) -> None:
    admin.post("/admin/devices/new", data=sim_form(), headers=HX)
    admin.post(
        "/admin/devices/new",
        data=sim_form(id="mirror", name="Mirror", **{"cfg-health_from": "video"}),
        headers=HX,
    )
    refused = admin.post("/admin/devices/video/delete", headers=HX)
    assert refused.status_code == 409 and "Mirror borrows its health" in toast(refused)


# --------------------------------------------------------------------------- apply / discover / helpers
def test_apply_restarts_the_driver(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    before = svc.devices.get("audio")
    response = admin.post("/admin/devices/audio/apply", headers=HX)
    assert response.status_code == 200 and toast(response).startswith("Driver restarted")
    assert svc.devices.get("audio") is not before and 'id="health-card"' in response.text
    assert ("device_changed", "device:audio") in [(a, t) for a, t, _ in rec.audit]
    assert rec.audit[-1][2]["op"] == "restart"


def test_discover_lists_points(admin: TestClient) -> None:
    response = admin.post("/admin/devices/audio/discover", headers=HX)
    assert response.status_code == 200
    assert "/main/st/mix/fader" in response.text and 'data-copy="/dca/1/on"' in response.text
    assert "kind-chip" in response.text


def test_points_datalist_by_kind(admin: TestClient) -> None:
    levels = admin.get("/admin/devices/audio/points?kind=level", headers=HX).text
    assert levels.startswith('<datalist id="dl-audio-level"') and 'value="/dca/1/fader"' in levels
    assert 'value="/dca/1/on"' not in levels
    assert admin.get("/admin/devices/audio/points?kind=bogus").status_code == 404
    svc = svc_of(admin)
    admin.post("/admin/devices/new", data=sim_form(enabled=""), headers=HX)
    disabled = admin.get("/admin/devices/video/points?kind=level", headers=HX).text
    assert 'id="dl-video-level"' in disabled and "data-error" in disabled
    assert svc.devices.get("video") is None


def test_address_hint_shows_the_qlc_input_channel(admin: TestClient) -> None:
    svc = svc_of(admin)
    svc.repo.upsert_device(
        Device(id="qlc", name="QLC+ OSC", driver="qlcplus.osc", config={"host": "127.0.0.1"})
    )
    admin.portal.call(svc.controls.reload)  # type: ignore[union-attr]
    response = admin.get(
        "/admin/devices/qlc/address-hint",
        params={"kind": "recall", "field": "opt-0-b-0-address", "opt-0-b-0-address": "/look/full"},
        headers=HX,
    )
    assert response.status_code == 200 and 'id="opt-0-b-0-address-hint"' in response.text
    assert f"QLC+ input channel {qlc_ui_channel('/look/full')}" in response.text
    bad = admin.get(
        "/admin/devices/qlc/address-hint",
        params={"kind": "recall", "field": "b-0-address", "b-0-address": "Not A Path"},
    )
    assert "Not a valid OSC path" in bad.text
    assert (
        admin.get("/admin/devices/qlc/address-hint", params={"kind": "recall", "field": "x"}).status_code
        == 404
    )


# --------------------------------------------------------------------------- simulate
def test_simulate_card(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    driver = svc.devices.get("audio")
    assert driver is not None
    offline = admin.post("/admin/devices/audio/simulate", data={"action": "offline"}, headers=HX)
    assert offline.status_code == 200 and "offline" in toast(offline) and not driver.online  # type: ignore[attr-defined]
    assert wait_for(lambda: svc.controls.health()["audio"].status.value == "offline")
    online = admin.post("/admin/devices/audio/simulate", data={"action": "online"}, headers=HX)
    assert "online" in toast(online) and driver.online  # type: ignore[attr-defined]
    tune = admin.post(
        "/admin/devices/audio/simulate",
        data={"action": "tune", "latency_ms": "250", "drop_pct": "10"},
        headers=HX,
    )
    assert driver.latency_ms == 250 and 'value="250"' in tune.text and 'value="10"' in tune.text  # type: ignore[attr-defined]
    bad = admin.post("/admin/devices/audio/simulate", data={"action": "tune", "latency_ms": "-1"}, headers=HX)
    assert json.loads(bad.headers["hx-trigger"])["toast"]["kind"] == "error"
    admin.post(
        "/admin/devices/audio/simulate",
        data={"action": "tune", "latency_ms": "0", "drop_pct": "0"},
        headers=HX,
    )
    inject = admin.post(
        "/admin/devices/audio/simulate",
        data={"action": "inject", "point": "/main/st/mix/fader", "value": "50"},
        headers=HX,
    )
    assert "Injected" in toast(inject) and driver.value("/main/st/mix/fader") == 0.5  # type: ignore[attr-defined]
    assert wait_for(lambda: svc.controls.snapshot(["room.volume"])["room.volume"].value == 0.5)
    muted = admin.post(
        "/admin/devices/audio/simulate",
        data={"action": "inject", "point": "/main/st/mix/on", "value": "on"},
        headers=HX,
    )
    assert "Injected" in toast(muted) and driver.value("/main/st/mix/on") is True  # type: ignore[attr-defined]
    volume = admin.post("/admin/controls/room.volume/test", data={"op": "set", "value": "0"}, headers=HX)
    assert volume.status_code == 200
    assert wait_for(lambda: any(c.op == "level" for c in driver.history))  # type: ignore[attr-defined]
    history = admin.get("/admin/devices/audio").text
    assert re.search(r"/main/st/mix/fader</code><span[^>]*> 75 %</span>", history)
    nonsense = admin.post(
        "/admin/devices/audio/simulate", data={"action": "inject", "point": "/nope", "value": "1"}, headers=HX
    )
    assert "Pick a point" in toast(nonsense)
    assert [d["action"] for a, _t, d in rec.audit if a == "device_simulated"] == [
        "offline",
        "online",
        "tune",
        "tune",
        "inject",
        "inject",
    ]
    assert (
        admin.post("/admin/devices/audio/simulate", data={"action": "explode"}, headers=HX).status_code == 404
    )


# --------------------------------------------------------------------------- form generator
def test_field_specs_read_the_config_models() -> None:
    specs = {s.name: s for s in field_specs(X32Config)}
    host, port = specs["host"], specs["port"]
    assert host.kind == "str" and host.required and host.primary and host.max_length == 253
    assert port.kind == "int" and port.ge == 1 and port.le == 65535 and port.default == 10023
    assert specs["keepalive_s"].unit == "s" and specs["keepalive_s"].label == "Keep-alive interval"
    assert specs["fader_hz"].label == "Fader update rate"
    assert specs["connected_socket"].kind == "bool" and not specs["fader_hz"].primary
    assert specs["fader_hz"].unit == "Hz" and specs["fader_hz"].hint() == "5–60 Hz · default 30 Hz"
    ws = {s.name: s for s in field_specs(QlcWsConfig)}
    assert ws["url"].required and ws["url"].label == "URL" and ws["username"].optional
    sim = {s.name: s for s in field_specs(SimConfig)}
    assert sim["latency_ms"].unit == "ms" and sim["health_from"].optional


def test_parse_config_stores_only_non_defaults() -> None:
    specs = field_specs(SimConfig)
    config, errors = parse_config(
        SimConfig, specs, {"latency_ms": "0", "drop_rate": "25", "start_offline": "off"}
    )
    assert errors == {} and config == {"drop_rate": 0.25}  # typed in %, stored as 0..1
    config, errors = parse_config(SimConfig, specs, {"health_from": "Not An Id"})
    assert config is None and "health_from" in errors
    x32 = field_specs(X32Config)
    config, errors = parse_config(X32Config, x32, {"host": "10.0.0.2", "offline_after_s": "1"})
    assert config is None and errors == {"__all__": "Offline_after_s must be at least twice keepalive_s"}
    config, errors = parse_config(X32Config, x32, {"host": "10.0.0.2"})
    assert errors == {} and config == {"host": "10.0.0.2"}  # absent switches keep their defaults


def test_secret_error() -> None:
    assert secret_error("") is None and secret_error("file:qlc_web_password") is None
    assert secret_error("env:AUTOMATION_SECRET_QLC") is None
    for bad in ("hunter2", "file:pin_pepper", "env:PATH", "file:../x"):
        assert secret_error(bad) is not None


def test_a_stale_device_link_shows_the_admin_shell(admin: TestClient) -> None:
    """Wave 4 F15: a deleted or renamed device used to answer one raw text/plain line."""
    page = admin.get("/admin/devices/nope")
    assert page.status_code == 404 and "text/html" in page.headers["content-type"]
    assert "admin-shell" in page.text and "This device doesn't exist" in page.text
    assert 'href="/admin"' in page.text
    refused = admin.post("/admin/devices/nope/delete", headers={"HX-Request": "true"})
    assert refused.status_code == 404 and '"kind":"error"' in refused.headers["hx-trigger"]
