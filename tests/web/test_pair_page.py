"""``GET/POST /pair``: the pairing keypad and the pairing flow (architecture §9.6) — good, wrong,
expired and throttled codes, the global burn, and the ``as_panel`` cookie flags."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from tests.web.test_kiosk_support import (
    SAME_ORIGIN,
    css_block,
    css_px,
    kiosk_client,
    panel_css,
    set_site_mode,
    svc_of,
)

from automation_server.auth.panels import PANEL_COOKIE_MAX_AGE
from automation_server.auth.throttle import pair_keys
from automation_server.clock import FakeClock
from automation_server.core.model import PanelAuthMode
from automation_server.settings import Settings
from automation_server.web.pages.pair import BAD_CODE, BURNED, OUTSIDE_NETWORK


def _post(client, code: str):  # type: ignore[no-untyped-def]
    return client.post("/pair", data={"code": code}, headers=SAME_ORIGIN, follow_redirects=False)


def test_pair_page_is_an_on_screen_keypad(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        page = client.get("/pair")
        assert page.status_code == 200
        html = page.text
        assert 'data-theme="system"' in html[:400] and 'data-theme-key="app"' in html[:400]
        assert "data-pair-keypad" in html and 'method="post" action="/pair"' in html
        assert '<input type="hidden" name="code"' in html  # never a focusable text field (no OS keyboard)
        # ...except the no-JS fallback, which keypad.js removes on start (CSS hides it until then)
        outside = re.sub(r"<div data-pair-fallback.*?</form>", "</form>", html, flags=re.S)
        assert "data-pair-fallback" in html and "data-pair-fallback" not in outside
        assert 'type="text"' not in outside and "inputmode" not in outside
        for key in [*"0123456789", "del", "ok"]:
            assert f'data-key="{key}"' in html
        assert html.count('class="pair-digit"') == 6
        assert 'href="/login"' not in html  # the brand is not a link on a public wall panel
        assert "/static/js/keypad.js?v=" in html and "/static/js/guard.js?v=" in html
        assert "/static/css/panel.css?v=" in html  # the keypad styles
        assert ' style="' not in html  # CSP: no inline styles
        for script in re.findall(r"<script\b[^>]*>", html):
            assert "src=" in script, script  # no inline script bodies


def test_pair_page_fits_the_smallest_panel_with_touch_sized_controls() -> None:
    # F32: at 800x480 the page was 597px tall (a kiosk shows no scrollbar) and the header theme toggle
    # had 32x28px buttons; /pair keeps the toggle (architecture §10) with 44px targets
    css = panel_css()
    toggle = css_block(css, ".app-shell:has(.pair-page) .app-header .theme-toggle.seg-icons .seg-btn")[1]
    assert css_px(toggle, "width") >= 44 and css_px(toggle, "min-height") >= 44
    _, short = css_block(css, "@media (max-height: 520px) and (min-width: 761px)")
    header = css_px(css_block(short, ".app-shell:has(.pair-page) .app-header")[1], "height")
    main_pad = css_px(css_block(short, ".app-shell:has(.pair-page) .app-main")[1], "padding")
    card_pad = css_px(css_block(short, ".pair")[1], "padding")
    keypad = css_block(short, ".pair .keypad")[1]
    key, row_gap = css_px(keypad, "--key"), css_px(keypad, "gap")
    assert key >= 64  # still a comfortable keypad
    card = 4 * key + 3 * row_gap + 2 * card_pad + 2
    footer = 2 * css_px(css_block(css, ".app-shell:has(.pair-page) .app-footer")[1], "padding") + 20 + 1
    assert header + 2 * main_pad + card + footer <= 480


def test_good_code_pairs_and_sets_the_cookie(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        code, _ = svc_of(client).auth.panels.issue_pairing_code("main")
        response = _post(client, code)
        assert response.status_code == 303 and response.headers["location"] == "/panel/main"
        cookie = response.headers["set-cookie"]
        assert cookie.startswith("as_panel=")
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
        assert f"Max-Age={PANEL_COOKIE_MAX_AGE}" in cookie and "Secure" not in cookie
        assert client.get("/panel/main", follow_redirects=False).status_code == 200
        assert _post(client, code).status_code == 401  # single use
        actions = [r.action for r in client.portal.call(_drain, client)]  # type: ignore[union-attr]
        assert "panel_paired" in actions


async def _drain(client):  # type: ignore[no-untyped-def]
    svc = svc_of(client)
    await svc.audit.flush()
    return svc.repo.query_audit(limit=50)


def test_https_uses_the_host_prefix(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings, server={"https": True}) as client:
        client.base_url = "https://testserver"  # type: ignore[assignment]
        code, _ = svc_of(client).auth.panels.issue_pairing_code("main")
        response = client.post(
            "/pair", data={"code": code}, headers={"origin": "https://testserver"}, follow_redirects=False
        )
        assert response.status_code == 303
        cookie = response.headers["set-cookie"]
        assert cookie.startswith("__Host-as_panel=") and "Secure" in cookie


def test_pair_networks_refuse_outsiders_without_burning_codes(make_settings: Callable[..., Settings]) -> None:
    """Wave 4 F23: with ``security.pair_cidrs`` set, a client elsewhere on the LAN cannot cancel the
    outstanding codes, and the kiosk still pairs."""
    security = {"pair_cidrs": ["198.51.100.0/24"]}
    with kiosk_client(make_settings, client_addr=("192.168.1.50", 50000), security=security) as client:
        svc = svc_of(client)
        code, _ = svc.auth.panels.issue_pairing_code("main")
        for _ in range(12):
            refused = _post(client, "000000" if code != "000000" else "111111")
            assert refused.status_code == 403 and OUTSIDE_NETWORK in refused.text
            assert refused.headers["cache-control"] == "no-store" and "retry-after" not in refused.headers
        assert svc.auth.pair_throttle.lockouts() == {} and svc.auth.panels.pairing_failures == 0
        assert len(svc.repo.list_pairing_codes(outstanding_only=True)) == 1  # not burned
    with kiosk_client(make_settings, client_addr=("198.51.100.5", 50000), security=security) as kiosk:
        paired = _post(kiosk, code)
        assert paired.status_code == 303 and paired.headers["location"] == "/panel/main"


def test_wrong_code_shows_a_message(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        svc_of(client).auth.panels.issue_pairing_code("main")
        response = _post(client, "000000")
        assert response.status_code == 401
        assert "set-cookie" not in response.headers
        assert BAD_CODE.split(" —")[0] in response.text and "data-pair-keypad" in response.text
        assert _post(client, "not digits").status_code == 401


def test_expired_code_is_refused(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        code, _ = svc_of(client).auth.panels.issue_pairing_code("main")
        client.portal.call(clock.advance, 601)  # type: ignore[union-attr]
        response = _post(client, code)
        assert response.status_code == 401 and "set-cookie" not in response.headers


def test_throttled_attempts_get_429_and_a_countdown(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        code, _ = svc_of(client).auth.panels.issue_pairing_code("main")
        statuses = [_post(client, f"00000{n}").status_code for n in range(5)]
        assert statuses == [401] * 5  # four free failures, the fifth starts a wait
        refused = _post(client, code)  # even the right code is not checked while throttled
        assert refused.status_code == 429
        assert int(refused.headers["retry-after"]) >= 1
        assert "Too many tries" in refused.text and "data-retry-after=" in refused.text
        assert "is-locked" in refused.text and "data-pair-wait" in refused.text
        client.portal.call(clock.advance, 2)  # type: ignore[union-attr]
        assert _post(client, code).status_code == 303


def test_ten_failures_burn_outstanding_codes(make_settings: Callable[..., Settings]) -> None:
    clock = FakeClock()
    with kiosk_client(make_settings, clock=clock) as client:
        svc = svc_of(client)
        code, _ = svc.auth.panels.issue_pairing_code("main")
        last = None
        for n in range(10):  # sit out each wait (well inside the code's 10 minutes)
            wait = max(svc.auth.pair_throttle.wait(key) for key in pair_keys("testclient"))
            client.portal.call(clock.advance, wait)  # type: ignore[union-attr]
            last = _post(client, f"1{n:05d}")
            assert last.status_code == 401, n
        assert last is not None and BURNED.split(":")[0] in last.text
        wait = max(svc.auth.pair_throttle.wait(key) for key in pair_keys("testclient"))
        client.portal.call(clock.advance, wait)  # type: ignore[union-attr]
        assert _post(client, code).status_code == 401  # the outstanding code was burned


def test_cross_site_pair_post_is_refused(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        code, _ = svc_of(client).auth.panels.issue_pairing_code("main")
        evil = client.post("/pair", data={"code": code}, headers={"origin": "http://evil.example"})
        assert evil.status_code == 403
        assert _post(client, code).status_code == 303  # the code was not consumed by the refusal


def test_oversized_or_unsized_form_posts_are_refused_before_parsing(
    make_settings: Callable[..., Settings],
) -> None:
    with kiosk_client(make_settings) as client:
        set_site_mode(client, PanelAuthMode.OPEN)  # /pin needs only the (open) credential
        big = {"code": "1" * 6, "pad": "x" * 5000}
        for path in ("/pair", "/panel/main/pin", "/panel/main/theme"):
            response = client.post(path, data=big, headers=SAME_ORIGIN, follow_redirects=False)
            assert response.status_code == 413, path

        def chunks() -> Any:
            yield b"code=123456"

        response = client.post(
            "/pair",
            content=chunks(),
            headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
        )
        assert response.status_code == 411


def test_pair_page_has_a_no_js_fallback_field(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        html = client.get("/pair").text
    assert "data-pair-fallback" in html
    assert 'inputmode="numeric"' in html and 'autocomplete="one-time-code"' in html
    assert 'type="submit"' in html


def test_fallback_field_pairs_when_the_keys_never_ran(make_settings: Callable[..., Settings]) -> None:
    with kiosk_client(make_settings) as client:
        code, _ = svc_of(client).auth.panels.issue_pairing_code("main")
        # The hidden field the keys fill comes first and stays empty; the fallback field holds the code.
        response = client.post(
            "/pair",
            data={"code": ["", code]},
            headers=SAME_ORIGIN,
            follow_redirects=False,
        )
        assert response.status_code == 303 and response.headers["location"] == "/panel/main"
