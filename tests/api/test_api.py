"""``/api/v1`` (architecture §4.4): permissions, JSON everywhere (also 404s), ``no-store``, the JSON
content-type requirement for mutations, admin-only OpenAPI and no Swagger UI."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from tests.api.support import app_settings, running, signed_in, svc_of

from automation_server.settings import Settings

GETS = (
    "/api/v1/status",
    "/api/v1/controls",
    "/api/v1/controls/room.volume",
    "/api/v1/devices",
    "/api/v1/panels",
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


def _json(response) -> object:  # type: ignore[no-untyped-def]
    assert response.headers["content-type"].startswith("application/json"), response.headers["content-type"]
    return response.json()


# --------------------------------------------------------------------------- authorization
def test_everything_needs_a_session(client: TestClient) -> None:
    for path in (*GETS, "/api/openapi.json"):
        response = client.get(path)
        assert response.status_code == 401, path
        assert response.headers["cache-control"] == "no-store", path
        _json(response)
    action = client.post("/api/v1/controls/room.volume/actions", json={"op": "set", "value": 0.5})
    assert action.status_code == 401


def test_operator_reads_and_operates_but_does_not_configure(operator: TestClient) -> None:
    for path in GETS:
        response = operator.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-store", path
    assert operator.get("/api/openapi.json").status_code == 403
    action = operator.post("/api/v1/controls/room.volume/actions", json={"op": "set", "value": 0.5})
    assert action.status_code == 200


def test_openapi_is_admin_only_and_there_is_no_swagger_ui(admin: TestClient) -> None:
    schema = _json(admin.get("/api/openapi.json"))
    assert isinstance(schema, dict) and "/api/v1/controls/{control_id}/actions" in schema["paths"]
    for path in ("/api/docs", "/docs", "/redoc", "/openapi.json"):
        assert admin.get(path).status_code == 404, path


# --------------------------------------------------------------------------- reads
def test_status(admin: TestClient) -> None:
    body = _json(admin.get("/api/v1/status"))
    assert isinstance(body, dict)
    assert body["ok"] is True and body["build"] == svc_of(admin).build
    assert body["controls"] == 10 and body["panels"] == 1 and body["panels_online"] == 0
    assert {d["id"] for d in body["devices"]} == {"lights", "audio"}


def test_controls_carry_definitions_and_state(admin: TestClient) -> None:
    controls = _json(admin.get("/api/v1/controls"))
    assert isinstance(controls, list) and len(controls) == 10
    lights = next(c for c in controls if c["id"] == "room.lights")
    assert lights["kind"] == "scene_group" and [o["key"] for o in lights["options"]][:2] == ["full", "half"]
    assert lights["devices"] == ["lights"] and lights["broken"] is None
    assert set(lights["state"]) >= {"value", "status", "available", "seq", "origin", "error"}
    volume = _json(admin.get("/api/v1/controls/room.volume"))
    assert isinstance(volume, dict) and volume["display"] == "x32_db" and volume["hard_max"] == 1.0


def test_unknown_things_are_json_404s(admin: TestClient) -> None:
    odd = ("/api/v1/controls/NOPE", "/api/v1/controls/x..y", "/api/v1/controls/" + "a" * 300)
    for path in ("/api/v1/controls/no.such", "/api/v1/nothing", "/api/x", *odd):
        response = admin.get(path)
        assert response.status_code == 404, path  # never a 422 echoing the id back
        assert "detail" in _json(response)  # type: ignore[operator]
        assert "a" * 100 not in response.text
    post = admin.post("/api/v1/controls/no.such/actions", json={"op": "set", "value": 0.1})
    assert post.status_code == 404 and post.headers["content-type"].startswith("application/json")
    post = admin.post("/api/v1/controls/Bad_Id/actions", json={"op": "set", "value": 0.1})
    assert post.status_code == 404


def test_the_api_has_only_the_planned_endpoints(admin: TestClient) -> None:
    """implementation-plan Critic R4: discovery and device restart are admin-page actions only."""
    assert admin.get("/api/v1/devices/audio/discover").status_code == 404
    assert admin.post("/api/v1/devices/audio/restart", json={}).status_code in (404, 405)
    paths = set(_json(admin.get("/api/openapi.json"))["paths"])  # type: ignore[index]
    assert paths == {
        "/api/v1/status",
        "/api/v1/controls",
        "/api/v1/controls/{control_id}",
        "/api/v1/controls/{control_id}/actions",
        "/api/v1/devices",
        "/api/v1/panels",
    }


def test_devices_report_health_and_capabilities(admin: TestClient) -> None:
    devices = _json(admin.get("/api/v1/devices"))
    assert isinstance(devices, list)
    lights = next(d for d in devices if d["id"] == "lights")
    assert lights["driver"] == "sim" and lights["health"] == "online" and lights["group"] == "Lights"
    assert {"recall", "level", "mute", "read", "subscribe"} <= set(lights["capabilities"])


def test_panels_include_presence(admin: TestClient) -> None:
    panels = _json(admin.get("/api/v1/panels"))
    assert panels == [
        {
            "slug": "main",
            "name": "Main Room",
            "theme": "dark",
            "auth_mode": "pairing",
            "online": 0,
            "connections": [],
        }
    ]


# --------------------------------------------------------------------------- actions
def test_action_returns_the_ack_and_state(admin: TestClient) -> None:
    response = admin.post("/api/v1/controls/room.volume/actions", json={"op": "set", "value": 0.5})
    body = _json(response)
    assert response.status_code == 200 and isinstance(body, dict)
    assert body["ok"] is True and body["applied"] == 0.5 and body["code"] is None
    assert body["state"]["value"] == 0.5 and body["state"]["origin"] == "api"
    assert body["state"]["status"] in ("pending", "confirmed")
    again = _json(admin.post("/api/v1/controls/room.lights/actions", json={"op": "select", "value": "half"}))
    assert isinstance(again, dict) and again["ok"] is True
    svc = svc_of(admin)
    admin.portal.call(svc.audit.drain)
    rows = svc.repo.query_audit(action="control_command", target="room.lights")
    assert rows and rows[0].actor_id == "alice" and rows[0].detail["conn"] == "api"


def test_refused_actions_keep_the_ack_shape(admin: TestClient) -> None:
    invalid = admin.post("/api/v1/controls/room.volume/actions", json={"op": "select", "value": "full"})
    assert invalid.status_code == 422
    body = _json(invalid)
    assert isinstance(body, dict) and body["ok"] is False and body["code"] == "invalid"
    svc = svc_of(admin)
    admin.portal.call(_set_offline, svc)
    offline = admin.post("/api/v1/controls/room.volume/actions", json={"op": "set", "value": 0.3})
    assert offline.status_code == 409
    assert _json(offline)["code"] == "unavailable"  # type: ignore[index]


async def _set_offline(svc) -> None:  # type: ignore[no-untyped-def]
    import asyncio

    svc.devices.get("audio").set_online(False)
    for _ in range(50):
        await asyncio.sleep(0.01)
        if svc.store.get("room.volume").available is False:
            return


def test_actions_need_a_json_body(admin: TestClient) -> None:
    no_origin = admin.post("/api/v1/controls/room.volume/actions", data={"op": "set", "value": "0.5"})
    assert no_origin.status_code == 403  # a cookie-authenticated form post without Origin: CSRF refusal
    form = admin.post(
        "/api/v1/controls/room.volume/actions",
        data={"op": "set", "value": "0.5"},
        headers={"origin": "http://testserver"},
    )
    assert form.status_code == 415  # same-origin, but not JSON
    text = admin.post(
        "/api/v1/controls/room.volume/actions",
        content='{"op": "set", "value": 0.5}',
        headers={"content-type": "text/plain", "origin": "http://testserver"},
    )
    assert text.status_code == 415 and text.headers["cache-control"] == "no-store"
    vendor = admin.post(
        "/api/v1/controls/room.volume/actions",
        content='{"op": "set", "value": 0.5}',
        headers={
            "content-type": "application/vnd.example+json; charset=utf-8",
            "origin": "http://testserver",
        },
    )
    assert vendor.status_code == 200


def test_action_bodies_are_validated(admin: TestClient) -> None:
    extra = admin.post("/api/v1/controls/room.volume/actions", json={"op": "set", "value": 0.5, "x": 1})
    assert extra.status_code == 422
    nan = admin.post(
        "/api/v1/controls/room.volume/actions",
        content='{"op": "set", "value": NaN}',
        headers={"content-type": "application/json"},
    )
    assert nan.status_code == 422 and nan.json()["detail"][0]["type"] == "json_invalid"
    garbage = admin.post(
        "/api/v1/controls/room.volume/actions", content="{nope", headers={"content-type": "application/json"}
    )
    assert garbage.status_code == 422
    wrong_type = admin.post("/api/v1/controls/room.volume/actions", json={"op": "set", "value": [1]})
    assert wrong_type.status_code == 422 and "input" not in wrong_type.json()["detail"][0]
    assert admin.post("/api/v1/controls/room.volume/actions", json=[1, 2]).status_code == 422
