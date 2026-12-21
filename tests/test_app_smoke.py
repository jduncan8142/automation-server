"""App wiring smoke tests against a copy of examples/demo (lifespan runs via the TestClient context)."""

from __future__ import annotations

import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount
from starlette.websockets import WebSocketDisconnect

from automation_server import __version__
from automation_server.app import create_app
from automation_server.clock import FakeClock
from automation_server.core.model import Device, Theme
from automation_server.db.engine import Database
from automation_server.db.repo import Repo
from automation_server.lifespan import package_digest
from automation_server.live.protocol import CLOSE_UNAUTHORIZED
from automation_server.services import Services
from automation_server.settings import Settings
from automation_server.web.app import all_routers


def test_healthz(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "build": f"{__version__}+{package_digest()}"}
    head = client.head("/healthz")  # health probes that use HEAD must not see a 404
    assert head.status_code == 200 and head.headers["content-type"].startswith("application/json")


def test_lifespan_imports_the_seed_and_loads_controls(client: TestClient) -> None:
    svc_of(client).repo.set_setting("panel.auth_mode", "open")  # panel pages need a credential (F1)
    response = client.get("/panel/main")  # the panel exists only if the demo seed was imported
    assert response.status_code == 200
    assert 'data-theme="dark"' in response.text and "Main Room" in response.text


def test_root_redirects_to_login_without_a_session(client: TestClient) -> None:
    first_run = client.get("/", follow_redirects=False)  # no user yet: first-run setup (test_home.py)
    assert first_run.status_code == 303 and first_run.headers["location"] == "/setup"
    svc_of(client).repo.create_user("ada", role="admin", pw_hash="x")
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    page = client.get("/login")
    assert page.status_code == 200 and 'data-theme="system"' in page.text
    assert "Control Panel" in page.text


def test_unknown_api_paths_get_json_404(client: TestClient) -> None:
    for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        response = client.request(method, "/api/does/not/exist")
        assert response.status_code == 404, method
        assert response.headers["content-type"].startswith("application/json"), method
    preflight = client.options("/api/v1/controls/x/actions", headers={"origin": "http://evil.example"})
    assert preflight.status_code in (404, 405) and "text/html" not in preflight.headers["content-type"]


def test_api_and_openapi_require_a_session(client: TestClient) -> None:
    assert client.get("/api/v1/status").status_code == 401
    assert client.get("/api/openapi.json").status_code == 401
    assert client.get("/api/docs").status_code == 404
    assert client.get("/docs").status_code == 404


def test_foreign_host_is_rejected(client: TestClient) -> None:
    assert client.get("/healthz", headers={"host": "evil.example"}).status_code == 400


def test_brand_css_and_manifest(client: TestClient) -> None:
    css = client.get("/brand/theme.css")
    assert css.status_code == 200 and "--brand-accent:#3b6ea5" in css.text
    assert client.get("/brand/theme.css", headers={"if-none-match": css.headers["etag"]}).status_code == 304
    manifest = client.get("/manifest.webmanifest").json()
    assert manifest["name"] == "Control Panel"


def test_panel_socket_closes_unauthorized(client: TestClient) -> None:
    with client.websocket_connect("/ws/panel/main") as ws:
        assert ws.receive_json()["type"] == "error"
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_text()
    assert info.value.code == CLOSE_UNAUTHORIZED


def test_admin_socket_closes_unauthorized(client: TestClient) -> None:
    with client.websocket_connect("/ws/admin") as ws:
        assert ws.receive_json()["code"] == "unauthorized"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()


