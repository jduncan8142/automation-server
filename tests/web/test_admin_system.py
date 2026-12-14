"""``/admin/system``: permissions (operators see it read-only), facts, the audited database backup
(admins only, a valid SQLite file, temp copy removed), seed export, seed import with a diff preview
(old → new values, security changes acknowledged, invalid seeds refused, stale previews refused,
reload, removed panels un-paired and stripped of elevations, PIN lockouts and sockets), driver restart
and validation that applies nothing (§8.5, §6.4, §9.4)."""

from __future__ import annotations

import re
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.web.test_admin_system_support import (
    SAME_ORIGIN,
    assert_csp_safe,
    audit_rows,
    hx_post,
    login,
    make_user,
    open_panel_socket,
    open_socket,
    sign_in,
    svc_of,
    toast,
)

from automation_server.core.model import Device, SiteConfig
from automation_server.db import seed
from automation_server.db.migrations import SCHEMA_VERSION
from automation_server.web.pages.admin._system.seed_diff import diff_sites, fingerprint
from automation_server.web.pages.admin.system import bytes_text

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_SEED = (REPO_ROOT / "examples/demo/seed.toml").read_text(encoding="utf-8")
CHANGED_SEED = (
    DEMO_SEED.replace('label = "Half Room"', 'label = "Half Court"').replace(
        "latency_ms = 20", "latency_ms = 25"
    )
    + '\n[devices.spare]\nname = "Spare simulator"\ndriver = "sim"\n'
)


def preview(client: TestClient, text: str | None = None, *, file: bytes | None = None) -> Any:
    files = {"file": ("seed.toml", file, "application/toml")} if file is not None else None
    data = {"text": text} if text is not None else {}
    return hx_post(client, "/admin/system/seed/preview", data, files=files)


def base_of(html: str) -> str:
    match = re.search(r'name="base" value="([0-9a-f]+)"', html)
    assert match, "no confirm form in the preview"
    return match.group(1)


# --------------------------------------------------------------------------- permissions
ROUTES = [
    ("post", "/admin/system/backup"),
    ("post", "/admin/system/seed/export"),
    ("post", "/admin/system/seed/preview"),
    ("get", "/admin/system/seed/cancel"),
    ("post", "/admin/system/seed/import"),
    ("post", "/admin/system/drivers/restart"),
    ("post", "/admin/system/validate"),
]


@pytest.mark.parametrize(("method", "url"), ROUTES)
def test_permission_matrix(client: TestClient, method: str, url: str) -> None:
    anonymous = client.request(method, url, headers=SAME_ORIGIN, follow_redirects=False)
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/login"
    login(client, "operator")
    assert client.request(method, url, headers=SAME_ORIGIN, follow_redirects=False).status_code == 403


def test_operators_see_the_page_read_only(client: TestClient) -> None:
    anonymous = client.get("/admin/system", follow_redirects=False)
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/login"
    login(client, "operator")
    response = client.get("/admin/system")
    assert response.status_code == 200
    html = response.text
    assert "SimDriver" in html and "Admins only" in html and 'id="validation-card"' in html
    for action in ("/admin/system/backup", "/admin/system/seed/export", "Import a seed", "Restart all"):
        assert action not in html, action
    assert "Check stored config" not in html
    assert_csp_safe(html)


def test_page_shows_the_facts(client: TestClient, settings: Any) -> None:
    login(client)
    response = client.get("/admin/system")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    html = response.text
    for needle in (
        str(settings.data_dir), "app.db", f"Schema v{SCHEMA_VERSION}", "Python", "sim", "SimDriver",
        "Built-in",
        "No problems found", "Download backup", "Export seed", "Import a seed", 'id="drivers-card"',
        'id="validation-card"', 'action="/admin/system/backup"', 'hx-encoding="multipart/form-data"',
        'id="seed-text"', "Check stored config",
    ):  # fmt: skip
        assert needle in html, needle
    assert "Choose a seed…" not in html  # the import card itself is the way in
    assert_csp_safe(html)


def test_database_size_includes_the_write_ahead_log(client: TestClient, settings: Any) -> None:
    login(client)
    svc = svc_of(client)
    from automation_server.web.pages.admin.system import load_model

    model = load_model(svc, svc.auth.sessions.resolve_hash(svc.repo.list_sessions()[0].sid_hash))  # type: ignore[arg-type]
    assert model.db_total == model.db_bytes + model.wal_bytes and model.wal_bytes > 0
    assert bytes_text(model.db_total) in client.get("/admin/system").text


