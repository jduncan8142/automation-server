"""The PIN-gated advanced page and its POST actions (architecture §9.5, §11.3): elevation is bound to
one panel **and one browser**; PIN right/wrong/lockout; lock; theme permissions and push; tabs named
by device group; Re-sync devices."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient
from tests.web.test_kiosk_support import (
    PIN,
    SAME_ORIGIN,
    add_panel,
    as_browser,
    css_block,
    css_px,
    elevate,
    hello,
    kiosk_client,
    new_jar,
    pair,
    panel_css,
    recv_until,
    set_panel_auth,
    set_site_mode,
    sign_in,
    svc_of,
)
from tests.web.test_panel_page import model_of

from automation_server.clock import FakeClock
from automation_server.core.controls import RESYNC_COOLDOWN_S
from automation_server.core.model import (
    Binding,
    Control,
    ControlKind,
    ControlParams,
    Device,
    DisplayLaw,
    Option,
    Panel,
    PanelAuthMode,
    Placement,
    Section,
    SiteConfig,
    Theme,
)
from automation_server.settings import Settings
from automation_server.web.components.controls import placed_controls
from automation_server.web.pages.advanced import advanced_tabs


def _advanced(client: TestClient, slug: str = "main") -> Any:
    return client.get(f"/panel/{slug}/advanced", follow_redirects=False)


def _pin(client: TestClient, pin: str, slug: str = "main") -> Any:
    return client.post(f"/panel/{slug}/pin", data={"pin": pin}, headers=SAME_ORIGIN)


async def _audit_actions(client: TestClient) -> list[str]:
    svc = svc_of(client)
    await svc.audit.flush()
    return [r.action for r in svc.repo.query_audit(limit=100)]


# --------------------------------------------------------------------------- gating
def test_advanced_needs_an_elevation(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        response = _advanced(client)  # no credential at all
        assert response.status_code == 303 and response.headers["location"] == "/panel/main"
        pair(client)
        assert _advanced(client).headers["location"] == "/panel/main"  # paired but not elevated
        elevate(client)
        page = _advanced(client)
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        assert "Advanced" in page.text and 'action="/panel/main/lock"' in page.text


def test_elevation_is_per_browser(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        wall, second, thief = new_jar(client), new_jar(client), new_jar(client)
        with as_browser(client, wall):
            pair(client)
        with as_browser(client, second):
            pair(client)  # a second kiosk on the same wall, with its own credential
        with as_browser(client, wall):
            elevate(client)
            assert _advanced(client).status_code == 200
            stolen = client.cookies.get("as_elev")
        with as_browser(client, second):
            assert _advanced(client).status_code == 303  # same slug, own credential: not elevated
            client.cookies.set("as_elev", stolen or "")
            assert _advanced(client).status_code == 303  # even with the wall's cookie (holder mismatch)
        with as_browser(client, thief):
            client.cookies.set("as_elev", stolen or "")
            assert _advanced(client).status_code == 303  # no panel credential at all
        with as_browser(client, wall):
            assert _advanced(client).status_code == 200  # the wall panel is unaffected


def test_open_mode_phone_is_not_elevated_by_the_wall(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        set_site_mode(client, PanelAuthMode.OPEN)
        wall, phone = new_jar(client), new_jar(client)
        with as_browser(client, wall):
            elevate(client)
            assert _advanced(client).status_code == 200
        with as_browser(client, phone):  # same slug and (here) even the same address
            assert _advanced(client).status_code == 303


def test_elevation_is_bound_to_its_panel(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        add_panel(client, "lobby", "Lobby", auth_mode=PanelAuthMode.OPEN)
        set_site_mode(client, PanelAuthMode.OPEN)
        elevate(client, "main")
        assert _advanced(client, "main").status_code == 200
        assert _advanced(client, "lobby").status_code == 303


def test_signed_in_user_skips_the_pin(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        sign_in(client, "operator")
        page = _advanced(client)
        assert page.status_code == 200
        model = model_of(page.text)
        assert model["elevation"] == {"active": True, "expires_in": None, "via": "user"}
        assert "data-elevation-countdown" not in page.text  # no countdown without an elevation
        toggle = re.search(r"<div[^>]*\bdata-theme-toggle\b[^>]*>", page.text)
        assert toggle and 'aria-disabled="true"' in toggle.group(0)  # operators lack config.edit
        assert "Only an administrator" in page.text


def test_admin_and_elevated_browsers_get_a_live_theme_toggle(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        admin, wall = new_jar(client), new_jar(client)
        with as_browser(client, admin):
            sign_in(client, "admin", "ada")
            page = _advanced(client).text
        with as_browser(client, wall):
            pair(client)
            elevate(client)
            elevated = _advanced(client).text
        for html in (page, elevated):
            toggle = re.search(r"<div[^>]*\bdata-theme-toggle\b[^>]*>", html)
            assert toggle and "aria-disabled" not in toggle.group(0)


def test_advanced_page_renders_tabs_strips_and_panel_tab(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        elevate(client)
        page = _advanced(client).text
        attrs = page[: page.index(">", page.index("<html")) + 1]
        assert 'data-theme="dark"' in attrs and 'data-section="advanced"' in page
        # countdown chip and Exit where the gear sits
        assert "data-elevation-countdown" in page and "Returns in" in page and ">Exit<" in page
        # tabs: Lights / Sound / Panel, Sound selected first
        tabs = re.findall(r'<button[^>]*role="tab"[^>]*>', page)
        assert [re.search(r'data-tab="(\w+)"', t).group(1) for t in tabs] == ["lights", "sound", "panel"]  # type: ignore[union-attr]
        assert 'aria-selected="true"' in next(t for t in tabs if 'data-tab="sound"' in t)
        assert re.search(r'id="tp-lights"[^>]*hidden|hidden[^>]*id="tp-lights"', page)
        # Sound: four strips (volume, mics, music, lobby), each with fader, readout, mute and caption
        assert page.count('class="card strip') == 4
        for caption in ("Main stereo", "DCA 1", "DCA 2", "Matrix 1"):
            assert caption in page
        assert "+5 dB" in page  # the advanced volume cap
        # Lights: tiles with Re-send, brightness as a percent fader
        assert 'data-resend="room.lights"' in page and "Re-send" in page
        assert 'data-control="room.brightness"' in page and "100%" in page
        # Panel: theme toggle posting to this panel, device health, connection info
        assert 'data-post-url="/panel/main/theme"' in page and 'data-theme-target="panel"' in page
        assert 'data-device-chip="lights"' in page and 'data-device-chip="audio"' in page
        assert "Paired kiosk" in page and "data-conn-text" in page and 'data-action="reload"' in page
        assert 'data-action="resync"' in page and "Re-sync devices" in page  # architecture §11.3
        assert "data-device-warnings" in page
        model = model_of(page)
        assert model["section"] == "advanced" and model["elevation"]["via"] == "pin"
        assert 0 < model["elevation"]["expires_in"] <= 120
        assert {"room.mics", "room.mics.mute", "room.brightness"} <= set(model["controls"])
        assert ' style="' not in page


def test_advanced_page_shows_its_own_look_filter(make_settings: Callable[..., Settings]) -> None:
    """The advanced placement has its own filter: a main-only filter leaves every look here, and an
    advanced filter hides looks from the advanced tiles, model and Re-send."""
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        panel = svc.repo.get_panel("main")
        assert panel is not None

        def show(main: tuple[str, ...] | None, advanced: tuple[str, ...] | None) -> None:
            wanted = {Section.MAIN: main, Section.ADVANCED: advanced}
            placements = tuple(
                p.model_copy(update={"options": wanted[p.section]}) if p.control == "room.lights" else p
                for p in panel.placements
            )
            svc.repo.upsert_panel(panel.model_copy(update={"placements": placements}))
            client.portal.call(svc.controls.reload)  # type: ignore[union-attr]

        show(("full", "off"), None)
        pair(client)
        elevate(client)
        page = _advanced(client).text
        assert re.findall(r'data-option="([^"]+)"', page) == ["full", "half", "presentation", "off"]
        show(None, ("full", "half"))
        page = _advanced(client).text
        assert re.findall(r'data-option="([^"]+)"', page) == ["full", "half"] and "Presentation" not in page
        assert [o["key"] for o in model_of(page)["controls"]["room.lights"]["options"]] == ["full", "half"]


def test_device_warnings_show_unhealthy_devices(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        driver = svc.devices.get("audio")
        assert driver is not None
        driver.set_online(False)  # type: ignore[attr-defined]
        pair(client)
        elevate(client)
        page = _advanced(client).text
        assert "Audio console (simulated) is offline" in page
        driver.set_online(True)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- PIN
def test_pin_right_sets_a_browser_session_cookie(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        response = _pin(client, PIN)
        assert response.status_code == 200
        assert response.json() == {"ok": True, "redirect": "/panel/main/advanced"}
        cookie = response.headers["set-cookie"]
        assert cookie.startswith("as_elev=") and "HttpOnly" in cookie and "SameSite=strict" in cookie
        assert "Path=/" in cookie and "Max-Age" not in cookie and "expires" not in cookie.lower()
        assert response.headers["cache-control"] == "no-store"
        actions = client.portal.call(_audit_actions, client)  # type: ignore[union-attr]
        assert "pin_ok" in actions and "elevation_start" in actions


def test_pin_wrong_then_lockout(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        first = _pin(client, "000000")
        assert first.status_code == 401
        assert first.json() == {"ok": False, "message": "Incorrect PIN", "remaining": 4}
        for _ in range(3):
            assert _pin(client, "000000").status_code == 401
        fifth = _pin(client, "000000")  # the failure that starts the wait
        assert fifth.status_code == 401 and fifth.json()["retry_after"] == 30
        assert fifth.headers["retry-after"] == "30"
        locked = _pin(client, PIN)  # the right PIN is not even checked while locked
        assert locked.status_code == 429
        body = locked.json()
        assert body["ok"] is False and body["retry_after"] == 30 and "0:30" in body["message"]
        assert locked.headers["retry-after"] == "30"
        client.portal.call(clock.advance, 30)  # type: ignore[union-attr]
        assert _pin(client, PIN).status_code == 200
        actions = client.portal.call(_audit_actions, client)  # type: ignore[union-attr]
        assert "pin_fail" in actions and "pin_lockout" in actions and "pin_ok" in actions


def test_pin_needs_a_panel_credential(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        response = _pin(client, PIN)
        assert response.status_code == 403 and response.json()["ok"] is False
        assert "set-cookie" not in response.headers


def test_pin_not_configured(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings, pin=None) as client:
        pair(client)
        response = _pin(client, "123456")
        assert response.status_code == 409 and "administrator" in response.json()["message"]


def test_pin_post_is_csrf_protected(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        assert (
            client.post(
                "/panel/main/pin", data={"pin": PIN}, headers={"origin": "http://evil.example"}
            ).status_code
            == 403
        )
        assert client.post("/panel/main/pin", data={"pin": PIN}).status_code == 403  # cookie, no Origin
        ok = client.post("/panel/main/pin", data={"pin": PIN}, headers={"hx-request": "true"})
        assert ok.status_code == 200  # what keypad.js sends


def test_pin_for_unknown_panel(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        assert _pin(client, PIN, "nope").status_code == 404


# --------------------------------------------------------------------------- lock
def test_lock_ends_the_elevation(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        elevate(client)
        assert _advanced(client).status_code == 200
        svc = svc_of(client)
        assert len(svc.auth.elevations) == 1
        response = client.post("/panel/main/lock", headers=SAME_ORIGIN, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/panel/main"
        assert "as_elev=" in response.headers["set-cookie"] and "Max-Age=0" in response.headers["set-cookie"]
        assert len(svc.auth.elevations) == 0
        assert _advanced(client).status_code == 303
        assert "elevation_end" in client.portal.call(_audit_actions, client)  # type: ignore[union-attr]


def test_lock_pushes_the_end_to_this_browsers_sockets(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        elevate(client)
        with client.websocket_connect("/ws/panel/main") as ws:
            snapshot = hello(ws, "advanced")
            assert snapshot["elevation"]["active"] is True
            client.post("/panel/main/lock", headers=SAME_ORIGIN, follow_redirects=False)
            frames = recv_until(ws, lambda m: m["type"] == "elevation")
            assert frames[-1] == {"type": "elevation", "active": False, "expires_in": None}


def test_lock_without_an_elevation_is_harmless(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        response = client.post("/panel/main/lock", headers=SAME_ORIGIN, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/panel/main"


# --------------------------------------------------------------------------- theme
def test_theme_needs_an_elevated_browser_or_config_edit(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        post = {"headers": {"hx-request": "true"}, "data": {"mode": "light"}}
        assert client.post("/panel/main/theme", **post).status_code == 403  # nobody
        pair(client)
        assert client.post("/panel/main/theme", **post).status_code == 403  # paired, not elevated
        elevate(client)
        response = client.post("/panel/main/theme", **post)
        assert response.status_code == 204
        assert svc.controls.site.panel("main").theme is Theme.LIGHT  # type: ignore[union-attr]
        assert svc.repo.get_panel_record("main").theme is Theme.LIGHT  # type: ignore[union-attr]
        assert 'data-theme="light"' in client.get("/panel/main").text[:300]
        assert (
            client.post(
                "/panel/main/theme", headers={"hx-request": "true"}, data={"mode": "sepia"}
            ).status_code
            == 400
        )
        assert "config_changed" in client.portal.call(_audit_actions, client)  # type: ignore[union-attr]


def test_theme_by_signed_in_users(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        jar_admin, jar_operator = new_jar(client), new_jar(client)
        with as_browser(client, jar_operator):
            sign_in(client, "operator", "olive")
            assert (
                client.post(
                    "/panel/main/theme", headers={"hx-request": "true"}, data={"mode": "system"}
                ).status_code
                == 403
            )
        with as_browser(client, jar_admin):
            sign_in(client, "admin", "ada")
            assert (
                client.post(
                    "/panel/main/theme", headers={"hx-request": "true"}, data={"mode": "system"}
                ).status_code
                == 204
            )
        assert svc_of(client).controls.site.panel("main").theme is Theme.SYSTEM  # type: ignore[union-attr]


def test_theme_is_pushed_to_the_panels_sockets(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        wall, other = new_jar(client), new_jar(client)
        with as_browser(client, other):
            pair(client)
        with as_browser(client, wall):
            pair(client)
            elevate(client)
        with as_browser(client, other), client.websocket_connect("/ws/panel/main") as ws:
            hello(ws)
            with as_browser(client, wall):
                assert (
                    client.post(
                        "/panel/main/theme", headers={"hx-request": "true"}, data={"mode": "light"}
                    ).status_code
                    == 204
                )
            frames = recv_until(ws, lambda m: m["type"] == "theme")
            assert frames[-1] == {"type": "theme", "mode": "light"}


# --------------------------------------------------------------------------- signed-in users on devices
@pytest.mark.parametrize("device", ["open", "allowlist", "paired"])
def test_signed_in_admin_on_a_device_gets_advanced_page_and_socket(
    make_settings: Callable[..., Settings], device: str
) -> None:
    # the session counts even when the device holds a credential (open mode always does)
    with kiosk_client(make_settings, client_addr=("192.0.2.31", 40000)) as client:
        if device == "open":
            set_site_mode(client, PanelAuthMode.OPEN)
        elif device == "allowlist":
            set_panel_auth(client, "main", PanelAuthMode.ALLOWLIST, ("192.0.2.0/24",))
        else:
            pair(client)
        sign_in(client, "admin")
        assert _advanced(client).status_code == 200
        with client.websocket_connect("/ws/panel/main") as ws:
            snapshot = hello(ws, "advanced")
            assert snapshot["elevation"] == {"active": True, "expires_in": None}
            assert "room.mics" in snapshot["state"]
            ws.send_json({"type": "cmd", "id": 1, "control": "room.mics", "op": "set", "value": 0.3})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["ok"] is True
            hello(ws, "main")  # the main page acts with main placements and caps, even for an admin
            ws.send_json({"type": "cmd", "id": 2, "control": "room.volume", "op": "set", "value": 1.0})
            ack = recv_until(ws, lambda m: m["type"] == "ack")[-1]
            assert ack["ok"] and ack["applied"] == pytest.approx(0.75)


def test_advanced_command_by_a_signed_in_user_is_audited_as_that_user(
    make_settings: Callable[..., Settings],
) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        sign_in(client, "admin", username="ada")
        with client.websocket_connect("/ws/panel/main") as ws:
            hello(ws, "advanced")  # (level commands are coalesced in the audit; a mute is not)
            ws.send_json({"type": "cmd", "id": 1, "control": "room.mics.mute", "op": "set", "value": True})
            assert recv_until(ws, lambda m: m["type"] == "ack")[-1]["ok"] is True

        async def rows() -> list[Any]:
            await svc_of(client).audit.flush()
            return svc_of(client).repo.query_audit(limit=50)

        commands = [r for r in client.portal.call(rows) if r.action == "control_command"]  # type: ignore[union-attr]
        assert commands and commands[0].actor_id == "ada"


def test_advanced_page_slides_the_pairing_cookie(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        value = pair(client)
        elevate(client)
        page = _advanced(client)
        assert page.status_code == 200
        cookie = page.headers.get("set-cookie", "")
        assert f"as_panel={value}" in cookie and "Max-Age=34560000" in cookie


def test_a_second_pin_entry_ends_the_old_elevation_loudly(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        elevate(client)
        with client.websocket_connect("/ws/panel/main") as ws:  # carries the first elevation's cookie
            assert hello(ws, "advanced")["elevation"]["active"] is True
            elevate(client)
            frame = recv_until(ws, lambda m: m["type"] == "elevation")[-1]
            assert frame == {"type": "elevation", "active": False, "expires_in": None}

        async def ends() -> list[Any]:
            await svc_of(client).audit.flush()
            return [r for r in svc_of(client).repo.query_audit(limit=50) if r.action == "elevation_end"]

        rows = client.portal.call(ends)  # type: ignore[union-attr]
        assert rows and rows[0].detail["reason"] == "replaced" and rows[0].actor_id.startswith("token:")
        assert len(svc_of(client).auth.elevations) == 1


def test_lock_audits_the_holder(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        value = pair(client)
        elevate(client)
        client.post("/panel/main/lock", headers=SAME_ORIGIN, follow_redirects=False)

        async def ends() -> list[Any]:
            await svc_of(client).audit.flush()
            return [r for r in svc_of(client).repo.query_audit(limit=50) if r.action == "elevation_end"]

        rows = client.portal.call(ends)  # type: ignore[union-attr]
        assert rows[0].detail["reason"] == "exit" and rows[0].actor_id == f"token:{value.split('.')[0]}"


def test_command_only_level_is_flagged_without_feedback(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        elevate(client)
        model = model_of(_advanced(client).text)
        assert model["controls"]["room.brightness"]["feedback"] is False  # panel.js makes it operable
        assert model["controls"]["room.mics"]["feedback"] is True


# --------------------------------------------------------------------------- strips on the 800x480 panel
def test_strips_never_outgrow_their_column() -> None:
    # F11: on the 800x480 panel the fader, a long readout or the offline note pushed the Mute buttons
    # into the next strip and the fourth strip off the screen
    css = panel_css()
    assert "grid-template-columns: minmax(0, 1fr)" in css_block(css, ".strip")[1]
    assert "min-width: 0" in css_block(css, ".strip > *")[1]
    assert "flex-wrap: wrap" in css_block(css, ".strip-read")[1]
    note = css_block(css, ".unavail-note")[1]
    assert "min-width: 0" in note and "overflow: hidden" in note
    assert "minmax(0, var(--side))" in css_block(css, ".strip .slider-v")[1]  # side columns give way first
    # the 800x480 rule comes after the short-screen rule, whose strip padding would otherwise win ...
    small_at, small = css_block(css, "@media (max-width: 860px) and (orientation: landscape)")
    assert small_at > css_block(css, "@media (max-height: 700px)")[0]
    assert small_at > css_block(css, "@media (max-height: 520px)")[0]
    # ... and the fader fits a strip's content box: 760px of strips (800 minus the 20px shell gutters)
    gap = css_px(css_block(small, ".strips")[1], "gap")
    padding = re.search(r"padding:\s*[\d.]+px\s+([\d.]+)px", css_block(small, ".strip")[1])
    assert padding
    side_pad = float(padding.group(1))
    content = (760 - 3 * gap) / 4 - 2 * side_pad - 2  # 1px borders
    slider = css_block(small, ".strip .slider-v")[1]
    assert 2 * css_px(slider, "--side") + css_px(slider, "--track-w") <= content
    # the offline note goes icon-only (words kept for screen readers) in strips that narrow
    _, narrow = css_block(css, "@container strip (max-width: 200px)")
    assert content < 200 and "clip-path: inset(50%)" in narrow and ".unavail-note > span" in narrow


# --------------------------------------------------------------------------- tabs from device groups
def _tabpanel(page: str, key: str) -> str:
    """The markup of one tab panel (up to the next one)."""
    chunks = page.split('role="tabpanel"')
    found = [c for c in chunks[1:] if f'data-tabpanel="{key}"' in c[: c.index(">")]]
    assert found, f"no tab panel {key!r}"
    return found[0]


def _tab_keys(page: str) -> list[str]:
    return re.findall(r'<button[^>]*role="tab"[^>]*data-tab="([\w-]+)"', page)


def _level(cid: str, device: str, address: str, *, db: bool = False) -> Control:
    params = ControlParams(display=DisplayLaw.X32_DB) if db else ControlParams()
    return Control(
        id=cid,
        kind=ControlKind.LEVEL,
        label=cid.title(),
        params=params,
        bindings=(Binding(device=device, address=address),),
    )


def test_advanced_tabs_are_named_by_device_group() -> None:
    # white-label: the tab names are the sites' own device groups (the header chips), in device order;
    # a control whose devices carry no group falls back to Sound (strip controls) or Lights
    site = SiteConfig(
        devices=(
            Device(id="proj", name="Projector", driver="sim", group="Video"),
            Device(id="desk", name="Desk", driver="sim", group="Lights"),
            Device(id="kiosk", name="Kiosk", driver="sim", group="Panel"),
            Device(id="mixer", name="Mixer", driver="sim"),
        ),
        controls=(
            Control(
                id="looks",
                kind=ControlKind.SCENE_GROUP,
                label="Looks",
                options=(Option(key="a", label="A", bindings=(Binding(device="desk", address="/a"),)),),
            ),
            _level("mic", "mixer", "/ch/1", db=True),
            _level("aux", "mixer", "/aux/1"),
            _level("screen", "proj", "/screen"),
            _level("bright", "kiosk", "/bright"),
        ),
        panels=(
            Panel(
                slug="main",
                name="Main",
                placements=tuple(
                    Placement(control=c, section=Section.ADVANCED, position=i)
                    for i, c in enumerate(("mic", "looks", "aux", "screen", "bright"))
                ),
            ),
        ),
    )
    tabs = advanced_tabs(site, placed_controls(site, site.panels[0], Section.ADVANCED))
    assert [(t.key, t.label, t.icon) for t in tabs] == [
        ("video", "Video", "tv"),
        ("lights", "Lights", "lightbulb"),
        ("panel-2", "Panel", "sliders-horizontal"),  # never collides with the Panel tab
        ("sound", "Sound", "sliders-vertical"),
    ]
    assert [[i.control.id for i in t.items] for t in tabs] == [
        ["screen"],
        ["looks", "aux"],
        ["bright"],
        ["mic"],
    ]


def test_a_console_scene_recall_sits_on_the_consoles_tab(make_settings: Callable[..., Settings]) -> None:
    # F44: an X32-style scene recall bound to the audio console used to land on "Lights"
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        svc.repo.upsert_control(
            Control(
                id="room.audio_scenes",
                kind=ControlKind.SCENE_GROUP,
                label="Audio scenes",
                options=tuple(
                    Option(
                        key=f"s{n}", label=label, bindings=(Binding(device="audio", address=f"scene:{n}"),)
                    )
                    for n, label in ((1, "Service"), (2, "Concert"))
                ),
            )
        )
        panel = svc.repo.get_panel("main")
        assert panel is not None
        extra = Placement(
            control="room.audio_scenes", section=Section.ADVANCED, position=len(panel.placements)
        )
        svc.repo.upsert_panel(panel.model_copy(update={"placements": (*panel.placements, extra)}))
        client.portal.call(svc.controls.reload)  # type: ignore[union-attr]
        pair(client)
        elevate(client)
        page = _advanced(client).text
        assert _tab_keys(page) == ["lights", "sound", "panel"]
        sound, lights = _tabpanel(page, "sound"), _tabpanel(page, "lights")
        assert 'data-scene-group="room.audio_scenes"' in sound
        assert 'data-scene-group="room.audio_scenes"' not in lights
        assert 'class="adv-mixed"' in sound and sound.count('class="card strip') == 4  # tiles above strips
        assert 'data-scene-group="room.lights"' in lights and 'data-control="room.brightness"' in lights
        assert re.search(r'<button[^>]*aria-selected="true"[^>]*data-tab="sound"', page)


# --------------------------------------------------------------------------- Re-sync devices
def _resync(client: TestClient, slug: str = "main") -> Any:
    return client.post(f"/panel/{slug}/resync", headers={"hx-request": "true"})


def _wait_for(client: TestClient, check: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        client.portal.call(anyio.sleep, 0.02)  # type: ignore[union-attr]


def test_resync_reads_the_panels_devices_again(make_settings: Callable[..., Settings]) -> None:
    # F29: state that drifted without a report (a missed push) heals on "Re-sync devices"
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        pair(client)
        elevate(client)
        audio = svc.devices.get("audio")
        assert audio is not None
        _wait_for(client, lambda: svc.controls.snapshot(["room.mics"])["room.mics"].value is not None)
        audio._values["/dca/1/fader"] = 0.3  # type: ignore[attr-defined]  # changed at the desk, never pushed
        assert svc.controls.snapshot(["room.mics"])["room.mics"].value != pytest.approx(0.3)
        response = _resync(client)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["ok"] is True and body["devices"] == ["lights", "audio"]
        assert body["message"] == "Re-syncing 2 devices…"
        _wait_for(
            client, lambda: svc.controls.snapshot(["room.mics"])["room.mics"].value == pytest.approx(0.3)
        )
        rows = client.portal.call(_audit_actions, client)  # type: ignore[union-attr]
        assert "panel_resync" in rows


def test_resync_needs_the_advanced_page(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        assert _resync(client).status_code == 403  # nobody
        pair(client)
        assert _resync(client).status_code == 403  # paired, not elevated
        assert client.post("/panel/main/resync", headers={"origin": "http://evil.example"}).status_code == 403
        assert _resync(client, "nope").status_code == 404
        operator = new_jar(client)
        with as_browser(client, operator):
            sign_in(client, "operator", "olive")  # panel.advanced
            assert _resync(client).status_code == 200


def test_resync_is_rate_limited_per_device(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        pair(client)
        elevate(client)
        assert _resync(client).status_code == 200
        again = _resync(client)
        assert again.status_code == 429 and again.json()["retry_after"] == RESYNC_COOLDOWN_S
        assert again.headers["retry-after"] == "10"
        client.portal.call(clock.advance, RESYNC_COOLDOWN_S)  # type: ignore[union-attr]
        assert _resync(client).status_code == 200


def test_resync_skips_devices_that_are_down(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        pair(client)
        elevate(client)
        audio, lights = svc.devices.get("audio"), svc.devices.get("lights")
        assert audio is not None and lights is not None
        audio.set_online(False)  # type: ignore[attr-defined]
        _wait_for(client, lambda: svc.devices.health("audio").status.value == "offline")
        first = _resync(client).json()
        assert first["devices"] == ["lights"] and first["message"] == "Re-syncing Lighting (simulated)…"
        lights.set_online(False)  # type: ignore[attr-defined]
        _wait_for(client, lambda: svc.devices.health("lights").status.value == "offline")
        body = _resync(client).json()
        assert body["ok"] is False and body["devices"] == [] and "offline" in body["message"]
        audio.set_online(True)  # type: ignore[attr-defined]
        lights.set_online(True)  # type: ignore[attr-defined]
