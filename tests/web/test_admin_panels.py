"""Admin → Panels: permissions, CRUD, the layout editor (caps in dB/%), pairing and revocation."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from base64 import b64encode
from pathlib import Path
from typing import Any

import itsdangerous
import pytest
from fastapi.testclient import TestClient

from automation_server.core.mapping import x32_db_to_float
from automation_server.core.model import ControlKind, PanelAuthMode, Section, Theme
from automation_server.services import Services

HX = {"HX-Request": "true"}


# --------------------------------------------------------------------------- helpers
def svc_of(client: TestClient) -> Services:
    return client.app_state["services"]


def sign_in(client: TestClient, role: str = "admin") -> None:
    """A real session row for a fresh user with ``role``, as the signed ``as_session`` cookie."""
    svc = svc_of(client)
    user = svc.repo.get_user_by_username(role) or svc.repo.create_user(role, role=role, pw_hash="x")
    sid = svc.auth.sessions.create(user.id)
    signer = itsdangerous.TimestampSigner(str(svc.secrets.session_key))
    client.cookies.set("as_session", signer.sign(b64encode(json.dumps({"sid": sid}).encode())).decode())


class Recorder:
    """Counts ``ControlService.reload()`` calls and captures audit rows."""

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

    def actions(self) -> list[str]:
        return [a for a, _t, _d in self.audit]


@pytest.fixture
def admin(client: TestClient) -> TestClient:
    sign_in(client, "admin")
    return client


@pytest.fixture
def rec(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    return Recorder(svc_of(client), monkeypatch)


class FakeSocket:
    """Just enough of a WebSocket for ``Hub.register`` and its close path."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed_with: int | None = None

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code