# --------------------------------------------------------------------------- backup
def test_backup_is_a_valid_sqlite_file_and_audited(client: TestClient, settings: Any, tmp_path: Path) -> None:
    login(client, username="ada")
    response = client.post("/admin/system/backup", headers=SAME_ORIGIN, follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.sqlite3"
    assert re.fullmatch(
        r'attachment; filename="automation-server-\d{8}T\d{6}Z\.db"', response.headers["content-disposition"]
    )
    assert response.headers["cache-control"] == "no-store"
    copy = tmp_path / "backup.db"
    copy.write_bytes(response.content)
    assert response.content.startswith(b"SQLite format 3\x00")
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT username FROM users").fetchall() == [("ada",)]
        assert db.execute("SELECT count(*) FROM devices").fetchone()[0] == 2
    assert not list(settings.data_dir.glob(".backup-download-*"))  # the temp copy is gone
    row = audit_rows(client, action="backup_downloaded")[0]
    assert (
        row.actor_id == "ada"
        and row.detail["bytes"] == len(response.content)
        and row.detail["schema"] == SCHEMA_VERSION
    )


def test_backup_needs_every_admin_permission(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from automation_server.auth import permissions

    login(client)
    limited = dict(permissions.ROLE_PERMISSIONS)
    limited[permissions.Role.ADMIN] = limited[permissions.Role.ADMIN] - {
        permissions.Permission.SECURITY_MANAGE
    }
    monkeypatch.setattr(permissions, "ROLE_PERMISSIONS", limited)
    assert client.get("/admin/system").status_code == 200
    assert "Admins only" in client.get("/admin/system").text
    assert client.post("/admin/system/backup", headers=SAME_ORIGIN, follow_redirects=False).status_code == 403
    assert audit_rows(client, action="backup_downloaded") == []


# --------------------------------------------------------------------------- seed export
def test_seed_export(client: TestClient) -> None:
    login(client)
    response = client.post("/admin/system/seed/export", headers=SAME_ORIGIN, follow_redirects=False)
    assert response.status_code == 200 and response.headers["content-type"].startswith("application/toml")
    assert re.fullmatch(
        r'attachment; filename="seed-\d{8}T\d{6}Z\.toml"', response.headers["content-disposition"]
    )
    data = tomllib.loads(response.text)
    assert set(data["devices"]) == {"lights", "audio"} and data["panels"][0]["slug"] == "main"
    assert seed.parse_seed_text(response.text) == svc_of(client).repo.load_site()
    assert audit_rows(client, action="seed_exported")[0].detail == {"devices": 2, "controls": 10, "panels": 1}


# --------------------------------------------------------------------------- seed import
def test_preview_lists_changes_without_applying_them(client: TestClient) -> None:
    login(client)
    before = svc_of(client).repo.load_site()
    html = preview(client, CHANGED_SEED).text
    assert "+1 added" in html and "~2 changed" in html and "−0 removed" in html
    assert "Spare simulator" in html and "config.latency_ms" in html and "options" in html
    assert re.search(r'<del class="sys-diff-old">20</del>.*?<ins class="sys-diff-new">25</ins>', html, re.S)
    assert "Review these security changes" not in html  # nothing security-relevant
    assert "Replace configuration" in html and base_of(html) == fingerprint(before)
    assert 'hx-confirm="Replace the site configuration? 3 changes will be applied at once."' in html
    assert svc_of(client).repo.load_site() == before
    assert audit_rows(client, action="seed_imported") == []
    assert_csp_safe(html)


def test_preview_accepts_an_uploaded_file(client: TestClient) -> None:
    login(client)
    html = preview(client, file=CHANGED_SEED.encode()).text
    assert "+1 added" in html


def test_unchanged_seed_has_nothing_to_confirm(client: TestClient) -> None:
    login(client)
    html = preview(client, DEMO_SEED).text
    assert "No changes" in html and "Replace configuration" not in html


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("this is [not toml", "TOML syntax error"),
        (DEMO_SEED.replace('driver = "sim"\ngroup = "Lights"', 'driver = "nope"\ngroup = "Lights"'), "nope"),
        (DEMO_SEED + '\n[devices.bad]\nname = "Bad"\ndriver = "sim"\npassword = "hunter2"\n', "secret"),
        ("", "Choose a seed file or paste its TOML."),
        ("a = " + "[" * 5000 + "]" * 5000, "nested too deeply"),
        (
            DEMO_SEED.replace(
                'device = "audio", address = "/dca/2/fader"', 'device = "nope", address = "/x"'
            ),
            "binding refers to unknown device",
        ),
    ],
)
def test_invalid_seeds_are_refused(client: TestClient, text: str, message: str) -> None:
    login(client)
    response = preview(client, text)
    html = response.text
    assert response.status_code == 200
    assert "can't be imported" in html and message in html and "Replace configuration" not in html
    assert "Value error" not in html


