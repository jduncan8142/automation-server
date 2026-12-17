"""``GET /panel/{slug}``: who may open the main wall-panel page, the sliding pairing cookie, and what the
page renders (mockup A "Glass") — tiles, volume card, chips, PIN sheet and the panel model."""

from __future__ import annotations

import html as html_lib
import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.web.test_kiosk_support import (
    add_panel,
    elevate,
    kiosk_client,
    pair,
    set_panel_auth,
    set_site_mode,
    sign_in,
    svc_of,
)

from automation_server.auth.panels import PANEL_COOKIE_MAX_AGE
from automation_server.core.model import PanelAuthMode, Theme
from automation_server.core.state import ControlState, Status
from automation_server.live.panel_ws import public_states
from automation_server.settings import Settings


def _get(client: TestClient, path: str = "/panel/main") -> Any:
    return client.get(path, follow_redirects=False)


def model_of(page: str) -> dict[str, Any]:
    found = re.search(r'<script type="application/json" id="panel-model">(.*?)</script>', page, re.S)
    assert found, "no panel model"
    return json.loads(found.group(1))


# --------------------------------------------------------------------------- access matrix
def test_no_credential_goes_to_kiosk(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        response = _get(client)
        assert response.status_code == 303 and response.headers["location"] == "/kiosk"


def test_paired_cookie_for_this_panel(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        response = _get(client)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "Main Room" in response.text


def test_cookie_for_another_panel_is_not_enough(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        add_panel(client, "lobby", "Lobby")
        pair(client, "lobby")
        response = _get(client)
        assert response.status_code == 303 and response.headers["location"] == "/kiosk"
        assert client.get("/kiosk", follow_redirects=False).headers["location"] == "/panel/lobby"
        assert _get(client, "/panel/lobby").status_code == 200


def test_a_tampered_cookie_is_refused(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        value = pair(client)
        token_id, _, _secret = value.partition(".")
        client.cookies.set("as_panel", f"{token_id}.{'x' * 43}")
        assert _get(client).status_code == 303


def test_allowlisted_address(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings, client_addr=("192.0.2.31", 40000)) as client:
        set_panel_auth(client, "main", PanelAuthMode.ALLOWLIST, ("192.0.2.0/24",))
        assert _get(client).status_code == 200
        set_panel_auth(client, "main", PanelAuthMode.ALLOWLIST, ("198.51.100.0/24",))
        assert _get(client).status_code == 303


def test_open_mode_needs_nothing(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        set_site_mode(client, PanelAuthMode.OPEN)
        response = _get(client)
        assert response.status_code == 200 and "set-cookie" not in response.headers


def test_signed_in_user_with_panel_use(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        sign_in(client, "operator")
        response = _get(client)
        assert response.status_code == 200
        model = model_of(response.text)
        assert model["skip_pin"] is True  # operators hold panel.advanced: the gear skips the PIN
        assert 'data-skip-url="/panel/main/advanced"' in response.text


def test_unknown_and_malformed_slugs_go_to_kiosk(make_settings: Callable[..., Settings]) -> None:
    """Wave 4 F15: a wall panel reloading after its panel was renamed or deleted used to get a bare
    text/plain "Not Found" only a reboot would clear; /kiosk finds its panel or shows /pair."""
    with kiosk_client(make_settings) as client:
        pair(client)
        for path in ("/panel/nope", "/panel/Not_A_Slug", "/panel/nope/advanced"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == "/kiosk", path


def test_pairing_cookie_slides_on_every_load(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        value = pair(client)
        for _ in range(2):
            cookie = _get(client).headers["set-cookie"]
            assert cookie.startswith(f"as_panel={value};")
            assert f"Max-Age={PANEL_COOKIE_MAX_AGE}" in cookie
            assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie


def test_revoked_cookie_stops_working(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        value = pair(client)
        assert svc_of(client).auth.panels.revoke_token(value.split(".")[0])
        assert _get(client).status_code == 303


# --------------------------------------------------------------------------- rendering
def test_main_page_renders_mockup_a(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        page = _get(client).text
        attrs = page[: page.index(">", page.index("<html")) + 1]
        assert 'data-theme="dark"' in attrs and 'data-theme-key="panel"' in attrs  # the panel's stored theme
        assert "/static/css/panel.css?v=" in page
        # scene tiles: 4 options, Off needs a hold
        assert page.count('data-option="') == 4
        assert 'data-count="4"' in page and 'data-option="off"' in page and 'data-hold="800"' in page
        assert "Press and hold" in page
        # volume card with the public cap, the lock chip and the paired mute
        assert 'data-control="room.volume"' in page and 'data-mute="room.mute"' in page
        assert "Max 0 dB" in page and "Main stereo" in page
        assert 'role="slider"' in page and 'type="range"' not in page
        assert 'class="mute-btn' in page
        # header: chips per device group, clock, gear; the PIN sheet is ready but hidden
        chips = re.findall(r'<span[^>]*\bdata-devices="([^"]*)"[^>]*>', page)
        assert chips == ["lights", "audio"]
        assert "data-clock" in page and 'data-kiosk-action="gear"' in page
        sheet = re.search(r"<div[^>]*\bdata-pin-sheet\b[^>]*>", page)
        assert sheet and " hidden" in sheet.group(0) and "pin-sheet" in sheet.group(0)
        assert 'data-url="/panel/main/pin"' in page and 'data-length="6"' in page
        assert "data-offline-banner" in page and "data-sleep" in page
        # CSP: no inline styles or scripts; modules load by hashed URL
        assert ' style="' not in page
        for script in re.findall(r"<script\b[^>]*>", page):
            assert "src=" in script or 'type="application/json"' in script, script
        assert "/static/js/panel.js?v=" in page


def test_panel_model_block(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        model = model_of(_get(client).text)
        assert model["slug"] == "main" and model["section"] == "main" and model["name"] == "Main Room"
        assert model["urls"]["ws"] == "/ws/panel/main" and model["urls"]["kiosk"] == "/kiosk"
        assert model["settings"] == {"dim_after_s": 120, "idle_return_s": 300}
        assert model["pin"] == {"length": 6} and model["skip_pin"] is False
        controls = model["controls"]
        assert set(controls) == {"room.lights", "room.volume", "room.mute"}  # main placements only
        assert [o["key"] for o in controls["room.lights"]["options"]] == [
            "full",
            "half",
            "presentation",
            "off",
        ]
        assert controls["room.lights"]["options"][3]["confirm"] == "hold"
        assert controls["room.lights"]["offline"] == "Lights offline"
        assert controls["room.volume"]["display"] == "x32_db"
        volume = next(p for p in model["placements"] if p["control"] == "room.volume")
        assert volume["cap"] == 0.75 and volume["mute"] == "room.mute"
        assert set(model["state"]) == set(controls) and all("seq" in s for s in model["state"].values())
        assert set(model["devices"]) == {"lights", "audio"} and model["devices"]["audio"]["group"] == "Sound"
        assert set(model["modules"]) == {"live", "tiles", "keypad", "idle", "guard"}
        assert all(
            re.fullmatch(r"/static/js/\w+\.js\?v=[0-9a-f]{12}", url) for url in model["modules"].values()
        )
        assert model["presentation"]["online"]["word"] == "Online"
        assert model["build"] == svc_of(client).build and isinstance(model["now"], int)


def test_panel_model_cannot_break_out_of_its_script(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        panel = svc.repo.get_panel("main")
        assert panel is not None
        svc.repo.upsert_panel(panel.model_copy(update={"name": "</script><b>x</b> & co"}))
        client.portal.call(svc.controls.reload)  # type: ignore[union-attr]
        pair(client)
        page = _get(client).text
        block = re.search(r'id="panel-model">(.*?)</script>', page, re.S)
        assert block and "</script>" not in block.group(1) and "<b>" not in block.group(1)
        assert model_of(page)["name"] == "</script><b>x</b> & co"
        assert html_lib.escape("</script><b>x</b> & co") in page  # the heading is escaped HTML


def test_light_theme_and_live_state_render(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        svc = svc_of(client)
        assert client.portal.call(svc.controls.set_panel_theme, "main", Theme.LIGHT)  # type: ignore[union-attr]
        pair(client)
        page = _get(client).text
        assert 'data-theme="light"' in page[:300]
        assert '<meta name="color-scheme" content="light">' in page


def test_a_pin_elevation_never_skips_the_pin_on_the_main_page(make_settings: Callable[..., Settings]) -> None:
    # the advanced page idling back (or a browser "back") must not let the next person in: only a
    # signed-in user with panel.advanced skips the PIN
    with kiosk_client(make_settings) as client:
        pair(client)
        elevate(client)
        page = _get(client).text
        assert model_of(page)["skip_pin"] is False and "data-skip-url" not in page


@pytest.mark.parametrize("device", ["open", "allowlist", "paired"])
def test_signed_in_admin_skips_the_pin_on_any_device(
    make_settings: Callable[..., Settings], device: str
) -> None:
    with kiosk_client(make_settings, client_addr=("192.0.2.31", 40000)) as client:
        if device == "open":
            set_site_mode(client, PanelAuthMode.OPEN)
        elif device == "allowlist":
            set_panel_auth(client, "main", PanelAuthMode.ALLOWLIST, ("192.0.2.0/24",))
        else:
            pair(client)
        assert model_of(_get(client).text)["skip_pin"] is False  # the device alone: PIN needed
        sign_in(client, "admin")
        page = _get(client).text
        assert model_of(page)["skip_pin"] is True
        assert 'data-skip-url="/panel/main/advanced"' in page


def test_model_hides_driver_kinds(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        model = model_of(_get(client).text)
        assert all(
            set(d) == {"name", "group", "command_peers"} for d in model["devices"].values()
        )  # no driver kinds
        assert model["urls"]["lock"] == "/panel/main/lock"
        assert model["controls"]["room.volume"]["feedback"] is True


def test_panels_see_needs_setup_instead_of_a_broken_reason() -> None:
    state = ControlState(value=0.5, status=Status.ERROR, error="binding /x/y on 10.0.0.9: no such path")
    assert (
        public_states({"a": state, "b": state}, {"a": "binding /x/y on 10.0.0.9"})["a"].error == "Needs setup"
    )
    assert public_states({"b": state}, {})["b"].error == state.error  # not broken: the device's words


def test_unavailable_level_cards_say_why(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        pair(client)
        page = _get(client).text
        note = re.search(r'<span data-offline-note class="unavail-note">.*?<span>([^<]*)</span>', page, re.S)
        assert note and note.group(1) == "Sound offline"  # shown by CSS while the card is unavailable


# --------------------------------------------------------------------------- look filter (issue #13)
def _filter_main_lights(client: TestClient, *keys: str) -> None:
    """Show only ``keys`` of the demo lights on the main section (the advanced placement keeps all)."""
    svc = svc_of(client)
    panel = svc.repo.get_panel("main")
    assert panel is not None
    placements = tuple(
        p.model_copy(update={"options": keys})
        if p.control == "room.lights" and p.section.value == "main"
        else p
        for p in panel.placements
    )
    svc.repo.upsert_panel(panel.model_copy(update={"placements": placements}))
    client.portal.call(svc.controls.reload)  # type: ignore[union-attr]


def test_main_page_renders_only_the_placement_looks(make_settings: Callable[..., Settings]) -> None:
    """Hidden looks never reach the main page: no tile, no label, no key in the HTML or the model."""
    from automation_server.core.controls import Actor

    with kiosk_client(make_settings) as client:
        _filter_main_lights(client, "off", "full")
        pair(client)
        page = _get(client).text
        assert re.findall(r'data-option="([^"]+)"', page) == ["full", "off"]  # the control's order
        assert 'data-count="2"' in page
        assert "Half Room" not in page and 'data-option="half"' not in page
        assert 'data-option="presentation"' not in page and ">Presentation<" not in page
        model = model_of(page)
        assert [o["key"] for o in model["controls"]["room.lights"]["options"]] == ["full", "off"]
        note = re.search(r"<p[^>]*\bdata-other-look\b[^>]*>", page)
        assert note and " hidden" in note.group(0) and "Another look is active" in page
        # a hidden look chosen elsewhere: the "another look" sentinel (never its key), a group note, no
        # tile active
        svc = svc_of(client)
        result = client.portal.call(svc.controls.command, Actor.system(), "room.lights", "select", "half")
        assert result.ok
        page = _get(client).text
        note = re.search(r"<p[^>]*\bdata-other-look\b[^>]*>", page)
        assert note and " hidden" not in note.group(0)
        assert (
            'aria-pressed="true"'
            not in page.split('data-scene-group="room.lights"')[1].split("</section>")[0]
        )
        lights = model_of(page)["state"]["room.lights"]
        assert lights["value"] is None and lights["other"] is True
        assert '"half"' not in json.dumps(model_of(page)) and "Half Room" not in page


# --------------------------------------------------------------------------- clean looks (issue #13 part 2)
async def _settled(fn: Callable[[], Any]) -> Any:
    import asyncio

    await asyncio.sleep(0.05)
    return fn()


def _no_settle(client: TestClient) -> None:
    """The demo lights report a mix at once (``settle_s = 0``): these tests run on real time."""
    svc = svc_of(client)
    control = svc.repo.get_control("room.lights")
    assert control is not None
    svc.repo.upsert_control(
        control.model_copy(update={"params": control.params.model_copy(update={"settle_s": 0.0})})
    )
    client.portal.call(svc.controls.reload)  # type: ignore[union-attr]


def _mix(client: TestClient, *addresses: str) -> ControlState:
    svc = svc_of(client)
    lights = svc.devices.get("lights")
    for address in addresses:
        lights.inject_external(address, True)  # type: ignore[union-attr]
    return client.portal.call(_settled, lambda: svc.controls.snapshot(["room.lights"])["room.lights"])  # type: ignore[union-attr]


def test_several_looks_running_show_a_message_on_the_scene_group(
    make_settings: Callable[..., Settings],
) -> None:
    with kiosk_client(make_settings) as client:
        _no_settle(client)
        pair(client)
        page = _get(client).text
        note = re.search(r"<p[^>]*\bdata-look-note\b[^>]*>", page)
        assert note and " hidden" in note.group(0)  # nothing to say
        state = _mix(client, "/look/full", "/look/half")  # a second look at the desk
        assert state.status is Status.ERROR and state.error == "Several looks running: Half Room, Full"
        page = _get(client).text
        note = re.search(r"<p[^>]*\bdata-look-note\b[^>]*>.*?</p>", page, re.S)
        assert note and " hidden" not in note.group(0).split(">")[0]
        assert "Several looks running: Half Room, Full" in note.group(0)
        model = model_of(page)["state"]["room.lights"]
        assert model["error"] == "Several looks running: Half Room, Full" and model["mixed"] is True
        # the shown look runs: its tile is active with a warning, not "Not confirmed"
        tile = re.search(r'<button[^>]*data-option="half"[^>]*>', page)
        assert tile and "is-active is-mixed" in tile.group(0)
        assert "Active, another look still on" in page and "Not confirmed" not in page


def test_hidden_looks_never_reach_a_filtered_page_in_mixed_messages(
    make_settings: Callable[..., Settings],
) -> None:
    """Issue #13 hard requirement: a look hidden from the main section is named nowhere on it — not in
    the HTML, not in the model JSON — even when it runs next to a shown one (a generic word instead)."""
    with kiosk_client(make_settings) as client:
        _no_settle(client)
        _filter_main_lights(client, "full", "off")
        pair(client)
        state = _mix(client, "/look/full", "/look/presentation")  # Presentation is hidden on main
        assert state.error == "Several looks running: Presentation, Full"  # admin surfaces: every label
        page = _get(client).text
        main = page.split('data-scene-group="room.lights"')[1].split("</section>")[0]
        markup = re.sub(
            r'<script type="application/json" id="panel-model">.*?</script>', "", page, flags=re.S
        )
        assert "presentation" not in markup.lower()
        assert "Several looks running: Full, another look" in main
        model = model_of(page)["state"]["room.lights"]
        assert model == {**model, "value": None, "other": True, "mixed": True}
        everything = model_of(page)
        del everything["presentation"]  # the health presentation table (a word, not the look)
        assert "presentation" not in json.dumps(everything).lower()
        assert re.search(r"<p[^>]*\bdata-other-look\b[^>]*>", page).group(0).count(" hidden") == 0  # type: ignore[union-attr]


def test_a_fail_closed_look_filter_shows_no_tiles_and_needs_setup(
    make_settings: Callable[..., Settings],
) -> None:
    with kiosk_client(make_settings) as client:
        _filter_main_lights(client, "renamed")  # every listed look is gone
        pair(client)
        page = _get(client).text
        group = page.split('data-scene-group="room.lights"')[1].split("</section>")[0]
        assert "data-option=" not in group and 'data-count="0"' in group
        assert "data-needs-looks" in group and "Needs setup" in group
        assert model_of(page)["controls"]["room.lights"]["options"] == []
        svc = svc_of(client)
        assert "room.lights" not in svc.controls.broken()  # only this section needs setup


def test_repeat_taps_re_apply_where_every_look_driver_allows_it(
    make_settings: Callable[..., Settings],
) -> None:
    """The demo's simulated lighting re-applies looks harmlessly: the group says so for the no-JS
    render (``data-reapply``) and in the model; a toggle-like driver says nothing."""
    with kiosk_client(make_settings) as client:
        pair(client)
        page = _get(client).text
        assert re.search(r'<section[^>]*data-scene-group="room.lights"[^>]*data-reapply="true"', page)
        assert model_of(page)["controls"]["room.lights"]["reapply"] is True
        svc_of(client).devices.get("lights").idempotent_recall = False  # type: ignore[union-attr]
        page = _get(client).text
        assert "data-reapply" not in page
        assert model_of(page)["controls"]["room.lights"]["reapply"] is False