def test_unknown_panel_goes_to_kiosk_and_unknown_pages_are_404(client: TestClient) -> None:
    for path in ("/panel/nope", "/panel/Not_A_Slug"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/kiosk"
    page = client.get("/no/such/page")
    assert page.status_code == 404 and "text/html" in page.headers["content-type"]
    assert "Page not found" in page.text and 'href="/"' in page.text  # the app shell, with a way back


def test_every_page_module_is_reachable(client: TestClient) -> None:
    for path in ["/login", "/setup", "/pair", "/styleguide", "/admin", "/admin/panels", "/admin/controls",
                 "/admin/devices", "/admin/schedules", "/admin/users", "/admin/security", "/admin/audit",
                 "/admin/settings", "/admin/brand", "/admin/system"]:  # fmt: skip
        assert client.get(path).status_code == 200, path
    assert client.get("/kiosk", follow_redirects=False).headers["location"] == "/pair"


def test_ui_mount_is_last_and_routes_are_named(make_settings: Callable[..., Settings]) -> None:
    app = create_app(make_settings())
    assert isinstance(app.routes[-1], Mount) and app.routes[-1].path == ""
    web = app.routes[-1].app
    names = [route.name for route in web.routes]  # type: ignore[attr-defined]
    assert all(names) and len(names) == len(set(names))
    assert len(all_routers()) == 19


def test_first_run_writes_secrets_and_setup_token(client: TestClient, settings: Settings) -> None:
    secrets_dir = settings.secrets_dir
    assert (secrets_dir / "session_key").exists() and (secrets_dir / "pin_pepper").exists()
    assert (secrets_dir / "setup_token").exists()
    assert settings.db_path.exists()
    assert not (settings.data_dir / ".sesskey").exists()


def test_head_order_charset_first_and_page_css_last(client: TestClient) -> None:
    svc_of(client).repo.set_setting("panel.auth_mode", "open")  # panel pages need a credential (F1)
    html = client.get("/panel/main").text
    head = html[html.index("<head>") + len("<head>") : html.index("</head>")].lstrip()
    assert head.startswith('<meta charset="utf-8">')
    order = [html.index(href) for href in (
        "/static/css/tokens.css", "/static/css/base.css", "/static/css/components.css",
        "/brand/theme.css", "/static/css/panel.css",
    )]  # fmt: skip
    assert order == sorted(order)
    assert html.count('charset="utf-8"') == 1
    login = client.get("/login").text
    assert "panel.css" not in login and "admin.css" not in login
    assert login[login.index("<head>") + 6 :].lstrip().startswith('<meta charset="utf-8">')
    svc = svc_of(client)  # /admin is guarded (ticket F2a): sign in first
    svc.repo.create_user("smoke", role="admin", pw_hash=svc.auth.passwords.hash("smoke test passphrase 1"))
    client.post("/login", data={"username": "smoke", "password": "smoke test passphrase 1"},
                headers={"origin": "http://testserver"})  # fmt: skip
    admin = client.get("/admin").text
    assert admin.index("/brand/theme.css") < admin.index("/static/css/admin.css")


def svc_of(client: TestClient) -> Services:
    """The lifespan's services (TestClient keeps the lifespan state in ``app_state``)."""
    return client.app_state["services"]


def test_panel_theme_has_one_source_of_truth(client: TestClient, settings: Settings) -> None:
    svc_of(client).repo.set_setting("panel.auth_mode", "open")  # panel pages need a credential (F1)
    controls = svc_of(client).controls
    assert client.portal.call(controls.set_panel_theme, "main", Theme.LIGHT)  # type: ignore[union-attr]
    assert not client.portal.call(controls.set_panel_theme, "nope", Theme.LIGHT)  # type: ignore[union-attr]
    assert 'data-theme="light"' in client.get("/panel/main").text  # in-memory site updated
    db = Database(settings.db_path)
    try:
        assert Repo(db).get_panel_record("main").theme is Theme.LIGHT  # type: ignore[union-attr]
    finally:
        db.close()


def test_a_dangling_reassert_reference_does_not_stop_startup(
    make_settings: Callable[..., Settings], settings: Settings
) -> None:
    """Critical regression: bad data degrades (architecture §4.5). The repo refuses to create the
    dangling reference, so the probe writes it the way a hand edit or an old bug would."""
    with TestClient(create_app(settings)) as first:
        assert first.get("/healthz").status_code == 200
    db = Database(settings.db_path)
    try:
        repo = Repo(db)
        repo.upsert_device(Device(id="spare", name="Spare", driver="sim"))
        with db.connect() as conn:
            conn.exec_driver_sql(
                "UPDATE controls SET params = ? WHERE id = 'room.brightness'", ('{"reassert_on":["spare"]}',)
            )
            conn.exec_driver_sql("DELETE FROM devices WHERE id = 'spare'")
    finally:
        db.close()
    with TestClient(create_app(make_settings())) as second:
        assert second.get("/healthz").status_code == 200
        assert second.get("/panel/main").status_code == 200
        broken = svc_of(second).controls.broken()
        assert "unknown device 'spare'" in broken["room.brightness"]


def test_unloadable_site_starts_empty_with_an_error(
    make_settings: Callable[..., Settings], settings: Settings
) -> None:
    with TestClient(create_app(settings)):
        pass
    db = Database(settings.db_path)
    try:
        with db.connect() as conn:  # a hand edit that breaks structural validation
            conn.exec_driver_sql("UPDATE panels SET allowed_cidrs = '[\"not-a-network\"]'")
    finally:
        db.close()
    with TestClient(create_app(make_settings())) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/panel/main", follow_redirects=False).status_code == 303  # empty site: /kiosk
        report = svc_of(client).controls.report
        assert [i.code for i in report.errors] == ["load_failed"]


def test_first_run_seed_that_fails_validation_starts_empty(
    make_settings: Callable[..., Settings], data_dir: Path
) -> None:
    seed = data_dir / "seed.toml"
    seed.write_text(seed.read_text().replace('reassert_on = ["lights"]', 'reassert_on = ["ghost"]', 1))
    assert "ghost" in seed.read_text()
    with TestClient(create_app(make_settings())) as client:
        assert client.get("/healthz").status_code == 200
        assert svc_of(client).controls.site.is_empty()


def test_create_app_takes_a_clock(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with TestClient(create_app(make_settings(), clock=clock)) as client:
        svc = svc_of(client)
        assert svc.clock is clock and svc.store.seq_base == int(clock.time() * 1000)


def test_setup_token_is_removed_once_users_exist(
    make_settings: Callable[..., Settings], settings: Settings
) -> None:
    with TestClient(create_app(settings)):
        pass
    assert (settings.secrets_dir / "setup_token").exists()
    db = Database(settings.db_path)
    try:
        Repo(db).create_user("alice", role="admin", pw_hash="x")
    finally:
        db.close()
    with TestClient(create_app(make_settings())):
        pass
    assert not (settings.secrets_dir / "setup_token").exists()


def test_data_files_are_owner_only(client: TestClient, settings: Settings) -> None:
    assert stat.S_IMODE(settings.data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(settings.db_path.stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
        extra = settings.db_path.with_name(settings.db_path.name + suffix)
        if extra.exists():
            assert stat.S_IMODE(extra.stat().st_mode) == 0o600


def test_brand_mount_serves_only_assets(client: TestClient, settings: Settings) -> None:
    (settings.brand_dir / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (settings.brand_dir / "notes.txt").write_text("internal")
    assert client.get("/brand/logo.svg").status_code == 200
    assert client.get("/brand/README.md").status_code == 404
    assert client.get("/brand/notes.txt").status_code == 404
