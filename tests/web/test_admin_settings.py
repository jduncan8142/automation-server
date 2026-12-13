"""``/admin/settings``: ``config.edit`` only; ``SETTING_BOUNDS`` validation (idle ≤ absolute); saving
stores only what the user changed (a stale tab never undoes other saves), calls
``AuthServices.apply_settings`` and ``ControlService.reload()``, tells kiosks to reload for panel
timings, and audits ``config_changed`` even when applying fails; the PIN length is locked here while a
site PIN exists (architecture §8.4)."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.web.test_admin_system_support import (
    assert_csp_safe,
    audit_rows,
    hx_post,
    login,
    plain,
    svc_of,
    toast,
)

from automation_server.db.repo import DEFAULT_SETTINGS, SETTING_BOUNDS
from automation_server.services import AuthServices
from automation_server.web.pages.admin._system import site_settings
from automation_server.web.pages.admin._system.common import duration_text
from automation_server.web.pages.admin.settings import KEYS


def form(**changes: Any) -> dict[str, str]:
    values = {**DEFAULT_SETTINGS, **{k.replace("__", "."): v for k, v in changes.items()}}
    return {site_settings.field_id(k): str(values[k]) for k in KEYS}


@pytest.fixture
def spies(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    svc = svc_of(client)
    calls: dict[str, list[Any]] = {"apply": [], "reload": [], "kiosks": []}
    real_apply = AuthServices.apply_settings

    def apply(self: AuthServices, values: Any) -> None:
        calls["apply"].append(dict(values))
        real_apply(self, values)

    monkeypatch.setattr(AuthServices, "apply_settings", apply)
    real_reload = svc.controls.reload

    async def reload() -> Any:
        calls["reload"].append(True)
        return await real_reload()

    monkeypatch.setattr(svc.controls, "reload", reload)
    monkeypatch.setattr(svc.hub, "publish_reload", lambda slug=None: calls["kiosks"].append(slug))
    return calls


def test_permissions(client: TestClient) -> None:
    assert client.get("/admin/settings", follow_redirects=False).status_code == 303
    login(client, "operator")
    assert client.get("/admin/settings", follow_redirects=False).status_code == 403
    assert hx_post(client, "/admin/settings", form()).status_code == 403


def test_page_shows_every_setting_with_bounds(client: TestClient) -> None:
    login(client)
    html = client.get("/admin/settings").text
    for key in KEYS:
        low, high = SETTING_BOUNDS[key]
        fid = site_settings.field_id(key)
        assert f'name="{fid}"' in html and f'min="{low}"' in html and f'max="{high}"' in html, key
    assert re.search(r'id="set-panel-dim-after-s-duration"[^>]*>2 min<', html)
    assert 'data-duration="set-panel-dim-after-s-duration"' in html and "config.toml · read only" in html
    assert_csp_safe(html)


def test_saving_applies_live_and_audits(client: TestClient, spies: dict[str, list[Any]]) -> None:
    login(client)
    svc = svc_of(client)
    response = hx_post(
        client, "/admin/settings", form(panel__dim_after_s=180, elevation__idle_s=60, pin__free_attempts=3)
    )
    assert toast(response) == ("Saved 3 settings.", "success")
    assert svc.repo.get_setting("panel.dim_after_s") == 180
    assert spies["apply"] and spies["apply"][-1]["elevation.idle_s"] == 60
    assert spies["reload"] == [True] and spies["kiosks"] == [None]
    assert svc.auth.elevations.idle_s == 60.0 and svc.auth.pin_throttle.free == 3
    row = audit_rows(client, action="config_changed")[0]
    assert row.target == "settings" and row.detail["area"] == "settings"
    assert row.detail["changes"] == {
        "panel.dim_after_s": {"from": 120, "to": 180},
        "elevation.idle_s": {"from": 120, "to": 60},
        "pin.free_attempts": {"from": 4, "to": 3},
    }


def test_non_panel_changes_do_not_reload_kiosks(client: TestClient, spies: dict[str, list[Any]]) -> None:
    login(client)
    hx_post(client, "/admin/settings", form(audit__retention_days=30))
    assert spies["reload"] == [True] and spies["kiosks"] == []


def test_no_changes(client: TestClient, spies: dict[str, list[Any]]) -> None:
    login(client)
    response = hx_post(client, "/admin/settings", form())
    assert toast(response) == ("Nothing changed.", "info")
    assert spies == {"apply": [], "reload": [], "kiosks": []}
    assert audit_rows(client, action="config_changed") == []


@pytest.mark.parametrize(
    ("changes", "key", "message"),
    [
        ({"panel__dim_after_s": 2}, "panel.dim_after_s", "Use 5 s – 1 d."),
        ({"panel__idle_return_s": 100000}, "panel.idle_return_s", "Use 5 s – 1 d."),
        ({"pin__length": 3}, "pin.length", "Use 4 – 8 digits."),
        ({"pin__length": 9}, "pin.length", "Use 4 – 8 digits."),
        ({"pin__free_attempts": 0}, "pin.free_attempts", "Use 1 – 10 tries."),
        ({"audit__retention_days": "ten"}, "audit.retention_days", "Enter a whole number."),
        ({"audit__retention_days": "1.5"}, "audit.retention_days", "Enter a whole number."),
        ({"audit__retention_days": ""}, "audit.retention_days", "Enter a value."),
        ({"elevation__idle_s": 1200, "elevation__absolute_s": 600}, "elevation.idle_s", "Must not be longer"),
    ],
)
def test_bounds_are_enforced(
    client: TestClient, spies: dict[str, list[Any]], changes: dict, key: str, message: str
) -> None:
    login(client)
    response = hx_post(client, "/admin/settings", form(**{"panel__dim_after_s": 300, **changes}))
    assert message in plain(response.text) and f'id="{site_settings.field_id(key)}-error"' in response.text
    assert "Please fix the following" in response.text and toast(response) is None
    assert f'<a href="#{site_settings.field_id(key)}">' in response.text  # the summary links to the field
    assert svc_of(client).repo.get_setting("panel.dim_after_s") == 120  # nothing was saved
    assert spies["apply"] == [] and spies["reload"] == []


def test_parse_merges_with_current_values() -> None:
    current = dict(DEFAULT_SETTINGS)
    values, errors = site_settings.parse({"set-elevation-idle-s": "800"}, ["elevation.idle_s"], current)
    assert values == {"elevation.idle_s": 800} and errors == {}
    current["elevation.absolute_s"] = 600
    values, errors = site_settings.parse({"set-elevation-idle-s": "800"}, ["elevation.idle_s"], current)
    assert values == {} and plain(errors["elevation.idle_s"]).startswith(
        "Must not be longer than the hard lock (10 min)"
    )


def test_a_stale_form_saves_only_what_the_user_changed(
    client: TestClient, spies: dict[str, list[Any]]
) -> None:
    login(client)
    svc = svc_of(client)
    html = client.get("/admin/settings").text
    assert 'name="base"' in html
    base = json.dumps({k: DEFAULT_SETTINGS[k] for k in KEYS})
    svc.repo.set_setting("audit.retention_days", 30)  # saved in another tab meanwhile
    response = hx_post(client, "/admin/settings", {**form(panel__dim_after_s=300), "base": base})
    assert toast(response) == ("Saved 1 setting.", "success")
    assert svc.repo.get_setting("panel.dim_after_s") == 300
    assert svc.repo.get_setting("audit.retention_days") == 30  # not put back by the stale form
    clash = hx_post(client, "/admin/settings", {**form(audit__retention_days=60), "base": base})
    assert "elsewhere since you opened this page" in clash.text and toast(clash) is None
    assert svc.repo.get_setting("audit.retention_days") == 30
    assert '"audit.retention_days":30' in clash.text.replace("&quot;", '"')  # a second save applies it


def test_the_audit_row_is_written_even_when_applying_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    svc = svc_of(client)

    async def broken() -> Any:
        raise RuntimeError("reload exploded")

    monkeypatch.setattr(svc.controls, "reload", broken)
    with pytest.raises(RuntimeError):
        hx_post(client, "/admin/settings", form(audit__retention_days=30))
    assert svc.repo.get_setting("audit.retention_days") == 30
    row = audit_rows(client, action="config_changed")[0]
    assert row.detail["changes"]["audit.retention_days"]["to"] == 30
    assert row.detail["apply_error"] == "RuntimeError: reload exploded"


def test_pin_length_is_locked_while_a_site_pin_exists(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    free = client.get("/admin/settings").text
    assert "readonly" not in free[free.index('id="set-pin-length"') - 300 : free.index('id="set-pin-length"')]
    assert toast(hx_post(client, "/admin/settings", form(pin__length=4))) == ("Saved 1 setting.", "success")
    svc.repo.set_setting("pin.length", 6)
    svc.auth.pins.set_pin("482915", length=6)
    locked = client.get("/admin/settings").text
    tag = locked[locked.rindex("<input", 0, locked.index('id="set-pin-length"')) :]
    assert "readonly" in tag[: tag.index(">")] and "/admin/security#pin-card" in locked
    refused = hx_post(client, "/admin/settings", form(pin__length=4))
    assert "together with a new PIN" in refused.text and toast(refused) is None
    assert svc.repo.get_setting("pin.length") == 6
    ok = hx_post(client, "/admin/settings", form(pin__length=6, pin__free_attempts=3))
    assert toast(ok) == ("Saved 1 setting.", "success")


def test_duration_text() -> None:
    assert [duration_text(s) for s in (0, 45, 60, 150, 3600, 5400, 86400, 93600, -1)] == [
        "0 s",
        "45 s",
        "1 min",
        "2 min 30 s",
        "1 h",
        "1 h 30 min",
        "1 d",
        "1 d 2 h",
        "",
    ]