def test_oversized_and_binary_files_are_refused(client: TestClient) -> None:
    login(client)
    assert "larger than 1 MB" in preview(client, file=b"#" * (1_048_576 + 10)).text
    assert "not UTF-8" in preview(client, file=b"\xff\xfe\x00bad").text


def test_import_replaces_reloads_and_audits(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client)
    svc = svc_of(client)
    reloads: list[bool] = []
    real_reload = svc.controls.reload

    async def reload() -> Any:
        reloads.append(True)
        return await real_reload()

    monkeypatch.setattr(svc.controls, "reload", reload)
    base = base_of(preview(client, CHANGED_SEED).text)
    response = hx_post(client, "/admin/system/seed/import", {"seed": CHANGED_SEED, "base": base})
    assert toast(response) == ("Seed imported.", "success")
    assert "Configuration replaced" in response.text and "Validation passed." in response.text
    assert 'id="validation-card"' in response.text and 'hx-swap-oob="true"' in response.text
    site = svc.repo.load_site()
    assert site.device("spare") is not None and svc.controls.site.device("spare") is not None
    assert reloads == [True]
    row = audit_rows(client, action="seed_imported")[0]
    assert row.detail["counts"] == {"added": 1, "changed": 2, "removed": 0}
    assert row.detail["devices"] == ["spare", "audio"]
    replay = hx_post(client, "/admin/system/seed/import", {"seed": CHANGED_SEED, "base": base})
    assert "changed since this preview" in replay.text  # the fingerprint no longer matches


def test_import_refuses_invalid_text_even_with_a_base(client: TestClient) -> None:
    login(client)
    base = fingerprint(svc_of(client).repo.load_site())
    response = hx_post(client, "/admin/system/seed/import", {"seed": "nope = [", "base": base})
    assert "TOML syntax error" in response.text
    assert audit_rows(client, action="seed_imported") == []


