"""Dashboard behaviour added after the gate reviews: idle timeout vs. background refreshes, read-only
Run validation that matches the card, unknown levels, panel presence rows, lockout counting, the
activity card (order, privacy) and the escaped JSON data block."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.api.support import HX, app_settings, running, signed_in, svc_of

from automation_server.clock import FakeClock
from automation_server.core.model import ActorType, Binding, Control, ControlKind, Option, Section, SiteConfig
from automation_server.core.state import ControlState, Status
from automation_server.db.repo import AuditRecord
from automation_server.drivers.base import BindingErrorEvent
from automation_server.settings import Settings
from automation_server.web.components.controls import json_block
from automation_server.web.pages.admin import dashboard
from automation_server.web.pages.admin.dashboard import activity_summary

PARTIALS = (
    "/admin/dashboard/panels",
    "/admin/dashboard/activity",
    "/admin/dashboard/integrity",
    "/admin/dashboard/live",
)
BACKGROUND = {"hx-request": "true"}


@pytest.fixture
def client(make_settings: Callable[..., Settings]) -> Iterator[TestClient]:
    with running(app_settings(make_settings)) as test_client:
        yield test_client


@pytest.fixture
def admin(client: TestClient) -> TestClient:
    signed_in(client, "alice", role="admin")
    return client


# --------------------------------------------------------------------------- idle timeout
def test_background_refreshes_do_not_keep_an_idle_session_alive(
    make_settings: Callable[..., Settings],
) -> None:
    """Three gates: the socket-triggered partials touched the session, so a dashboard left open
    never reached the 30-minute idle timeout (architecture §9.2)."""
    clock = FakeClock()
    with running(app_settings(make_settings), clock=clock) as client:
        signed_in(client, "alice")
        svc = svc_of(client)
        for _ in range(3):  # 10, 20, 29 minutes: refreshes keep working while the session lives
            client.portal.call(clock.advance, 9.66 * 60)
            for path in PARTIALS:
                assert client.get(path, headers=BACKGROUND).status_code == 200, path
        client.portal.call(clock.advance, 2 * 60.0)  # 31 minutes without user activity
        response = client.get("/admin/dashboard/activity", headers=BACKGROUND, follow_redirects=False)
        assert response.status_code == 401 and response.headers["hx-redirect"] == "/login"
        assert svc.repo.list_sessions() == []


def test_page_loads_and_actions_still_count_as_activity(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with running(app_settings(make_settings), clock=clock) as client:
        signed_in(client, "alice")
        client.portal.call(clock.advance, 25 * 60.0)
        assert client.get("/admin").status_code == 200  # a page load touches the session
        client.portal.call(clock.advance, 25 * 60.0)
        assert client.post("/admin/validate", headers=HX).status_code == 200  # so does an action
        client.portal.call(clock.advance, 25 * 60.0)
        assert client.get("/admin/dashboard/integrity", headers=BACKGROUND).status_code == 200


# --------------------------------------------------------------------------- run validation
def test_run_validation_counts_runtime_binding_errors(admin: TestClient) -> None:
    """UX gate (high): the toast said "passed" while the card it swapped in showed errors."""
    svc = svc_of(admin)
    admin.portal.call(_binding_error, svc, "audio", "/dca/2/fader", "no such fader")
    response = admin.post("/admin/validate", headers=HX)
    assert response.status_code == 200
    assert "1 error" in response.text and "no such fader" in response.text
    assert (
        '"kind":"error"' in response.headers["hx-trigger"] and "passed" not in response.headers["hx-trigger"]
    )
    live = response.text.split('id="dash-live"', 1)[1]
    assert re.search(r'data-control="room\.music"[^>]*data-broken="true"', live)  # "Needs setup" now


async def _binding_error(svc: Any, device: str, address: str, error: str) -> None:
    import asyncio

    svc.controls.on_driver_event(BindingErrorEvent(device_id=device, address=address, error=error))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if svc.controls.broken():
            return


def test_run_validation_never_applies_anything(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = svc_of(admin)
    driver = svc.devices.get("audio")

    async def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("Run validation must not reload or restart anything")

    monkeypatch.setattr(svc.controls, "reload", refuse)
    monkeypatch.setattr(svc.controls, "load", refuse)
    monkeypatch.setattr(svc.devices, "apply", refuse)
    with svc.db.connect() as conn:  # a saved device change waiting for Apply
        conn.exec_driver_sql("UPDATE devices SET name = 'Renamed console' WHERE id = 'audio'")
    response = admin.post("/admin/validate", headers=HX)
    assert response.status_code == 200
    assert "Saved changes are not live yet" in response.text
    assert '"kind":"warning"' in response.headers["hx-trigger"]
    assert svc.devices.get("audio") is driver and svc.controls.site.device("audio").name != "Renamed console"  # type: ignore[union-attr]


def test_the_run_result_gives_way_to_a_newly_applied_configuration(admin: TestClient) -> None:
    svc = svc_of(admin)
    with svc.db.connect() as conn:
        conn.exec_driver_sql("UPDATE bindings SET address = 'bad address' WHERE address = '/dca/1/fader'")
    assert "1 error" in admin.post("/admin/validate", headers=HX).text
    with svc.db.connect() as conn:
        conn.exec_driver_sql("UPDATE bindings SET address = '/dca/1/fader' WHERE address = 'bad address'")
    admin.portal.call(svc.controls.reload)  # an admin save elsewhere makes a new configuration live
    card = admin.get("/admin/dashboard/integrity", headers=BACKGROUND).text
    assert "Valid" in card and "Checked when applied" in card


# --------------------------------------------------------------------------- unknown levels
def test_an_unknown_level_is_marked_and_can_be_set_from_the_dashboard(admin: TestClient) -> None:
    html = admin.get("/admin").text
    assert "No value yet · click the track to set it" in html
    with admin.websocket_connect("/ws/admin") as ws:
        ws.send_json({"type": "hello", "build": "x"})
        ws.send_json({"type": "cmd", "id": 1, "control": "room.brightness", "op": "set", "value": 0.8})
        for _ in range(20):
            message = ws.receive_json()
            if message["type"] == "ack":
                break
        assert message["ok"] is True and message["applied"] == 0.8
    state = admin.get("/api/v1/controls/room.brightness").json()["state"]
    assert state["value"] == 0.8 and state["status"] != "unknown"
    resend = admin.post("/admin/live/room.brightness/resend", headers=HX)
    assert "sent again" in resend.headers["hx-trigger"]


# --------------------------------------------------------------------------- simulate inject
def test_inject_skips_a_scene_whose_only_readable_option_is_active() -> None:
    """Reviewer + security gates: ``secrets.choice([])`` raised IndexError (a 500)."""
    scene = Control(
        id="room.scene",
        kind=ControlKind.SCENE_GROUP,
        label="Scene",
        options=(
            Option(
                key="on",
                label="On",
                bindings=(Binding(device="d", address="/a"), Binding(device="d", address="/b")),
            ),
            Option(key="off", label="Off", bindings=(Binding(device="d", address="/c", role="command"),)),
        ),
    )

    @dataclass
    class _Store:
        states: dict[str, ControlState] = field(default_factory=dict)

        def get(self, control_id: str) -> ControlState | None:
            return self.states.get(control_id)

    @dataclass
    class _Controls:
        site: Any

    @dataclass
    class _Svc:
        controls: Any
        store: Any

    @dataclass
    class _Service:  # the ControlService surface core.simulate reads
        site: Any
        store: Any

    site = SiteConfig.model_construct(controls=(scene,), devices=(), panels=())
    svc = _Svc(_Controls(site), _Store({"room.scene": ControlState(value="on", status=Status.CONFIRMED)}))
    svc.controls_service = _Service(site, svc.store)  # type: ignore[attr-defined]

    class _Driver:
        def value(self, address: str) -> Any:
            return address in ("/a", "/b")

    from automation_server.core.simulate import _pick_injection

    assert _pick_injection(svc.controls_service, "d", _Driver()) is None  # type: ignore[arg-type]


# --------------------------------------------------------------------------- panels presence
class _FakeSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        return None


CHROMIUM_LINUX = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chromium/130.0 Chrome/130.0"
)


def test_online_panels_show_their_kiosk_and_the_api_reports_presence(admin: TestClient) -> None:
    svc = svc_of(admin)
    conn = admin.portal.call(
        partial(
            svc.hub.register,
            _FakeSocket(),  # type: ignore[arg-type]
            kind="panel",
            panel_slug="main",
            ip="198.51.100.21",
            user_agent=CHROMIUM_LINUX,
            elev_hash="e" * 64,
        )
    )
    conn.build = "old-build"
    conn.section = Section.ADVANCED
    card = admin.get("/admin/dashboard/panels", headers=BACKGROUND).text
    assert "1 of 1 online" in card and "198.51.100.21" in card and "Chromium on Linux" in card
    assert "old-build" in card and "is-stale" in card  # an older build than the server's
    assert "Advanced" in card and "dash-elev" in card
    status = admin.get("/api/v1/status").json()
    assert status["panels_online"] == 1
    panels = admin.get("/api/v1/panels").json()
    assert panels[0]["online"] == 1 and panels[0]["connections"][0]["ip"] == "198.51.100.21"
    admin.portal.call(svc.hub.unregister, conn)
    offline = admin.get("/admin/dashboard/panels", headers=BACKGROUND).text
    assert "0 of 1 online" in offline and "seen just now" in offline and "198.51.100.21" in offline


def test_an_online_kiosk_row_is_short_enough_for_the_card(admin: TestClient) -> None:
    svc = svc_of(admin)
    conn = admin.portal.call(
        partial(svc.hub.register, _FakeSocket(), kind="panel", panel_slug="main", ip="198.51.100.22")  # type: ignore[arg-type]
    )
    card = admin.get("/admin/dashboard/panels", headers=BACKGROUND).text
    assert ">just now<" in card and "connected just now" not in card.split('title="Connected just now"')[-1]
    admin.portal.call(svc.hub.unregister, conn)


# --------------------------------------------------------------------------- lockouts
def test_lockouts_count_distinct_subjects(admin: TestClient) -> None:
    svc = svc_of(admin)
    throttle = svc.auth.login_throttle
    for _ in range(throttle.free + 1):  # one attacker, one username, one address
        throttle.attempt("u:mallory", "ip:10.0.0.9", subject="mallory")
    for _ in range(throttle.free + 1):  # the same account through a known-client key, same address
        throttle.attempt("u:mallory@10.0.0.9", "setup:ip:10.0.0.9")
    count, detail = dashboard._lockouts(svc)
    assert count == 2 and detail == "1 account, 1 address"
    card = admin.get("/admin/dashboard/integrity", headers=BACKGROUND).text
    assert 'title="1 account, 1 address"' in card


# --------------------------------------------------------------------------- activity
def _row(action: str, ts: datetime, row_id: int, **kw: Any) -> AuditRecord:
    return AuditRecord(ts=ts, action=action, id=row_id, **kw)


def test_failed_sign_ins_never_show_what_was_typed_for_unknown_accounts(admin: TestClient) -> None:
    site = svc_of(admin).controls.site
    now = datetime.now(UTC)
    typo = _row("login_fail", now, 1, actor_type=ActorType.USER, actor_id="hunter2-my-password",
                detail={"reason": "unknown_user"}, ip="10.0.0.5")  # fmt: skip
    throttled = _row("login_fail", now, 2, actor_type=ActorType.USER, actor_id="s3cret",
                     detail={"reason": "throttled"}, ip="10.0.0.5")  # fmt: skip
    known = _row("login_fail", now, 3, actor_type=ActorType.USER, actor_id="alice",
                 detail={"reason": "bad_password"}, ip="10.0.0.5")  # fmt: skip
    names = frozenset({"alice"})
    assert activity_summary(typo, site, {}, names) == ("Sign-in failed", "unknown user · 10.0.0.5")
    assert activity_summary(throttled, site, {}, names)[1] == "unknown user · 10.0.0.5"
    assert activity_summary(known, site, {}, names) == ("Sign-in failed", "alice · 10.0.0.5")


def test_recent_activity_is_in_time_order(admin: TestClient) -> None:
    svc = svc_of(admin)
    admin.portal.call(svc.audit.flush)
    base = datetime.now(UTC) + timedelta(minutes=5)
    # a coalesced slider row is written after a later event, stamped with the time its drag started
    svc.repo.insert_audit(
        [
            AuditRecord(
                ts=base + timedelta(seconds=2),
                actor_type=ActorType.USER,
                actor_id="alice",
                action="device_simulated",
                target="audio",
                detail={"action": "inject"},
            ),
            AuditRecord(
                ts=base + timedelta(seconds=1),
                actor_type=ActorType.USER,
                actor_id="alice",
                action="control_command",
                target="room.volume",
                detail={"op": "set", "value": 0.5},
            ),
        ]
    )
    html = admin.get("/admin/dashboard/activity", headers=BACKGROUND).text
    assert html.index("device_simulated") < html.index("control_command")


# --------------------------------------------------------------------------- JSON data block
def test_the_json_data_block_cannot_be_broken_out_of() -> None:
    from fasthtml.common import to_xml

    html = to_xml(json_block({"build": "</script><!--<b>&"}, id="cfg"))
    body = html.split(">", 1)[1].rsplit("</script>", 1)[0]
    assert "<" not in body and ">" not in body and "&" not in body
    assert "\\u003c/script\\u003e" in body
    import json

    assert json.loads(body) == {"build": "</script><!--<b>&"}


def test_the_dashboard_has_an_offline_banner(admin: TestClient) -> None:
    html = admin.get("/admin").text
    assert 'class="banner dash-offline"' in html and "Reconnecting to the server" in html
