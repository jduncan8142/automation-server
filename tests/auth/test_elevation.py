"""PIN elevation bound to one panel and one browser (architecture §9.5, critic C2)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from automation_server.app import create_app
from automation_server.auth.elevation import (
    ElevationStore,
    clear_elevation_cookie,
    elevation_sweeper,
    hash_elev_id,
    set_elevation_cookie,
)
from automation_server.auth.guards import client_ip, elevation_cookie, elevation_of, panel_credential
from automation_server.auth.panels import attempt_pairing_async, set_panel_cookie
from automation_server.auth.pin import attempt_pin_async
from automation_server.auth.throttle import retry_after_header
from automation_server.clock import FakeClock
from automation_server.core.model import PanelAuthMode
from automation_server.services import Services, services
from automation_server.settings import Settings

Tick = Callable[[float], None]
PIN = "246810"
SAME_ORIGIN = {"origin": "http://testserver"}


# --------------------------------------------------------------------------- store
@pytest.fixture
def store(fake_clock: FakeClock) -> ElevationStore:
    return ElevationStore(fake_clock, idle_s=120, absolute_s=900)


def test_elevation_is_bound_to_cookie_panel_and_holder(store: ElevationStore) -> None:
    elev_id = store.start(1, "token:a")
    assert len(elev_id) >= 43
    assert store.check(elev_id, panel_id=1, holder="token:a") is not None
    assert store.check(elev_id, panel_id=2, holder="token:a") is None  # another panel
    assert store.check(elev_id, panel_id=1, holder="token:b") is None  # another browser's credential
    assert store.check(store.start(1, "token:b"), panel_id=1, holder="token:a") is None
    assert store.check(None, panel_id=1, holder="token:a") is None
    assert store.check("forged", panel_id=1, holder="token:a") is None
    assert store.check("x" * 1000, panel_id=1, holder="token:a") is None
    assert store.check(elev_id, panel_id=1, holder="token:a") is not None  # mismatches did not end it


def test_idle_timeout_and_touch(store: ElevationStore, tick: Tick) -> None:
    elev_id = store.start(1, "ip:10.0.0.5")
    tick(119)
    assert store.touch(elev_id, panel_id=1, holder="ip:10.0.0.5")
    tick(119)
    assert store.check(elev_id, panel_id=1, holder="ip:10.0.0.5", touch=False) is not None
    assert store.expires_in(elev_id) == pytest.approx(1.0)
    tick(1)
    assert store.check(elev_id, panel_id=1, holder="ip:10.0.0.5") is None
    assert store.expires_in(elev_id) is None
    assert not store.touch(elev_id, panel_id=1, holder="ip:10.0.0.5")


def test_absolute_timeout_despite_activity(store: ElevationStore, tick: Tick) -> None:
    elev_id = store.start(1, "token:a")
    for _ in range(8):  # active every 110 s for 880 s
        tick(110)
        assert store.check(elev_id, panel_id=1, holder="token:a") is not None
    assert store.expires_in(elev_id) == pytest.approx(20.0)
    tick(20)
    assert store.check(elev_id, panel_id=1, holder="token:a") is None


def test_sweep_returns_expired_hashes_once(store: ElevationStore, tick: Tick) -> None:
    short = store.start(1, "token:a")
    tick(100)
    kept = store.start(1, "token:b")
    tick(20)
    assert store.sweep() == [hash_elev_id(short)]
    assert store.sweep() == []
    assert store.check(kept, panel_id=1, holder="token:b") is not None and len(store) == 1


def test_end_end_panel_end_holder(store: ElevationStore) -> None:
    a = store.start(1, "token:a")
    b = store.start(1, "token:b")
    c = store.start(2, "token:a")
    assert store.end(a) and not store.end(a) and not store.end(None)
    assert store.end_panel(1) == [hash_elev_id(b)]
    assert store.end_holder("token:a") == [hash_elev_id(c)]
    assert len(store) == 0
    with pytest.raises(ValueError):
        store.start(1, "")


def test_configure_is_live(store: ElevationStore, tick: Tick) -> None:
    elev_id = store.start(1, "token:a")
    store.configure(idle_s=30, absolute_s=60)
    tick(30)
    assert store.check(elev_id, panel_id=1, holder="token:a") is None


async def test_sweeper_notifies_the_listener(store: ElevationStore, fake_clock: FakeClock) -> None:
    ended: list[str] = []

    class Listener:
        def publish_elevation_end(self, elev_hash: str) -> None:
            ended.append(elev_hash)

    elev_id = store.start(1, "token:a")
    task = asyncio.create_task(elevation_sweeper(store, Listener(), fake_clock, interval_s=1.0))
    try:
        await fake_clock.advance(119)
        assert ended == []
        await fake_clock.advance(2)
        assert ended == [hash_elev_id(elev_id)]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_sweeper_survives_a_failing_listener(store: ElevationStore, fake_clock: FakeClock) -> None:
    """Gate finding: one exception from the hub ended the sweeper for good (and lost the rest of the
    batch), so kiosks stayed on the advanced page after expiry."""
    ended: list[str] = []
    failures = 0

    class FlakyListener:
        def publish_elevation_end(self, elev_hash: str) -> None:
            nonlocal failures
            if failures == 0:
                failures += 1
                raise RuntimeError("hub not ready")
            ended.append(elev_hash)

    first, second = store.start(1, "token:a"), store.start(2, "token:b")
    task = asyncio.create_task(elevation_sweeper(store, FlakyListener(), fake_clock, interval_s=1.0))
    try:
        await fake_clock.advance(121)
        assert failures == 1 and len(ended) == 1  # the other hash of the same batch was still published
        assert ended[0] in {hash_elev_id(first), hash_elev_id(second)}
        third = store.start(3, "token:c")
        await fake_clock.advance(121)
        assert ended[-1] == hash_elev_id(third) and not task.done()  # still sweeping
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_elevation_cookie_attributes() -> None:
    response = Response()
    set_elevation_cookie(response, "e1", https=False)
    header = response.headers["set-cookie"]
    assert header.startswith("as_elev=e1;") and "HttpOnly" in header and "SameSite=strict" in header
    assert (
        "Path=/" in header and "Max-Age" not in header and "expires" not in header.lower()
    )  # session cookie
    assert "Secure" not in header
    secure = Response()
    set_elevation_cookie(secure, "e1", https=True)
    assert (
        secure.headers["set-cookie"].startswith("__Host-as_elev=e1;")
        and "Secure" in secure.headers["set-cookie"]
    )
    cleared = Response()
    clear_elevation_cookie(cleared, https=False)
    assert "Max-Age=0" in cleared.headers["set-cookie"]


# --------------------------------------------------------------------------- end to end, per browser
async def _t_pair(request: Request) -> Response:
    svc = services(request)
    form = await request.form()
    attempt = await attempt_pairing_async(
        svc.auth.panels,
        svc.auth.pair_throttle,
        code=str(form.get("code", "")),
        client_ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
        audit=svc.audit,
    )
    if attempt.throttled:
        return PlainTextResponse(
            "wait", 429, headers={"Retry-After": retry_after_header(attempt.retry_after)}
        )
    if attempt.result is None:
        return PlainTextResponse("wrong code", 401)
    response = JSONResponse({"slug": attempt.result.credential.slug})
    set_panel_cookie(response, attempt.result.cookie_value, https=svc.settings.server.https)
    return response


async def _t_pin(request: Request) -> Response:
    svc = services(request)
    slug = request.path_params["slug"]
    cred = panel_credential(request, slug)
    if cred is None:
        return PlainTextResponse("no panel credential", 401)
    form = await request.form()
    attempt = await attempt_pin_async(
        svc.auth.pins,
        svc.auth.pin_throttle,
        svc.auth.pin_failures,
        pin=str(form.get("pin", "")),
        panel_id=cred.panel_id,
        holder=cred.holder,
        panel_slug=slug,
        ip=client_ip(request),
        audit=svc.audit,
    )
    if attempt.throttled:
        return PlainTextResponse(
            "locked", 429, headers={"Retry-After": retry_after_header(attempt.retry_after)}
        )
    if not attempt.ok:
        return PlainTextResponse("Incorrect PIN", 401)
    response = PlainTextResponse("elevated")
    set_elevation_cookie(response, svc.auth.elevations.start(cred.panel_id, cred.holder), https=False)
    return response


def _t_advanced(request: Request) -> Response:
    cred = panel_credential(request, request.path_params["slug"])
    if cred is None:
        return PlainTextResponse("no panel credential", 401)
    if elevation_of(request, cred) is None:
        return PlainTextResponse("not elevated", 403)
    return PlainTextResponse("advanced")


async def _t_lock(request: Request) -> Response:
    services(request).auth.elevations.end(elevation_cookie(request))
    response = PlainTextResponse("locked")
    clear_elevation_cookie(response, https=False)
    return response


TEST_ROUTES = [
    Route("/t/pair", _t_pair, methods=["POST"]),
    Route("/t/panel/{slug}/pin", _t_pin, methods=["POST"]),
    Route("/t/panel/{slug}/advanced", _t_advanced, methods=["GET"]),
    Route("/t/panel/{slug}/lock", _t_lock, methods=["POST"]),
]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def kiosk_client(make_settings: Callable[..., Settings], clock: FakeClock) -> Iterator[TestClient]:
    app = create_app(make_settings(), clock=clock)
    app.router.routes[0:0] = TEST_ROUTES
    with TestClient(app) as client:
        svc: Services = client.app_state["services"]
        svc.auth.pins.set_pin(PIN, length=6)
        yield client


def new_jar(client: TestClient) -> Any:
    """An empty cookie jar of the TestClient's own HTTP library (one jar = one browser profile)."""
    return type(client.cookies)()