def test_removing_a_panel_unpairs_its_kiosks(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    panel = svc.repo.get_panel_record("main")
    assert panel is not None
    svc.repo.create_panel_token(token_id="kiosk-token-1", panel_id=panel.id, secret_hash="x" * 64)
    socket, conn = open_socket(client)
    conn.token_id = "kiosk-token-1"
    open_kiosk, _ = open_panel_socket(client, "main", ip="10.0.0.9")  # no token (open/allowlist mode)
    without_panel = DEMO_SEED[: DEMO_SEED.index("[[panels]]")]
    html = preview(client, without_panel).text
    assert "Review these security changes" in html and "its kiosks are un-paired" in html
    assert 'name="ack"' in html and 'form="seed-import"' in html
    unconfirmed = hx_post(client, "/admin/system/seed/import", {"seed": without_panel, "base": base_of(html)})
    assert "Tick this box" in unconfirmed.text and svc.repo.get_panel_record("main") is not None
    response = hx_post(
        client, "/admin/system/seed/import", {"seed": without_panel, "base": base_of(html), "ack": "1"}
    )
    assert "Configuration replaced" in response.text
    assert svc.repo.get_panel_record("main") is None and svc.repo.get_panel_token("kiosk-token-1") is None
    assert socket.close_code == 4401 and open_kiosk.close_code == 4401
    detail = audit_rows(client, action="seed_imported")[0].detail
    assert detail["kiosks_unpaired"] == 1 and detail["sockets_closed"] == 1
    assert any("un-paired" in risk for risk in detail["security"])


def test_a_reused_panel_id_never_inherits_elevations_or_pin_lockouts(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    panel = svc.repo.get_panel_record("main")
    assert panel is not None
    elev_id = svc.auth.elevations.start(panel.id, "ip:10.0.0.9")
    for _ in range(8):
        svc.auth.pin_throttle.fail(f"pin:{panel.id}:ip:10.0.0.9")
    assert f"pin:{panel.id}:ip:10.0.0.9" in svc.auth.pin_throttle.lockouts()
    renamed = DEMO_SEED.replace('slug = "main"', 'slug = "hall"')
    base = base_of(preview(client, renamed).text)
    response = hx_post(client, "/admin/system/seed/import", {"seed": renamed, "base": base, "ack": "1"})
    assert "Configuration replaced" in response.text
    hall = svc.repo.get_panel_record("hall")
    assert hall is not None and hall.id == panel.id  # SQLite gave the new panel the old id
    assert svc.auth.elevations.check(elev_id, panel_id=hall.id, holder="ip:10.0.0.9") is None
    assert svc.auth.pin_throttle.lockouts() == {}
    detail = audit_rows(client, action="seed_imported")[0].detail
    assert detail["elevations_ended"] == 1 and detail["pin_lockouts_cleared"] == 1


def test_security_changes_show_their_values_and_need_an_acknowledgement(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    opened = DEMO_SEED.replace('slug = "main"', 'slug = "main"\nauth_mode = "open"')
    html = preview(client, opened).text
    assert "Main Room (main) becomes open" in html and "auth_mode" in html
    assert re.search(r'<del class="sys-diff-old">—</del>.*?<ins class="sys-diff-new">open</ins>', html, re.S)
    socket, _ = open_panel_socket(client, "main", ip="10.0.0.9")
    refused = hx_post(client, "/admin/system/seed/import", {"seed": opened, "base": base_of(html)})
    assert "Tick this box" in refused.text and svc.repo.get_panel_record("main").auth_mode is None  # type: ignore[union-attr]
    done = hx_post(client, "/admin/system/seed/import", {"seed": opened, "base": base_of(html), "ack": "1"})
    assert "Configuration replaced" in done.text
    assert socket.close_code == 1012  # its rules changed: it reconnects and re-authorizes
    detail = audit_rows(client, action="seed_imported")[0].detail
    assert detail["sensitive"] == {"panels": {"main": {"auth_mode": {"from": None, "to": "open"}}}}


def test_seed_review_flags_secrets_and_wide_networks() -> None:
    from automation_server.core.model import Panel, PanelAuthMode

    console = Device(id="mix", name="Mixer", driver="x32", config={"host": "10.0.0.20"}, secret="file:x32_pw")
    old = SiteConfig(devices=(console,), panels=(Panel(slug="main", name="Main"),))
    moved = console.model_copy(update={"config": {"host": "203.0.113.9"}})
    spare = Device(id="spy", name="Spy", driver="x32", config={"host": "198.51.100.1"}, secret="file:x32_pw")
    wide = Panel(slug="main", name="Main", allowed_cidrs=("0.0.0.0/0",))
    diff = diff_sites(
        old, SiteConfig(devices=(moved, spare), panels=(wide,)), site_mode=PanelAuthMode.PAIRING
    )
    text = " ".join(diff.risks)
    assert "sends its secret 'file:x32_pw' to a changed endpoint: config.host 10.0.0.20 → 203.0.113.9" in text
    assert "New device Spy (spy) uses the stored secret 'file:x32_pw' and connects to 198.51.100.1." in text
    assert "allows new networks: 0.0.0.0/0 (very wide: 0.0.0.0/0)." in text
    assert diff.audit_detail()["devices"] == {
        "mix": {"config.host": {"from": "10.0.0.20", "to": "203.0.113.9"}}
    }
    assert diff_sites(old, old).risks == ()


def test_the_audit_row_is_written_even_when_the_reload_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    svc = svc_of(client)

    async def broken() -> Any:
        raise RuntimeError("reload exploded")

    base = base_of(preview(client, CHANGED_SEED).text)
    monkeypatch.setattr(svc.controls, "reload", broken)
    with pytest.raises(RuntimeError):
        hx_post(client, "/admin/system/seed/import", {"seed": CHANGED_SEED, "base": base})
    detail = audit_rows(client, action="seed_imported")[0].detail
    assert detail["counts"]["added"] == 1 and detail["reload_error"] == "RuntimeError: reload exploded"


def test_cancel_clears_the_preview(client: TestClient) -> None:
    login(client)
    html = client.get("/admin/system/seed/cancel", headers={"HX-Request": "true"}).text
    assert html.strip() == '<div id="seed-result"></div>'


# --------------------------------------------------------------------------- drivers and validation
def test_restart_all_drivers(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client)
    svc = svc_of(client)
    restarted: list[str] = []
    real = svc.controls.restart_device

    async def restart(device_id: str) -> Any:
        restarted.append(device_id)
        return await real(device_id)

    monkeypatch.setattr(svc.controls, "restart_device", restart)
    response = hx_post(client, "/admin/system/drivers/restart")
    assert toast(response) == ("Restarted 2 drivers.", "success") and 'id="drivers-card"' in response.text
    assert restarted == ["lights", "audio"]
    assert audit_rows(client, action="devices_restarted")[0].detail == {"devices": ["lights", "audio"]}


def test_one_failing_restart_does_not_stop_the_others(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    svc = svc_of(client)
    real = svc.controls.restart_device

    async def restart(device_id: str) -> Any:
        if device_id == "lights":
            raise RuntimeError("driver crashed")
        return await real(device_id)

    monkeypatch.setattr(svc.controls, "restart_device", restart)
    response = hx_post(client, "/admin/system/drivers/restart")
    assert toast(response) == ("Restarted 1 driver. 1 could not be restarted: lights.", "warning")
    assert audit_rows(client, action="devices_restarted")[0].detail == {
        "devices": ["audio"],
        "failed": {"lights": "RuntimeError: driver crashed"},
    }


def test_checking_the_stored_config_applies_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    svc = svc_of(client)
    reloads: list[bool] = []

    async def reload() -> Any:
        reloads.append(True)
        raise AssertionError("validation must not reload")

    monkeypatch.setattr(svc.controls, "reload", reload)
    clean = hx_post(client, "/admin/system/validate")
    assert toast(clean) == ("Validation passed: no problems found.", "success") and "Valid" in clean.text
    assert "nothing applied" in clean.text and "not_applied" not in clean.text
    site = svc.repo.load_site()
    devices = tuple(d.model_copy(update={"enabled": False}) if d.id == "lights" else d for d in site.devices)
    svc.repo.replace_site(site.model_copy(update={"devices": devices}))
    report = hx_post(client, "/admin/system/validate")
    message, kind = toast(report) or ("", "")
    assert kind == "error" and message.startswith("Validation found") and "warning" in message
    assert "command_device_disabled" in report.text and "Error" in report.text
    assert "Saved changes are not live yet" in report.text and "not_applied" in report.text
    assert svc.controls.site.device("lights").enabled  # type: ignore[union-attr]  # still live as before
    assert reloads == [] and audit_rows(client, action="config_changed") == []


def test_a_signed_out_user_gets_an_htmx_redirect(client: TestClient) -> None:
    user = make_user(client, "ada")
    sign_in(client, user)
    svc_of(client).auth.sessions.revoke_user(user.id)
    response = hx_post(client, "/admin/system/validate")
    assert response.headers["hx-redirect"] == "/login"


# --------------------------------------------------------------------------- helpers
def test_seed_diff_identities() -> None:
    a = Device(id="a", name="A", driver="sim")
    b = Device(id="b", name="B", driver="sim", config={"latency_ms": 5})
    old = SiteConfig(devices=(a, b))
    new = SiteConfig(devices=(b.model_copy(update={"config": {"latency_ms": 9}, "name": "Bee"}),))
    diff = diff_sites(old, new)
    assert [(c.kind, c.ident, c.fields) for c in diff.devices] == [
        ("changed", "b", ("config.latency_ms", "name")),
        ("removed", "a", ()),
    ]
    assert diff.counts() == {"added": 0, "changed": 1, "removed": 1} and not diff.empty
    assert diff_sites(old, old).empty
    assert fingerprint(old) != fingerprint(new) and len(fingerprint(old)) == 32


def test_seed_diff_shows_a_changed_look_filter() -> None:
    """A placement's ``options`` (issue #13) is part of the section layout the diff compares."""
    site = seed.parse_seed_text(DEMO_SEED)
    panel = site.panels[0]
    filtered = panel.model_copy(
        update={
            "placements": tuple(
                p.model_copy(update={"options": ("full",)}) if p.control == "room.lights" else p
                for p in panel.placements
            )
        }
    )
    diff = diff_sites(site, site.model_copy(update={"panels": (filtered,)}))
    assert [(c.kind, c.ident, c.fields) for c in diff.panels] == [
        ("changed", "main", ("main layout", "advanced layout"))
    ]


def test_bytes_text() -> None:
    assert [bytes_text(n) for n in (812, 48 * 1024, int(2.4 * 1024 * 1024), 3 * 1024**3)] == [
        "812 B",
        "48 KB",
        "2.4 MB",
        "3.00 GB",
    ]