def wait_for(predicate: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def layout_form(main: list[dict[str, str]], advanced: list[dict[str, str]], **extra: str) -> dict[str, str]:
    data: dict[str, str] = {"main-count": str(len(main)), "advanced-count": str(len(advanced)), **extra}
    for section, rows in (("main", main), ("advanced", advanced)):
        for i, row in enumerate(rows):
            for key in ("control", "cap", "mute", "label"):
                data[f"{section}-{i}-{key}"] = row.get(key, "")
    return data


def selected_controls(html: str, section: str) -> list[str]:
    return re.findall(rf'<select name="{section}-\d+-control".*?<option value="([^"]*)" selected', html, re.S)


# --------------------------------------------------------------------------- permissions
POSTS = [
    "/admin/panels/new",
    "/admin/panels/main/settings",
    "/admin/panels/main/layout",
    "/admin/panels/main/pair",
    "/admin/panels/main/delete",
    "/admin/panels/main/tokens/abcdefgh12/revoke",
]


def test_anonymous_is_sent_to_sign_in(client: TestClient) -> None:
    for path in ("/admin/panels", "/admin/panels/main", "/admin/panels/new"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login", path
    for path in POSTS:
        response = client.post(path, follow_redirects=False)
        assert response.status_code == 303, path
    htmx = client.post("/admin/panels/main/layout", headers=HX, follow_redirects=False)
    assert htmx.status_code == 401 and htmx.headers["hx-redirect"] == "/login"  # the shared admin guard


def test_operator_can_view_but_not_change(client: TestClient) -> None:
    sign_in(client, "operator")
    page = client.get("/admin/panels/main")
    assert page.status_code == 200
    assert "View only." in page.text and "Save layout" not in page.text and "Delete panel" not in page.text
    assert "<fieldset disabled" in page.text
    listing = client.get("/admin/panels")
    assert listing.status_code == 200 and "New panel" not in listing.text
    assert client.get("/admin/panels/new").status_code == 403
    for path in POSTS:
        assert client.post(path, headers=HX).status_code == 403, path
    assert client.get("/admin/panels/main/kiosks").status_code == 200


def test_admin_list_shows_panels(admin: TestClient) -> None:
    page = admin.get("/admin/panels")
    assert page.status_code == 200
    text = page.text
    text = text.replace("<wbr>", "")  # the address may wrap after "/panel/" on a phone
    assert "Main Room" in text and "/panel/main" in text and "Pairing" in text and "site default" in text
    assert "2 main · 6 advanced" in text and "New panel" in text
    assert 'aria-current="page"' in text and "admin-config.js" in text
    assert "style=" not in text and "<script>" not in text


def test_unknown_and_malformed_panels_are_404(admin: TestClient) -> None:
    assert admin.get("/admin/panels/nope").status_code == 404
    assert admin.get("/admin/panels/Not_A_Slug").status_code == 404
    assert admin.post("/admin/panels/nope/layout", headers=HX).status_code == 404


# --------------------------------------------------------------------------- create / settings / delete
def test_create_panel(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    response = admin.post(
        "/admin/panels/new",
        data={"name": "Lobby", "slug": "lobby", "theme": "light", "auth": "open", "effects": "on"},
        headers=HX,
    )
    assert response.status_code == 204 and response.headers["hx-redirect"] == "/admin/panels/lobby?created=1"
    panel = svc.repo.get_panel("lobby")
    assert panel is not None and panel.name == "Lobby" and panel.theme is Theme.LIGHT
    assert panel.auth_mode is PanelAuthMode.OPEN and panel.settings == {"effects": "reduced"}
    assert svc.controls.site.panel("lobby") is not None  # live after the reload
    assert rec.reloads == 1 and ("config_changed", "panel:lobby") in [(a, t) for a, t, _ in rec.audit]
    page = admin.get("/admin/panels/lobby?created=1")
    assert "Panel created." in page.text and "Nothing placed yet." in page.text


@pytest.mark.parametrize(
    ("slug", "message"),
    [("new", "reserved"), ("main", "already uses"), ("Bad Slug", "Use lowercase"), ("", "Use lowercase")],
)
def test_create_panel_refuses_bad_slugs(admin: TestClient, rec: Recorder, slug: str, message: str) -> None:
    response = admin.post("/admin/panels/new", data={"name": "X", "slug": slug, "theme": "dark"}, headers=HX)
    assert response.status_code == 200 and message in response.text
    assert "aria-invalid" in response.text and rec.reloads == 0
    assert '"kind":"error"' in response.headers["hx-trigger"]
    assert re.search(r'<li>\s*<a href="#f-slug">', response.text)  # the summary links to the field


def test_allowlist_needs_valid_networks(admin: TestClient, rec: Recorder) -> None:
    base = {"name": "Main Room", "slug": "main", "theme": "dark", "auth": "allowlist"}
    empty = admin.post("/admin/panels/main/settings", data={**base, "cidrs": ""}, headers=HX)
    assert "Add at least one address" in empty.text
    bad = admin.post("/admin/panels/main/settings", data={**base, "cidrs": "10.0.0.1\nnot-an-ip"}, headers=HX)
    assert "Not an IP address or network: not-an-ip" in bad.text
    assert rec.reloads == 0
    good = admin.post(
        "/admin/panels/main/settings", data={**base, "cidrs": "192.0.2.31, 192.0.2.0/28"}, headers=HX
    )
    assert good.status_code == 200 and "Panel settings saved" in good.headers["hx-trigger"]
    panel = svc_of(admin).repo.get_panel("main")
    assert panel is not None and panel.allowed_cidrs == ("192.0.2.31/32", "192.0.2.0/28")
    assert panel.auth_mode is PanelAuthMode.ALLOWLIST and rec.reloads == 1


def test_settings_change_theme_and_effects_keeps_layout(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    before = svc.repo.get_panel("main")
    assert before is not None
    response = admin.post(
        "/admin/panels/main/settings",
        data={"name": "Main Room", "slug": "main", "theme": "light", "auth": "", "effects": "on"},
        headers=HX,
    )
    assert response.status_code == 200
    after = svc.repo.get_panel("main")
    assert after is not None and after.theme is Theme.LIGHT and after.settings.get("effects") == "reduced"
    assert after.placements == before.placements
    live = svc.controls.site.panel("main")
    assert live is not None and live.theme is Theme.LIGHT
    assert rec.reloads == 1
    kiosk = admin.get("/panel/main")  # the kiosk page renders the stored theme and reduced effects
    assert 'data-theme="light"' in kiosk.text and 'data-effects="reduced"' in kiosk.text


def test_open_mode_shows_a_warning(admin: TestClient) -> None:
    page = admin.get("/admin/panels/main").text
    assert "Open access: " in page and "open-warning" in page and 'data-site-mode="pairing"' in page


def test_renaming_the_slug_asks_first_then_moves_the_panel(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    code, _ = svc.auth.panels.issue_pairing_code("main")
    paired = svc.auth.panels.redeem_pairing_code(code, client_ip="10.0.0.9", user_agent="UA")
    assert paired is not None and paired.credential.token_id is not None
    main = svc.repo.get_panel_record("main")
    assert main is not None
    svc.auth.pins.set_pin("482913", panel_id=main.id)  # a per-panel PIN override
    kiosk, visitor = FakeSocket(), FakeSocket()
    admin.portal.call(  # type: ignore[union-attr]
        lambda: svc.hub.register(kiosk, kind="panel", panel_slug="main", token_id=paired.credential.token_id)
    )
    admin.portal.call(lambda: svc.hub.register(visitor, kind="panel", panel_slug="main", ip="10.0.0.7"))  # type: ignore[union-attr]
    before = svc.repo.get_panel("main")
    data = {"name": "Main Hall", "slug": "hall", "theme": "dark", "auth": ""}
    asked = admin.post("/admin/panels/main/settings", data=data, headers=HX)
    assert asked.status_code == 200 and "Change the address to /panel/hall?" in asked.text
    assert "un-pairs 1 kiosk:" in asked.text and 'name="confirm_slug" value="hall"' in asked.text
    assert "Change address" in asked.text and '"kind":"warning"' in asked.headers["hx-trigger"]
    assert svc.repo.get_panel("hall") is None and rec.reloads == 0 and kiosk.closed_with is None
    response = admin.post("/admin/panels/main/settings", data={**data, "confirm_slug": "hall"}, headers=HX)
    assert response.status_code == 204 and response.headers["hx-redirect"] == "/admin/panels/hall?saved=1"
    assert svc.repo.get_panel("main") is None
    hall = svc.repo.get_panel("hall")
    assert hall is not None and before is not None and hall.placements == before.placements
    assert hall.name == "Main Hall"
    record = svc.repo.get_panel_record("hall")
    assert record is not None and svc.repo.list_panel_tokens(record.id) == []
    assert svc.auth.pins.verify("482913", panel_id=record.id)  # the PIN override moved with it
    assert wait_for(lambda: kiosk.closed_with == 4401 and visitor.closed_with == 4401)
    assert rec.audit[-1][2]["renamed_from"] == "main" and rec.audit[-1][2]["pins_moved"] == 1


def test_renaming_without_kiosks_needs_no_confirmation(admin: TestClient) -> None:
    response = admin.post(
        "/admin/panels/main/settings",
        data={"name": "Main Room", "slug": "hall", "theme": "dark", "auth": ""},
        headers=HX,
    )
    assert response.status_code == 204 and svc_of(admin).repo.get_panel("hall") is not None


def test_delete_panel_revokes_and_closes_kiosks(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    code, _ = svc.auth.panels.issue_pairing_code("main")
    paired = svc.auth.panels.redeem_pairing_code(code, client_ip="10.0.0.9", user_agent="UA")
    assert paired is not None
    socket = FakeSocket()
    admin.portal.call(  # type: ignore[union-attr]
        lambda: svc.hub.register(socket, kind="panel", panel_slug="main", token_id=paired.credential.token_id)
    )
    response = admin.post("/admin/panels/main/delete", headers=HX)
    assert response.status_code == 204 and response.headers["hx-redirect"] == "/admin/panels?deleted=main"
    assert svc.repo.get_panel("main") is None and svc.controls.site.panel("main") is None
    assert wait_for(lambda: socket.closed_with == 4401)
    assert rec.reloads == 1 and rec.audit[-1][0] == "config_changed" and rec.audit[-1][2]["op"] == "delete"
    listing = admin.get("/admin/panels?deleted=main")
    assert "Panel “main” was deleted." in listing.text and "No panels yet" in listing.text


# --------------------------------------------------------------------------- layout editor
def test_layout_editor_shows_caps_in_db_and_percent(admin: TestClient) -> None:
    page = admin.get("/admin/panels/main").text
    assert selected_controls(page, "main") == ["room.lights", "room.volume"]
    assert selected_controls(page, "advanced")[:3] == ["room.lights", "room.brightness", "room.volume"]
    assert re.search(r'name="main-1-cap"[^>]*value="0"', page)  # 0.75 -> 0 dB
    assert re.search(r'name="advanced-2-cap"[^>]*value="5"', page)  # 0.875 -> +5 dB
    cap_units = re.findall(
        r'name="advanced-1-cap".*?<span[^>]*class="input-suffix"[^>]*>([^<]+)<', page, re.S
    )
    assert cap_units[0] == "%"  # brightness is a percent control
    assert 'name="main-0-cap" value=""' in page and 'type="hidden" name="main-0-cap"' in page  # scene: no cap


def test_layout_round_trip_with_caps(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    data = layout_form(
        main=[
            {"control": "room.volume", "cap": "0", "mute": "room.mute", "label": "Hall volume"},
            {"control": "room.lights"},
        ],
        advanced=[
            {"control": "room.volume", "cap": "-10", "mute": "room.mute"},
            {"control": "room.brightness", "cap": "80"},
            {"control": "room.mics", "cap": "+2.5", "mute": "room.mics.mute"},
        ],
    )
    response = admin.post("/admin/panels/main/layout", data=data, headers=HX)
    assert response.status_code == 200 and "Layout saved" in response.headers["hx-trigger"]
    panel = svc.repo.get_panel("main")
    assert panel is not None
    main = panel.section(Section.MAIN)
    assert [p.control for p in main] == ["room.volume", "room.lights"]
    assert main[0].max_level == 0.75  # "0" dB unchanged: the exact stored cap is kept
    assert main[0].mute == "room.mute" and main[0].label_override == "Hall volume"
    assert main[1].max_level is None and main[1].mute is None
    advanced = {p.control: p for p in panel.section(Section.ADVANCED)}
    assert advanced["room.volume"].max_level == pytest.approx(x32_db_to_float(-10.0))
    assert advanced["room.brightness"].max_level == pytest.approx(0.8)
    assert advanced["room.mics"].max_level == pytest.approx(x32_db_to_float(2.5))
    assert [p.position for p in panel.section(Section.ADVANCED)] == [0, 1, 2]
    assert rec.reloads == 1 and rec.audit[-1][2]["main"] == ["room.volume", "room.lights"]
    live = svc.controls.site.panel("main")
    assert live is not None and live.placements == panel.placements
    assert re.search(r'name="advanced-0-cap"[^>]*value="-10"', response.text)
    assert re.search(r'name="advanced-1-cap"[^>]*value="80"', response.text)
    assert "is-dirty" not in response.text.split(">", 1)[0]


def test_layout_operations_do_not_save(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    before = svc.repo.get_panel("main")
    data = layout_form(main=[{"control": "room.lights"}, {"control": "room.volume", "cap": "0"}], advanced=[])
    added = admin.post("/admin/panels/main/layout", data={**data, "op": "add:main"}, headers=HX)
    assert added.status_code == 200 and 'name="main-count" value="3"' in added.text
    assert 'id="main-2-control"' in added.text and "autofocus" in added.text
    moved = admin.post("/admin/panels/main/layout", data={**data, "op": "up:main:1"}, headers=HX)
    assert selected_controls(moved.text, "main") == ["room.volume", "room.lights"]
    assert re.search(r'name="main-0-cap"[^>]*value="0"', moved.text)  # the cap moved with its row
    down = admin.post("/admin/panels/main/layout", data={**data, "op": "down:main:0"}, headers=HX)
    assert selected_controls(down.text, "main") == ["room.volume", "room.lights"]
    removed = admin.post("/admin/panels/main/layout", data={**data, "op": "remove:main:0"}, headers=HX)
    assert selected_controls(removed.text, "main") == ["room.volume"]
    refreshed = admin.post(
        "/admin/panels/main/layout",
        data={**layout_form(main=[{"control": "room.brightness"}], advanced=[]), "op": "refresh"},
        headers=HX,
    )
    assert re.search(r'name="main-0-cap".*?class="input-suffix"[^>]*>%<', refreshed.text, re.S)
    nonsense = admin.post("/admin/panels/main/layout", data={**data, "op": "up:nowhere:x"}, headers=HX)
    assert nonsense.status_code == 200
    assert svc.repo.get_panel("main") == before and rec.reloads == 0


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([{"control": "room.volume"}, {"control": "room.volume"}], "Already placed in this section"),
        ([{"control": "room.volume", "cap": "abc"}], "Enter a number"),
        ([{"control": "room.volume", "cap": "12"}], "tops out at +10 dB"),
        ([{"control": "room.brightness", "cap": "120"}], "Enter 0–100 %"),
        ([{"control": "room.volume", "mute": "room.mics"}], "Pick a mute control"),
        ([{"control": ""}], "Pick a control"),
        ([{"control": "room.gone"}], "no longer exists"),
    ],
)
def test_layout_errors_are_inline_and_nothing_is_saved(
    admin: TestClient, rec: Recorder, rows: list[dict[str, str]], message: str
) -> None:
    before = svc_of(admin).repo.get_panel("main")
    response = admin.post("/admin/panels/main/layout", data=layout_form(main=rows, advanced=[]), headers=HX)
    assert response.status_code == 200 and message in response.text
    assert 'aria-invalid="true"' in response.text and "1 row needs attention" in response.text
    assert "Layout not saved" in response.headers["hx-trigger"]
    assert svc_of(admin).repo.get_panel("main") == before and rec.reloads == 0


# --------------------------------------------------------------------------- look filter (issue #13)
def looks_form(looks: list[str] | None, *, was: str = "room.lights", **extra: str) -> dict[str, Any]:
    """The demo layout with the main lights row's look boxes: ``looks`` ticked (None = no boxes on the
    form, as for a row that was not a scene group when it was rendered)."""
    data: dict[str, Any] = layout_form(
        main=[{"control": "room.lights"}, {"control": "room.volume", "cap": "0", "mute": "room.mute"}],
        advanced=[{"control": "room.lights"}],
        **extra,
    )
    data["main-0-was"] = was
    if looks is not None:
        data["main-0-opt_set"] = "1"
        data["main-0-opt"] = looks
    return data


def ticked(html: str, prefix: str) -> list[str]:
    return re.findall(rf'<input type="checkbox" name="{prefix}-opt" value="([^"]+)"[^>]*checked', html)


def test_layout_editor_shows_look_boxes_for_scene_groups_only(admin: TestClient) -> None:
    page = admin.get("/admin/panels/main").text
    assert ticked(page, "main-0") == ["full", "half", "presentation", "off"]  # None = every look
    looks = re.search(r'<fieldset[^>]*id="main-0-opt"[^>]*>', page)
    assert looks and 'class="field place-looks"' in looks.group(0)
    assert "<legend" in page and "Looks shown" in page
    assert re.search(r'<label[^>]*for="main-0-opt-0"', page) and 'id="main-0-opt-0"' in page
    assert 'name="main-1-opt"' not in page and 'name="main-1-opt_set"' not in page  # a level row


def test_layout_round_trip_keeps_the_look_filter(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    response = admin.post("/admin/panels/main/layout", data=looks_form(["off", "full"]), headers=HX)
    assert response.status_code == 200 and "Layout saved" in response.headers["hx-trigger"]
    panel = svc.repo.get_panel("main")
    assert panel is not None
    assert panel.placement("room.lights", Section.MAIN).options == ("full", "off")  # type: ignore[union-attr]
    assert panel.placement("room.lights", Section.ADVANCED).options is None  # type: ignore[union-attr]
    assert ticked(response.text, "main-0") == ["full", "off"]
    page = admin.get("/admin/panels/main").text
    assert ticked(page, "main-0") == ["full", "off"] and ticked(page, "advanced-0") == [
        "full",
        "half",
        "presentation",
        "off",
    ]
    # an edit operation keeps the ticks; so does a save of the form as rendered
    moved = admin.post(
        "/admin/panels/main/layout", data={**looks_form(["full", "off"]), "op": "add:main"}, headers=HX
    )
    assert ticked(moved.text, "main-0") == ["full", "off"]
    admin.post("/admin/panels/main/layout", data=looks_form(["full", "off"]), headers=HX)
    assert svc.repo.get_panel("main").placement("room.lights", Section.MAIN).options == ("full", "off")  # type: ignore[union-attr]
    # every look ticked stores None, so looks added later appear on this page too
    admin.post(
        "/admin/panels/main/layout", data=looks_form(["full", "half", "presentation", "off"]), headers=HX
    )
    assert svc.repo.get_panel("main").placement("room.lights", Section.MAIN).options is None  # type: ignore[union-attr]
    assert svc.controls.site.panel("main").placement("room.lights", Section.MAIN).options is None  # type: ignore[union-attr]


def test_a_look_filter_needs_a_look(admin: TestClient, rec: Recorder) -> None:
    before = svc_of(admin).repo.get_panel("main")
    response = admin.post("/admin/panels/main/layout", data=looks_form([]), headers=HX)
    assert "Tick at least one look" in response.text and "1 row needs attention" in response.text
    assert 'id="main-0-opt-error"' in response.text
    looks = re.search(r'<fieldset[^>]*id="main-0-opt"[^>]*>', response.text)
    assert looks and 'aria-describedby="main-0-opt-hint main-0-opt-error"' in looks.group(0)
    forged = admin.post("/admin/panels/main/layout", data=looks_form(["full", "disco"]), headers=HX)
    assert "has no look &#x27;disco&#x27;" in forged.text or "has no look 'disco'" in forged.text
    assert svc_of(admin).repo.get_panel("main") == before and rec.reloads == 0


def test_a_stale_look_filter_ticks_no_box_and_asks_for_a_choice(admin: TestClient, rec: Recorder) -> None:
    """Fail closed in the editor too: a stored filter none of whose looks exists any more ticks no box
    (never "every look") and the layout cannot be saved until looks are picked for that row."""
    svc = svc_of(admin)
    panel = svc.repo.get_panel("main")
    assert panel is not None
    placements = tuple(
        p.model_copy(update={"options": ("gone",)})
        if p.control == "room.lights" and p.section is Section.MAIN
        else p
        for p in panel.placements
    )
    svc.repo.upsert_panel(panel.model_copy(update={"placements": placements}))
    admin.portal.call(svc.controls.reload)  # type: ignore[union-attr]
    page = admin.get("/admin/panels/main").text
    assert ticked(page, "main-0") == [] and ticked(page, "advanced-0") == [
        "full",
        "half",
        "presentation",
        "off",
    ]
    assert "This page shows no look of this control" in page
    before = svc.repo.get_panel("main")
    response = admin.post("/admin/panels/main/layout", data=looks_form([]), headers=HX)
    assert "Tick at least one look" in response.text and svc.repo.get_panel("main") == before
    saved = admin.post("/admin/panels/main/layout", data=looks_form(["off"]), headers=HX)
    assert "Layout saved" in saved.headers["hx-trigger"]
    assert svc.repo.get_panel("main").placement("room.lights", Section.MAIN).options == ("off",)  # type: ignore[union-attr]


def test_a_row_whose_control_changes_shows_every_look(admin: TestClient) -> None:
    refreshed = admin.post(
        "/admin/panels/main/layout",
        data={**looks_form(["full"], was="room.volume"), "op": "refresh"},
        headers=HX,
    )
    assert ticked(refreshed.text, "main-0") == ["full", "half", "presentation", "off"]


# --------------------------------------------------------------------------- pairing and kiosks
def test_pair_a_kiosk_issues_a_code(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    response = admin.post("/admin/panels/main/pair", headers=HX)
    assert response.status_code == 200
    code = re.search(r'data-code="(\d{6})"', response.text)
    assert code is not None
    assert "data-countdown" in response.text and 'data-seconds="600"' in response.text
    assert "http://testserver/pair" in response.text and "data-autoshow" in response.text
    record = svc.repo.get_panel_record("main")
    assert record is not None and len(svc.repo.list_pairing_codes(panel_id=record.id)) == 1
    assert "pairing_code_issued" in rec.actions()
    since = re.search(r"since=([0-9.]+)", response.text)
    assert since is not None
    waiting = admin.get(f"/admin/panels/main/kiosks?since={since.group(1)}", headers=HX)
    assert "No kiosks paired" in waiting.text and "Kiosk paired." not in waiting.text
    paired = svc.auth.panels.redeem_pairing_code(
        code.group(1),
        client_ip="192.0.2.31",
        user_agent="Mozilla/5.0 (X11; Linux aarch64) Chrome/131.0 Safari/537.36",
    )
    assert paired is not None
    done = admin.get(f"/admin/panels/main/kiosks?since={since.group(1)}", headers=HX)
    assert "Kiosk paired." in done.text and 'hx-swap-oob="true"' in done.text
    assert "192.0.2.31" in done.text and "Chrome on Linux" in done.text
    second = admin.post("/admin/panels/main/pair", headers=HX)  # a new code burns the old one
    assert second.status_code == 200 and len(svc.repo.list_pairing_codes(panel_id=record.id)) == 1


def test_revoke_closes_the_kiosk_sockets(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    code, _ = svc.auth.panels.issue_pairing_code("main")
    paired = svc.auth.panels.redeem_pairing_code(code, client_ip="10.0.0.5", user_agent="UA")
    assert paired is not None
    token_id = paired.credential.token_id
    assert token_id is not None
    socket = FakeSocket()
    admin.portal.call(lambda: svc.hub.register(socket, kind="panel", panel_slug="main", token_id=token_id))  # type: ignore[union-attr]
    page = admin.get("/admin/panels/main").text
    assert token_id[:8] in page and "Online" in page and "1 paired · 1 online" in page
    response = admin.post(f"/admin/panels/main/tokens/{token_id}/revoke", headers=HX)
    assert response.status_code == 200 and "Kiosk revoked" in response.headers["hx-trigger"]
    assert "No kiosks paired" in response.text
    token = svc.repo.get_panel_token(token_id)
    assert token is not None and token.revoked
    assert wait_for(lambda: socket.closed_with == 4401)
    assert ("panel_revoked", "panel:main") in [(a, t) for a, t, _ in rec.audit]
    again = admin.post(f"/admin/panels/main/tokens/{token_id}/revoke", headers=HX)
    assert again.status_code == 200 and "Already revoked" in again.headers["hx-trigger"]


def test_revoke_refuses_tokens_of_other_panels(admin: TestClient) -> None:
    svc = svc_of(admin)
    admin.post("/admin/panels/new", data={"name": "Lobby", "slug": "lobby", "theme": "dark"}, headers=HX)
    code, _ = svc.auth.panels.issue_pairing_code("lobby")
    paired = svc.auth.panels.redeem_pairing_code(code, client_ip=None, user_agent=None)
    assert paired is not None and paired.credential.token_id is not None
    token_id = paired.credential.token_id
    assert admin.post(f"/admin/panels/main/tokens/{token_id}/revoke", headers=HX).status_code == 404
    token = svc.repo.get_panel_token(token_id)
    assert token is not None and not token.revoked


def test_non_pairing_mode_warns_on_the_kiosk_card(admin: TestClient) -> None:
    admin.post(
        "/admin/panels/main/settings",
        data={"name": "Main Room", "slug": "main", "theme": "dark", "auth": "open"},
        headers=HX,
    )
    page = admin.get("/admin/panels/main").text
    assert "This panel uses open access" in page
    dialog = admin.post("/admin/panels/main/pair", headers=HX).text
    assert "a paired kiosk only counts once Access is set to Pairing" in dialog


# --------------------------------------------------------------------------- gate fixes
def test_pairing_needs_security_manage(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from automation_server.auth.permissions import ROLE_PERMISSIONS, Permission, Role

    config_only = frozenset({Permission.STATUS_VIEW, Permission.CONFIG_EDIT})
    monkeypatch.setitem(ROLE_PERMISSIONS, Role.OPERATOR, config_only)  # type: ignore[arg-type]
    sign_in(client, "operator")
    page = client.get("/admin/panels/main").text
    assert "Save layout" in page and 'hx-post="/admin/panels/main/pair"' not in page
    assert client.post("/admin/panels/main/pair", headers=HX).status_code == 403
    assert client.post("/admin/panels/main/pair/cancel", headers=HX).status_code == 403
    assert client.post("/admin/panels/main/tokens/abcdefgh12/revoke", headers=HX).status_code == 403


def test_operator_on_the_create_page_gets_a_styled_403(client: TestClient) -> None:
    sign_in(client, "operator")
    response = client.get("/admin/panels/new")
    assert response.status_code == 403 and "View only." in response.text
    assert 'href="/admin/panels"' in response.text and "Back to panels" in response.text
    assert "admin-shell" in response.text and "<html" in response.text


def test_tightening_access_closes_sockets_it_no_longer_admits(admin: TestClient) -> None:
    svc = svc_of(admin)
    base = {"name": "Main Room", "slug": "main", "theme": "dark"}
    assert (
        admin.post("/admin/panels/main/settings", data={**base, "auth": "open"}, headers=HX).status_code
        == 200
    )
    visitor, listed, signed_in = FakeSocket(), FakeSocket(), FakeSocket()
    for socket, ip, user in (
        (visitor, "10.0.9.9", None),
        (listed, "192.0.2.3", None),
        (signed_in, "10.0.9.8", 1),
    ):
        admin.portal.call(  # type: ignore[union-attr]
            lambda s=socket, i=ip, u=user: svc.hub.register(
                s, kind="panel", panel_slug="main", ip=i, user_id=u
            )
        )
    tightened = admin.post(
        "/admin/panels/main/settings",
        data={**base, "auth": "allowlist", "cidrs": "192.0.2.0/28"},
        headers=HX,
    )
    assert tightened.status_code == 200
    assert wait_for(lambda: visitor.closed_with == 4401)
    assert listed.closed_with is None and signed_in.closed_with is None  # still admitted


def test_allowlist_checks_follow_the_site_default_and_refuse_catch_alls(
    admin: TestClient, rec: Recorder
) -> None:
    svc = svc_of(admin)
    svc.repo.set_setting("panel.auth_mode", "allowlist")
    base = {"name": "Main Room", "slug": "main", "theme": "dark", "auth": ""}
    empty = admin.post("/admin/panels/main/settings", data={**base, "cidrs": ""}, headers=HX)
    assert "Add at least one address" in empty.text and "(the site default is allowlist)" in empty.text
    everyone = admin.post("/admin/panels/main/settings", data={**base, "cidrs": "0.0.0.0/0"}, headers=HX)
    assert "admits every address" in everyone.text
    host_bits = admin.post("/admin/panels/main/settings", data={**base, "cidrs": "192.0.2.31/24"}, headers=HX)
    assert "would allow all of 192.0.2.0/24" in host_bits.text
    assert rec.reloads == 0
    wide = admin.post("/admin/panels/main/settings", data={**base, "cidrs": "10.0.0.0/8"}, headers=HX)
    assert wide.status_code == 200 and "a wide range" in wide.headers["hx-trigger"]
    assert '"kind":"warning"' in wide.headers["hx-trigger"] and rec.reloads == 1


def test_pair_poll_reports_a_burned_code_and_stops(admin: TestClient) -> None:
    svc = svc_of(admin)
    issued = admin.post("/admin/panels/main/pair", headers=HX)
    since = re.search(r"since=([0-9.]+)", issued.text)
    assert since is not None and 'data-cancel-url="/admin/panels/main/pair/cancel"' in issued.text
    for _ in range(svc.auth.panels.burn_after_failures):
        svc.auth.panels.record_pairing_failure()
    poll = admin.get(f"/admin/panels/main/kiosks?since={since.group(1)}", headers=HX)
    assert poll.status_code == 286  # htmx stops polling
    assert "This code no longer works." in poll.text and 'data-pair-ended="expired"' in poll.text


def test_closing_the_pair_dialog_cancels_the_unused_code(admin: TestClient, rec: Recorder) -> None:
    svc = svc_of(admin)
    admin.post("/admin/panels/main/pair", headers=HX)
    record = svc.repo.get_panel_record("main")
    assert record is not None and len(svc.repo.list_pairing_codes(panel_id=record.id)) == 1
    response = admin.post("/admin/panels/main/pair/cancel", headers=HX)
    assert response.status_code == 204 and svc.repo.list_pairing_codes(panel_id=record.id) == []
    assert "pairing_code_cancelled" in rec.actions()


def test_pair_url_avoids_loopback_addresses() -> None:
    from types import SimpleNamespace

    from starlette.datastructures import URL

    from automation_server.web.pages.admin.panels import _pair_url

    def run(url: str, hosts: list[str], origins: list[str] | None = None) -> tuple[str, bool]:
        server = SimpleNamespace(allowed_hosts=hosts, trusted_origins=origins or [])
        return _pair_url(
            SimpleNamespace(url=URL(url)), SimpleNamespace(settings=SimpleNamespace(server=server))
        )  # type: ignore[arg-type]

    assert run("http://10.0.0.2:8000/x", ["10.0.0.2"]) == ("http://10.0.0.2:8000/pair", False)
    assert run("http://127.0.0.1:8000/x", ["localhost", "control.local"]) == (
        "http://control.local:8000/pair",
        False,
    )
    assert (
        run("http://127.0.0.1:8000/x", ["x"], ["https://panel.example.org"])[0]
        == "https://panel.example.org/pair"
    )
    assert run("http://localhost:8000/x", ["localhost", "127.0.0.1", "::1"]) == (
        "http://localhost:8000/pair",
        True,
    )


def test_list_shows_offline_kiosks_and_layout_problems(admin: TestClient) -> None:
    svc = svc_of(admin)
    code, _ = svc.auth.panels.issue_pairing_code("main")
    assert svc.auth.panels.redeem_pairing_code(code, client_ip="10.0.0.9", user_agent="UA") is not None
    signed_in = FakeSocket()  # an admin previewing the panel is not a kiosk
    admin.portal.call(lambda: svc.hub.register(signed_in, kind="panel", panel_slug="main", user_id=1))  # type: ignore[union-attr]
    page = admin.get("/admin/panels").text
    assert "Offline" in page and "seen just now" in page and "No kiosk" not in page
    assert "0 kiosks online" in page
    mute = svc.repo.get_control("room.mute")
    assert mute is not None
    svc.repo.upsert_control(mute.model_copy(update={"kind": ControlKind.LEVEL}))  # breaks the paired mute
    admin.portal.call(svc.controls.reload)  # type: ignore[union-attr]
    page = admin.get("/admin/panels").text
    assert re.search(r"\d+ problems?", page)
    edit = admin.get("/admin/panels/main").text
    assert "This layout has problems." in edit and "mute_pairing_kind" in edit


def test_switching_a_rows_control_converts_its_cap_and_drops_the_mute(
    admin: TestClient, rec: Recorder
) -> None:
    svc = svc_of(admin)
    rows = layout_form(main=[{"control": "room.brightness", "cap": "0", "mute": "room.mute"}], advanced=[])
    rows |= {"main-0-was": "room.volume", "main-0-cap_law": "x32_db"}
    refreshed = admin.post("/admin/panels/main/layout", data={**rows, "op": "refresh"}, headers=HX)
    assert re.search(r'name="main-0-cap"[^>]*value="75"', refreshed.text)  # 0 dB = 75 % of travel
    assert re.search(r'name="main-0-mute".*?<option value="" selected>', refreshed.text, re.S)
    assert 'name="main-0-was" value="room.brightness"' in refreshed.text
    saved = admin.post("/admin/panels/main/layout", data=rows, headers=HX)
    assert "Layout saved" in saved.headers["hx-trigger"]
    panel = svc.repo.get_panel("main")
    assert panel is not None
    (placement,) = panel.section(Section.MAIN)
    assert placement.control == "room.brightness" and placement.max_level == 0.75 and placement.mute is None
    scene = layout_form(main=[{"control": "room.lights", "cap": "80"}], advanced=[])
    scene |= {"main-0-was": "room.brightness", "main-0-cap_law": "percent"}
    to_scene = admin.post("/admin/panels/main/layout", data={**scene, "op": "refresh"}, headers=HX)
    assert 'type="hidden" name="main-0-cap" value=""' in to_scene.text  # no stale cap carried along


def test_a_new_main_level_starts_capped(admin: TestClient) -> None:
    rows = layout_form(main=[{"control": "room.volume"}], advanced=[{"control": "room.volume"}])
    rows |= {"main-0-was": "", "advanced-0-was": ""}
    refreshed = admin.post("/admin/panels/main/layout", data={**rows, "op": "refresh"}, headers=HX)
    assert re.search(r'name="main-0-cap"[^>]*value="0"', refreshed.text)  # public page: 0 dB
    assert re.search(r'name="advanced-0-cap"[^>]*value=""', refreshed.text)  # behind the PIN: none
    uncapped = layout_form(main=[{"control": "room.volume"}], advanced=[])
    warned = admin.post("/admin/panels/main/layout", data={**uncapped, "op": "refresh"}, headers=HX)
    assert "No cap: anyone at the panel can raise this to" in warned.text


@pytest.mark.parametrize(("cap", "stored"), [("-90", 0.0), ("−∞", 0.0), ("-inf", 0.0)])
def test_db_caps_at_the_bottom(admin: TestClient, cap: str, stored: float) -> None:
    data = layout_form(main=[{"control": "room.volume", "cap": cap}], advanced=[])
    response = admin.post("/admin/panels/main/layout", data=data, headers=HX)
    assert "Layout saved" in response.headers["hx-trigger"]
    panel = svc_of(admin).repo.get_panel("main")
    assert panel is not None and panel.section(Section.MAIN)[0].max_level == stored
    assert "panel users cannot raise this at all" in response.text and 'value="−∞"' in response.text


def test_db_caps_below_the_floor_are_refused(admin: TestClient, rec: Recorder) -> None:
    data = layout_form(main=[{"control": "room.volume", "cap": "-100"}], advanced=[])
    response = admin.post("/admin/panels/main/layout", data=data, headers=HX)
    assert "Enter −90 to +10 dB" in response.text and rec.reloads == 0


def test_long_layouts_are_refused_not_truncated(admin: TestClient, rec: Recorder) -> None:
    from automation_server.web.pages.admin._config.layout_editor import MAX_ROWS

    svc = svc_of(admin)
    before = svc.repo.get_panel("main")
    rows = [{"control": "room.lights"}] + [{"control": ""} for _ in range(MAX_ROWS)]
    response = admin.post("/admin/panels/main/layout", data=layout_form(main=rows, advanced=[]), headers=HX)
    assert f"A section holds at most {MAX_ROWS} controls" in response.text
    assert f'name="main-count" value="{MAX_ROWS + 1}"' in response.text  # every row is still there
    assert svc.repo.get_panel("main") == before and rec.reloads == 0
    full = layout_form(main=[{"control": ""} for _ in range(MAX_ROWS)], advanced=[])
    refused = admin.post("/admin/panels/main/layout", data={**full, "op": "add:main"}, headers=HX)
    assert f"holds at most {MAX_ROWS} controls" in refused.text
    assert f'name="main-count" value="{MAX_ROWS}"' in refused.text


def test_header_actions_and_kiosk_rows(admin: TestClient) -> None:
    svc = svc_of(admin)
    code, _ = svc.auth.panels.issue_pairing_code("main")
    ua = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
    assert svc.auth.panels.redeem_pairing_code(code, client_ip="192.0.2.31", user_agent=ua) is not None
    page = admin.get("/admin/panels/main").text
    assert 'class="page-actions"' in page and "page-actions-row" not in page
    assert re.search(r'class="kiosk-name"[^>]*>Chrome on Linux<', page)
    assert "192.0.2.31 · " in page


# --------------------------------------------------------------------------- admin-config.js (under Node)
NODE = shutil.which("node")
ADMIN_CONFIG_JS = Path(__file__).resolve().parents[2] / "src/automation_server/static/js/admin-config.js"
REPLAY_TEST = """
import assert from 'node:assert/strict';
const { replay, actionFor, formatRemaining } = await import(process.argv[2]);
const log = [];
const els = {};
function el(id, extra = {}) {
  els[id] = {
    id, disabled: false, type: 'button', value: '', checked: false,
    matches: (selector) => selector.includes('select') && els[id].type === 'select-one',
    click() { log.push('click:' + id); },
    dispatchEvent(e) {
      log.push(e.type + ':' + id + '=' + (this.type === 'radio' ? this.checked : this.value));
    },
    ...extra,
  };
  return els[id];
}
globalThis.document = { getElementById: (id) => els[id] ?? null };
const form = {
  id: 'f', contains: (x) => Object.values(els).includes(x), requestSubmit() { log.push('submit'); },
};
el('add');
el('pick', { type: 'select-one', value: 'a' });
el('radio', { type: 'radio' });
el('off', { disabled: true });
assert.deepEqual(actionFor(form, form), { type: 'submit' });
assert.deepEqual(actionFor(els.pick, form), { type: 'change', id: 'pick', value: 'a', checked: false });
assert.deepEqual(actionFor(els.add, form), { type: 'click', id: 'add' });
// replayed in order on the new form; missing or disabled elements are skipped
replay(form, [
  { type: 'click', id: 'add' },
  { type: 'change', id: 'pick', value: 'b' },
  { type: 'change', id: 'radio', checked: true },
  { type: 'click', id: 'gone' },
  { type: 'click', id: 'off' },
  { type: 'submit' },
], () => false);
assert.deepEqual(log, ['click:add', 'change:pick=b', 'change:radio=true', 'submit']);
// an action that starts a request holds the rest behind it again
log.length = 0;
const held = [];
const hold = (_f, rest) => held.push(...rest);
replay(form, [{ type: 'click', id: 'add' }, { type: 'submit' }], () => true, hold);
assert.deepEqual(log, ['click:add']);
assert.deepEqual(held, [{ type: 'submit' }]);
assert.equal(formatRemaining(61), '1:01');
assert.equal(formatRemaining(0.2), '0:01');
console.log('ok');
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is needed")
def test_held_edit_actions_are_replayed_in_order(tmp_path: Path) -> None:
    script = tmp_path / "replay.mjs"
    script.write_text(REPLAY_TEST)
    result = subprocess.run(  # noqa: S603
        [str(NODE), str(script), ADMIN_CONFIG_JS.as_uri()],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


# --------------------------------------------------------------------------- Wave 4 review fixes
def _add_lobby(client: TestClient, *, auth: str = "open") -> None:
    from automation_server.core.model import Panel

    svc = svc_of(client)
    svc.repo.upsert_panel(Panel(slug="lobby", name="Lobby", auth_mode=PanelAuthMode(auth)))
    client.portal.call(svc.controls.reload)


def test_every_panel_row_offers_pairing(admin: TestClient) -> None:
    """F12: with several panels "Pair a kiosk" leads to the list, and every row there pairs."""
    _add_lobby(admin)
    dashboard = admin.get("/admin").text
    assert re.search(r'<a href="/admin/panels"[^>]*>.*?Pair a kiosk', dashboard, re.S)
    listing = admin.get("/admin/panels").text
    for slug, name in (("main", "Main Room"), ("lobby", "Lobby")):
        assert f'href="/admin/panels/{slug}?pair=1"' in listing, slug
        assert f'aria-label="Pair a kiosk with {name}"' in listing, slug


def test_operators_get_no_pair_action(client: TestClient) -> None:
    sign_in(client, "operator")
    assert "?pair=1" not in client.get("/admin/panels").text
    assert "Pair a kiosk" not in client.get("/admin").text
    assert "data-pair-auto" not in client.get("/admin/panels/main?pair=1").text


def test_pair_param_issues_a_code_once_the_page_loads(admin: TestClient) -> None:
    """F12: the "Pair" links open the panel page with the pair dialog's request fired on load."""
    plain = admin.get("/admin/panels/main").text
    assert "data-pair-auto" not in plain
    page = admin.get("/admin/panels/main?pair=1").text
    auto = re.search(r"<div[^>]*data-pair-auto[^>]*>", page)
    assert auto is not None
    tag = auto.group(0)
    assert 'hx-post="/admin/panels/main/pair"' in tag and 'hx-trigger="load"' in tag
    assert 'hx-target="#pair-dialog"' in tag and "hidden" in tag


def test_with_no_panels_the_dashboard_offers_a_new_panel(admin: TestClient) -> None:
    svc = svc_of(admin)
    svc.repo.delete_panel("main")
    admin.portal.call(svc.controls.reload)
    html = admin.get("/admin").text
    assert "Pair a kiosk" not in html
    assert re.search(r'<a href="/admin/panels/new"[^>]*>.*?New panel', html, re.S)
    assert "Operate → Panels" in html and "Configure →" not in html


def test_an_open_panel_shows_its_kiosk_address_instead_of_pushing_pairing(admin: TestClient) -> None:
    """F36: open (and allowlist) panels need no pairing: show where their kiosk starts instead."""
    _add_lobby(admin, auth="open")
    page = admin.get("/admin/panels/lobby").text
    assert "http://testserver/kiosk?panel=lobby" in page and "PANEL=lobby" in page
    assert 'data-copy="http://testserver/kiosk?panel=lobby"' in page
    assert "No kiosks paired" not in page
    pair_buttons = re.findall(r'<button[^>]*hx-post="/admin/panels/lobby/pair"[^>]*>', page)
    assert pair_buttons and not any("btn-primary" in b for b in pair_buttons)  # offered, not pushed
    pairing = admin.get("/admin/panels/main").text  # a pairing panel is unchanged
    assert "kiosk?panel=" not in pairing and "No kiosks paired" in pairing
    main_buttons = re.findall(r'<button[^>]*hx-post="/admin/panels/main/pair"[^>]*>', pairing)
    assert any("btn-primary" in b for b in main_buttons)


def test_the_kiosk_address_wraps_between_its_parts(admin: TestClient) -> None:
    """F41: a narrow cell wraps "/panel/" + "main", never mid-word."""
    assert "/panel/<wbr>main" in admin.get("/admin/panels").text


def test_theme_choices_keep_one_order(admin: TestClient) -> None:
    """F43: Light, System, Dark, like the top bar and the kiosk's Panel tab."""
    form = admin.get("/admin/panels/new").text
    assert re.findall(r'name="theme" value="(\w+)"', form) == ["light", "system", "dark"]


def test_pairing_hints_name_the_panel_step(admin: TestClient) -> None:
    """F12: the hints say a panel's page has "Pair a kiosk", not the panel list."""
    security = admin.get("/admin/security").text
    assert "Panels → (the panel) → Pair a kiosk" in security
    assert "Panels → Pair a kiosk" not in security
    kiosk = admin.get("/pair").text  # the kiosk's own pairing page
    assert "(this panel) → “Pair a kiosk”" in kiosk and "Panels → “Pair a kiosk”" not in kiosk


def test_a_loopback_kiosk_address_shows_only_its_path() -> None:
    """An admin on the server itself (127.0.0.1): that address would mean the kiosk, so the path only."""
    from datetime import UTC, datetime

    from fasthtml.common import to_xml

    from automation_server.web.pages.admin._config.pairing import KiosksCard

    card = to_xml(
        KiosksCard(
            slug="lobby",
            tokens=[],
            online=set(),
            now=datetime.now(UTC),
            editable=True,
            mode=PanelAuthMode.ALLOWLIST,
            kiosk_url="http://127.0.0.1:8000/kiosk?panel=lobby",
            local_only=True,
        )
    )
    assert 'data-copy="/kiosk?panel=lobby"' in card and "127.0.0.1" not in card
    assert "at this server's network address" in card and "A kiosk at an allowed address" in card


def test_a_stale_panel_link_shows_the_admin_shell(admin: TestClient) -> None:
    """Wave 4 F15: a deleted or renamed panel used to answer one raw text/plain line."""
    page = admin.get("/admin/panels/nope")
    assert page.status_code == 404 and "text/html" in page.headers["content-type"]
    assert "admin-shell" in page.text and "This panel doesn't exist" in page.text
    assert 'href="/admin"' in page.text
    refused = admin.post("/admin/panels/nope/delete", headers={"HX-Request": "true"})
    assert refused.status_code == 404 and '"kind":"error"' in refused.headers["hx-trigger"]