@contextmanager
def as_browser(client: TestClient, jar: Any) -> Iterator[TestClient]:
    """Use ``jar`` as the client's cookie jar for a while."""
    client.cookies = jar
    try:
        yield client
    finally:
        jar.clear()
        jar.update(client.cookies)
        client.cookies = new_jar(client)


def _pair(client: TestClient, jar: Any, slug: str = "main") -> None:
    svc: Services = client.app_state["services"]
    code, _ = svc.auth.panels.issue_pairing_code(slug)
    with as_browser(client, jar) as browser:
        assert browser.post("/t/pair", data={"code": code}, headers=SAME_ORIGIN).status_code == 200


def test_second_browser_on_the_same_slug_is_not_elevated(kiosk_client: TestClient) -> None:
    wall, second, thief = new_jar(kiosk_client), new_jar(kiosk_client), new_jar(kiosk_client)
    _pair(kiosk_client, wall)
    _pair(kiosk_client, second)  # a second kiosk on the same wall, with its own credential
    with as_browser(kiosk_client, wall) as browser:
        assert browser.get("/t/panel/main/advanced").status_code == 403
        assert browser.post("/t/panel/main/pin", data={"pin": PIN}, headers=SAME_ORIGIN).status_code == 200
        assert browser.get("/t/panel/main/advanced").status_code == 200
        stolen_elev = browser.cookies.get("as_elev")
    with as_browser(kiosk_client, second) as browser:
        assert browser.get("/t/panel/main/advanced").status_code == 403  # same slug, own credential
        browser.cookies.set("as_elev", stolen_elev or "")  # even with the first browser's elevation cookie
        assert browser.get("/t/panel/main/advanced").status_code == 403  # holder mismatch
    with as_browser(kiosk_client, thief) as browser:  # no panel credential at all
        assert browser.get("/t/panel/main/advanced").status_code == 401
    with as_browser(kiosk_client, wall) as browser:
        assert browser.get("/t/panel/main/advanced").status_code == 200  # the wall panel is unaffected


def test_open_mode_phone_on_the_wifi_is_not_elevated(kiosk_client: TestClient) -> None:
    svc: Services = kiosk_client.app_state["services"]
    panel = svc.repo.get_panel("main")
    assert panel is not None
    svc.repo.upsert_panel(panel.model_copy(update={"auth_mode": PanelAuthMode.OPEN}))
    wall, phone = new_jar(kiosk_client), new_jar(kiosk_client)
    with as_browser(kiosk_client, wall) as browser:
        assert browser.post("/t/panel/main/pin", data={"pin": PIN}, headers=SAME_ORIGIN).status_code == 200
        assert browser.get("/t/panel/main/advanced").status_code == 200
    with as_browser(kiosk_client, phone) as browser:  # same slug (and here even the same IP), no as_elev
        assert browser.get("/t/panel/main/advanced").status_code == 403


def test_wrong_pin_lockout_and_expiry_end_to_end(kiosk_client: TestClient, clock: FakeClock) -> None:
    wall = new_jar(kiosk_client)
    _pair(kiosk_client, wall)
    with as_browser(kiosk_client, wall) as browser:
        codes = [
            browser.post("/t/panel/main/pin", data={"pin": "000000"}, headers=SAME_ORIGIN).status_code
            for _ in range(5)
        ]
        assert codes == [401] * 5
        locked = browser.post("/t/panel/main/pin", data={"pin": PIN}, headers=SAME_ORIGIN)
        assert locked.status_code == 429 and locked.headers["retry-after"] == "30"
        kiosk_client.portal.call(clock.advance, 30)  # type: ignore[union-attr]
        assert browser.post("/t/panel/main/pin", data={"pin": PIN}, headers=SAME_ORIGIN).status_code == 200
        assert browser.get("/t/panel/main/advanced").status_code == 200
        kiosk_client.portal.call(clock.advance, 121)  # type: ignore[union-attr]  # idle 2 min; sweeper runs
        assert browser.get("/t/panel/main/advanced").status_code == 403
        svc: Services = kiosk_client.app_state["services"]
        assert len(svc.auth.elevations) == 0  # the background sweeper removed it


def test_lock_ends_the_elevation(kiosk_client: TestClient) -> None:
    wall = new_jar(kiosk_client)
    _pair(kiosk_client, wall)
    with as_browser(kiosk_client, wall) as browser:
        browser.post("/t/panel/main/pin", data={"pin": PIN}, headers=SAME_ORIGIN)
        assert browser.get("/t/panel/main/advanced").status_code == 200
        assert browser.post("/t/panel/main/lock", headers=SAME_ORIGIN).status_code == 200
        assert browser.get("/t/panel/main/advanced").status_code == 403


def test_cross_site_pin_post_is_refused(kiosk_client: TestClient) -> None:
    wall = new_jar(kiosk_client)
    _pair(kiosk_client, wall)
    with as_browser(kiosk_client, wall) as browser:
        evil = browser.post("/t/panel/main/pin", data={"pin": PIN}, headers={"origin": "http://evil.example"})
        assert evil.status_code == 403
        assert browser.post("/t/panel/main/pin", data={"pin": PIN}).status_code == 403  # cookie, no Origin
