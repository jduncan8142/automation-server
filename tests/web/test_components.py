"""Design-system components: CSP-safe markup and the contracts other tickets build on."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fasthtml.common import P, to_xml

from automation_server.auth.sessions import UserSession
from automation_server.core.mapping import format_level, x32_db_to_float
from automation_server.core.model import DisplayLaw, Panel, Section, Theme
from automation_server.drivers.base import Health
from automation_server.settings import BrandSettings
from automation_server.web.components import assets
from automation_server.web.components.forms import (
    Checkbox,
    ErrorSummary,
    FormActions,
    FormField,
    NumberInput,
    PasswordInput,
    Select,
    SubmitButton,
    TextArea,
    TextInput,
)
from automation_server.web.components.icons import FALLBACK_ICON, ICON_NAMES, Icon
from automation_server.web.components.layout import (
    ADMIN_NAV,
    ADMIN_NAV_GROUPS,
    ADMIN_NAV_ICONS,
    HTMX_FILE,
    Chip,
    NavBadge,
    admin_page,
    app_page,
    base_headers,
    error_page,
    format_uptime,
    kiosk_page,
)
from automation_server.web.components.primitives import (
    HEALTH_PRESENTATION,
    Badge,
    Btn,
    Card,
    CodeChip,
    EmptyState,
    HealthPill,
    IconBtn,
    LivePill,
    LockChip,
    PageHeader,
    StatusPill,
)
from automation_server.web.components.slider import (
    UNITY_LEVEL,
    MuteButton,
    Readout,
    Slider,
    display_level,
    display_text,
    slider_marks,
    split_readout,
)
from automation_server.web.components.tables import Column, DataTable
from automation_server.web.components.toasts import (
    ToastItem,
    ToastRegion,
    toast_headers,
    toast_trigger,
)
from automation_server.web.components.toggles import Switch, ThemeToggle, panel_theme_url

BRAND = BrandSettings(support_text="Need help? Call the front desk.", org_name="Example Org")
PANEL = Panel(slug="main", name="Main Room")
USER = UserSession(
    sid_hash="h",
    user_id=1,
    username="ada",
    role="admin",
    display_name="Ada Lovelace",
    created_at=datetime(2026, 1, 1, tzinfo=UTC),
    expires_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=12),
)

REQUIRED_ICONS = {
    "sun", "sun-dim", "sun-medium", "moon", "monitor", "trophy", "power", "volume-2", "volume-x", "mic",
    "music", "speaker", "lightbulb", "sliders-horizontal", "settings", "lock", "lock-open", "log-out",
    "check", "check-circle", "x", "x-circle", "alert-triangle", "info", "wifi", "wifi-off", "server",
    "layout-dashboard",
    "panels-top-left", "toggle-left", "users", "shield", "scroll-text", "palette", "cpu", "key-round",
    "refresh-cw", "plus", "trash-2", "pencil", "chevron-down", "chevron-right", "chevron-left", "arrow-right",
    "timer", "message-circle", "activity", "circle-dashed", "house", "door-open", "presentation",
}  # fmt: skip


def html(*parts: Any) -> str:
    return to_xml(parts if len(parts) != 1 else parts[0])


def assert_csp_safe(markup: str) -> None:
    """No inline styles, no inline script bodies or handlers, nothing loaded from elsewhere."""
    assert not re.search(r"\sstyle\s*=", markup, re.IGNORECASE), "style= attribute"
    for body in re.findall(r"<script\b[^>]*>(.*?)</script>", markup, re.DOTALL | re.IGNORECASE):
        assert body.strip() == "", "inline <script> body"
    for tag in re.findall(r"<script\b[^>]*>", markup, re.IGNORECASE):
        assert re.search(r'\ssrc="/static/', tag), f"script without a local src: {tag}"
    assert not re.search(r"\son[a-z]+\s*=", markup, re.IGNORECASE), "inline event handler"
    assert not re.search(r"""(?:src|href|action)\s*=\s*["'](?:https?:)?//""", markup, re.IGNORECASE), (
        "external URL"
    )
    assert "javascript:" not in markup.lower()


def every_component() -> list[Any]:
    return [
        Icon("sun"),
        Icon("not-an-icon", label="Lights"),
        Btn("Save", variant="primary", icon="check"),
        Btn("Docs", href="/admin/system"),
        IconBtn("refresh-cw", label="Refresh"),
        *(HealthPill(h) for h in Health),
        StatusPill("Valid", tone="ok", icon="check"),
        Badge(3),
        Badge(1, tone="warn", icon="alert-triangle", label="1 degraded"),
        CodeChip("pin_fail", tone="bad"),
        LivePill(True),
        LivePill(False),
        LockChip("Max 0 dB"),
        Card(P("body"), title="Title", sub="sub", actions=Btn("Edit"), title_id="t1"),
        PageHeader("Dashboard", summary="3 devices", actions=Btn("Run")),
        EmptyState("Nothing", text="Add one", actions=Btn("Add")),
        ThemeToggle(Theme.DARK),
        ThemeToggle("light", variant="labels"),
        ThemeToggle(Theme.SYSTEM, target="panel", panel_slug="main"),
        Switch("dim", label="Dim", checked=True, show_state=True),
        ToastRegion(),
        ToastItem("Saved", "success"),
        FormField("Name", "name", hint="h", error="e"),
        TextInput("host", label="Host", required=True),
        PasswordInput("pw", label="Password"),
        NumberInput("idle", label="Idle", value=5, min=1, unit="s"),
        Select("mode", label="Mode", options=["a", "b"], value="b"),
        TextArea("notes", label="Notes", value="x"),
        Checkbox("ok", label="OK", checked=True, error="bad"),
        FormActions(SubmitButton("Save")),
        ErrorSummary(["one", "two"]),
        DataTable(["A", Column("N", numeric=True)], [["x", 1]], caption="c"),
        DataTable(["A"], []),
        Slider(label="Volume", value=0.6, display="x32_db", cap=0.75, readout_id="ro"),
        Slider(
            label="Mics", value=None, display="x32_db", orientation="horizontal", muted=True, disabled=True
        ),
        Slider(label="Bright", value=0.8, orientation="horizontal", size="touch", cap=0.9),
        Readout(0.62, "percent", id="ro2", size="hero"),
        MuteButton(muted=True, target="Volume"),
        MuteButton(muted=False, size="compact"),
    ]


def test_every_component_is_csp_safe() -> None:
    for component in every_component():
        assert_csp_safe(html(component))


def test_every_shell_is_csp_safe() -> None:
    chips = (Chip("Lights", Health.ONLINE, ("lights",)), Chip("Sound", Health.DEGRADED, ("audio",)))
    for page in (
        app_page("Sign in", P("x"), brand=BRAND, theme=Theme.DARK, htmx=True, width="narrow"),
        error_page("Page not found", "Nothing here.", brand=BRAND),
        admin_page("Panels", P("x"), brand=BRAND, user=USER, active="panels", live=True),
        kiosk_page("Main", P("x"), brand=BRAND, panel=PANEL, chips=chips),
        kiosk_page(
            "Adv", P("x"), brand=BRAND, panel=PANEL, section=Section.ADVANCED, action="exit", expires_in=9
        ),
    ):
        assert_csp_safe(html(*page))


# --------------------------------------------------------------------------- icons
def test_sprite_covers_the_required_icons() -> None:
    missing = REQUIRED_ICONS - ICON_NAMES
    assert not missing, missing


def test_icon_markup() -> None:
    plain = html(Icon("sun"))
    assert 'aria-hidden="true"' in plain and 'focusable="false"' in plain and 'class="icon"' in plain
    assert re.search(r'<use href="/static/icons/sprite\.svg\?v=[0-9a-f]{12}#sun">', plain)
    labelled = html(Icon("nope", label='Lights "on"', size="lg"))
    assert 'role="img"' in labelled and "aria-label='Lights \"on\"'" in labelled
    assert f"#{FALLBACK_ICON}" in labelled and 'class="icon icon-lg"' in labelled


# --------------------------------------------------------------------------- toggles
def test_app_theme_toggle() -> None:
    markup = html(ThemeToggle(Theme.DARK))
    assert "data-theme-toggle" in markup and 'data-theme-target="app"' in markup
    assert 'data-theme-cookie="as_theme_app"' in markup and "data-post-url" not in markup
    assert re.search(r'data-theme-value="dark" aria-pressed="true"', markup)
    assert len(re.findall(r'aria-pressed="false"', markup)) == 2
    assert 'role="group" aria-label="Theme"' in markup
    assert html(ThemeToggle("bogus")).count('data-theme-value="system" aria-pressed="true"') == 1


def test_panel_theme_toggle_posts_instead_of_a_cookie() -> None:
    markup = html(ThemeToggle(Theme.LIGHT, target="panel", panel_slug="main"))
    assert 'data-post-url="/panel/main/theme"' in markup and 'data-panel="main"' in markup
    assert "data-theme-cookie" not in markup and "seg-lg seg-stacked" in markup
    with pytest.raises(ValueError, match="panel_slug"):
        ThemeToggle(Theme.LIGHT, target="panel")
    with pytest.raises(ValueError, match="slug"):
        panel_theme_url("../admin")


def test_switch_is_a_native_checkbox() -> None:
    markup = html(Switch("dim", label="Dim at night", checked=True))
    assert 'type="checkbox" role="switch"' in markup and "checked" in markup
    assert "switch-state" not in markup


def test_switch_state_word_follows_the_checkbox() -> None:
    """Both words are rendered; CSS shows the one matching :checked, so it never goes stale."""
    for checked in (True, False):
        markup = html(Switch("dim", label="Dim", checked=checked, show_state=True))
        assert '<span class="switch-state-on">On</span><span class="switch-state-off">Off</span>' in markup
    css = (assets.STATIC_DIR / "css" / "components.css").read_text()
    assert ".switch-input:checked ~ .switch-state .switch-state-off" in css
    assert ".switch-input:not(:checked) ~ .switch-state .switch-state-on" in css
    assert 'for="sw-dim"' in markup and 'id="sw-dim"' in markup


# --------------------------------------------------------------------------- slider
def test_slider_data_contract() -> None:
    value = x32_db_to_float(-6.0)
    markup = html(
        Slider(
            label="Volume", value=value, display="x32_db", cap=0.75, readout_id="ro-v", control="room.volume"
        )
    )
    for needle in (
        'role="slider"', 'tabindex="0"', 'aria-label="Volume"', 'aria-orientation="vertical"',
        'aria-valuemin="0"', 'aria-valuemax="1"',
        f'aria-valuetext="{display_text(format_level(value, DisplayLaw.X32_DB))}"',
        'aria-valuetext="−6.0 dB"',
        "data-slider", 'data-display="x32_db"', 'data-orientation="vertical"', 'data-cap="0.75"',
        'data-grid="1023"', 'data-readout="ro-v"', 'data-control="room.volume"', 'data-step="0.01"',
        'class="slider slider-v"', 'class="slider-lock"', 'class="slider-thumb"',
    ):  # fmt: skip
        assert needle in markup, needle
    assert f'data-value="{value!r}"' in markup and f'aria-valuenow="{value!r}"' in markup  # exact


def test_slider_levels_are_exact_so_the_client_readout_matches() -> None:
    """4-decimal rounding changed the client's first readout on 21 of 1024 X32 steps."""
    for step in (2, 21, 118, 897):
        level = step / 1023
        markup = html(Slider(label="V", value=level, display="x32_db", cap=level))
        value = re.search(r'data-value="([^"]+)"', markup).group(1)  # type: ignore[union-attr]
        assert float(value) == level and f'data-cap="{value}"' in markup
        assert display_level(float(value), "x32_db") == display_level(level, "x32_db")
        assert "is-above-cap" not in markup  # sitting exactly on the cap is not above it
    assert 'data-value="0"' in html(Slider(label="V", value=0.0))
    assert 'data-value="1"' in html(Slider(label="V", value=1.0))


def test_readouts_use_a_real_minus_sign() -> None:
    assert display_text("-6.0 dB") == "−6.0 dB" and display_text("+1.0 dB") == "+1.0 dB"
    assert display_level(0.5, "x32_db") == "−10.0 dB" and display_level(0.62, "percent") == "62%"
    readout = html(Readout(0.5, "x32_db"))
    assert '<span class="readout-value">−10.0</span>' in readout


def test_slider_scale_marks_the_cap_with_a_lock() -> None:
    markup = html(Slider(label="Volume", value=0.5, display="x32_db", cap=0.75))
    cap_tick = re.search(
        r'<span data-at="0.75" class="slider-tick is-cap">0 dB<svg[^>]*><use [^>]*#lock', markup
    )
    assert cap_tick, markup
    assert "is-unity" not in markup  # a 0 dB cap replaces both the 0 tick and the unity line
    uncapped = html(Slider(label="Volume", value=0.5, display="x32_db"))
    assert 'class="slider-line is-unity"' in uncapped and 'class="slider-tick is-unity"' in uncapped
    assert "slider-lock" not in uncapped and "data-cap" not in uncapped


def test_slider_marks() -> None:
    scale, lines = slider_marks("x32_db", 0.875, ticks=(10, 5, 0, -10))
    assert [m.label for m in scale] == ["+10", "+5 dB", "0", "−10"]
    assert [m.kind for m in lines] == ["cap", "unity"]
    assert lines[1].at == UNITY_LEVEL
    pct_scale, pct_lines = slider_marks("percent", None)
    assert [m.label for m in pct_scale] == ["100%", "75%", "50%", "25%", "0%"]
    assert pct_lines == []


def test_slider_states() -> None:
    muted = html(Slider(label="Music", value=0.5, display="x32_db", muted=True, orientation="horizontal"))
    assert 'aria-valuetext="Muted, −10.0 dB"' in muted and "is-muted" in muted
    assert "slider-scale" not in muted and "slider-h" in muted
    unknown = html(Slider(label="Mics", value=None, disabled=True))
    assert 'data-value=""' in unknown and 'aria-valuetext="No value yet"' in unknown
    assert 'aria-disabled="true"' in unknown and 'tabindex="-1"' in unknown and "is-unknown" in unknown
    above = html(Slider(label="V", value=0.9, cap=0.5, page_step=0.2))
    assert "is-above-cap" in above and 'data-page-step="0.2"' in above
    assert "data-grid" not in above  # percent sliders are continuous
    assert "data-cap" not in html(Slider(label="V", value=0.5, cap=1.0))


def test_readout_and_mute_button() -> None:
    assert split_readout("-6.0 dB") == ("-6.0", "dB") and split_readout("62%") == ("62", "%")
    readout = html(Readout(0.75, "x32_db", id="ro", for_id="s1", size="hero"))
    assert '<span class="readout-value">0.0</span><span class="readout-unit">dB</span>' in readout
    assert 'for="s1"' in readout and 'aria-hidden="true"' in readout and "readout-hero" in readout
    assert '<span class="readout-value">—</span>' in html(Readout(None))
    on = html(MuteButton(muted=True, target="Volume"))
    assert 'aria-pressed="true"' in on and ">MUTED<" in on and "#volume-x" in on and "is-muted" in on
    # Label in Name (WCAG 2.5.3): the accessible name starts with the visible word.
    assert "aria-label" not in on and '<span class="sr-only"> Volume</span>' in on
    off = html(MuteButton(muted=False, size="compact"))
    assert 'aria-pressed="false"' in off and ">Mute<" in off and "mute-btn-sm" in off


# --------------------------------------------------------------------------- status
def test_health_is_shape_and_word() -> None:
    for status, shown in HEALTH_PRESENTATION.items():
        markup = html(HealthPill(status))
        assert shown.word in markup and f'data-status="{status.value}"' in markup
        assert ('class="dot"' in markup) if shown.tone == "ok" else (f"#{shown.icon}" in markup)
    assert 'data-status="unknown"' in html(HealthPill("exploded"))


# --------------------------------------------------------------------------- toasts
def test_toast_trigger_header() -> None:
    header = toast_trigger("Saved ✓", "success", timeout_ms=3000)
    assert header.k == "HX-Trigger"
    assert header.v.isascii()
    assert json.loads(header.v) == {"toast": {"message": "Saved ✓", "kind": "success", "timeout": 3000}}
    assert json.loads(toast_headers("x", "nonsense")["HX-Trigger"])["toast"]["kind"] == "info"  # type: ignore[arg-type]
    error = html(ToastItem("Lights offline", "error"))
    assert 'role="alert"' in error and "toast-error" in error and 'aria-label="Dismiss"' in error
    region = html(ToastRegion(variant="kiosk"))
    assert 'id="toasts"' in region and "toasts-kiosk" in region and 'aria-live="polite"' in region
    assert "surface-kiosk" in region  # kiosk toasts take the Glass tokens
    assert "surface-kiosk" not in html(ToastRegion())


# --------------------------------------------------------------------------- forms & tables
def test_fields_are_labelled_and_described() -> None:
    markup = html(TextInput("host", label="Host", hint="host:port", error="Required", required=True))
    assert 'for="f-host"' in markup and 'id="f-host"' in markup
    assert 'aria-describedby="f-host-hint f-host-error"' in markup and 'aria-invalid="true"' in markup
    assert 'id="f-host-error"' in markup and "field-error" in markup and "required" in markup


def test_password_inputs_never_echo_a_value() -> None:
    assert "hunter2" not in html(PasswordInput("pw", label="Password", value="hunter2"))
    assert "hunter2" not in html(FormField("Password", "pw", type="password", value="hunter2"))


def test_select_number_and_checkbox() -> None:
    select = html(Select("mode", label="Mode", options=[("a", "Alpha"), ("b", "Beta")], value="b"))
    assert '<option value="b" selected>Beta</option>' in select and "select-chevron" in select
    number = html(NumberInput("idle", label="Idle", value=300, min=5, unit="s"))
    assert 'type="number"' in number and 'min="5"' in number and 'class="input-suffix"' in number
    box = html(Checkbox("x", label="X", checked=True))
    assert 'type="checkbox"' in box and "checked" in box
    assert ErrorSummary([]) == ""


def test_error_summary_takes_focus_and_links_to_fields() -> None:
    summary = html(ErrorSummary([("f-name", "Enter a name"), "Something else went wrong"]))
    assert 'role="alert"' in summary and 'tabindex="-1"' in summary
    assert re.search(r"<div[^>]*\bautofocus\b[^>]*class=\"error-summary\"", summary)  # focus lands on it
    assert re.search(r'<li>\s*<a href="#f-name">Enter a name</a>\s*</li>', summary)
    assert "<li>Something else went wrong</li>" in summary  # no field: plain text
    assert "Please fix the following" in summary
    assert "autofocus" not in html(ErrorSummary(["x"], autofocus=False))


def test_data_table() -> None:
    markup = html(
        DataTable(
            ["Panel", Column("Sockets", numeric=True)], [["Main", 2]], caption="Panels", caption_hidden=True
        )
    )
    assert '<th scope="col">Panel</th>' in markup and '<th scope="col" class="num">Sockets</th>' in markup
    assert '<td class="num">2</td>' in markup and '<caption class="sr-only">Panels</caption>' in markup
    assert 'class="table-wrap"' in markup
    empty = html(DataTable(["A"], [], empty="No panels yet"))
    assert 'class="empty"' in empty and "No panels yet" in empty


# --------------------------------------------------------------------------- shells
def test_admin_shell() -> None:
    badges = {"panels": 2, "devices": NavBadge(1, tone="warn", label="1 degraded")}
    page = html(
        *admin_page("Devices", P("x"), brand=BRAND, user=USER, active="devices", live=True, nav_badges=badges)
    )
    assert sorted(key for _, keys in ADMIN_NAV_GROUPS for key in keys) == sorted(k for k, _, _ in ADMIN_NAV)
    assert set(ADMIN_NAV_ICONS) == {k for k, _, _ in ADMIN_NAV}
    assert page.count('aria-current="page"') == 2  # the nav link and the breadcrumb
    link = re.search(r'<a [^>]*href="/admin/devices"[^>]*>', page)
    assert link and 'aria-current="page"' in link.group(0) and 'class="nav-link"' in link.group(0)
    for group, _ in ADMIN_NAV_GROUPS:
        assert f">{group}<" in page
    assert '<span class="nav-count">2</span>' in page
    flag = re.search(r'<span class="nav-flag" title="1 degraded">.*?</span></span>', page, re.DOTALL)
    assert flag and '<span class="sr-only"> (1 degraded)</span>' in flag.group(0)
    assert 'aria-label="1 degraded"' not in page  # aria-label on a generic span is not announced
    assert (
        "Ada Lovelace" in page and ">AL<" in page and 'action="/logout"' in page and 'method="post"' in page
    )
    assert "live-pill" in page and "Example Org" in page and "<h1>Devices</h1>" in page
    assert "<meta" not in page.replace('<meta charset="utf-8">', "")  # head metas come from base_headers
    config = re.search(r"<meta name=\"htmx-config\" content='([^']+)'>", html(*base_headers()))
    assert config
    assert json.loads(config.group(1))["selfRequestsOnly"] is True
    assert json.loads(config.group(1))["allowEval"] is False
    assert page.index(HTMX_FILE) < page.index('class="admin-shell')  # htmx before page modules
    assert page.count('id="toasts"') == 1 and "/static/js/slider.js?v=" in page


def test_admin_shell_defaults_live_pill_and_uptime_footer() -> None:
    page = html(*admin_page("Users", P("x"), brand=BRAND, user=USER, active="users", uptime_seconds=273600))
    assert re.search(r'<span data-live="on" role="status" class="live-pill"', page)
    assert "up 3 d 4 h" in page and "sidebar-foot" in page
    assert "live-pill" not in html(*admin_page("U", brand=BRAND, user=USER, active="users", live=None))
    # Wave 4 F60: the same words as Admin → System's uptime tile (format.duration_text)
    assert [format_uptime(s) for s in (0, 59, 61, 3 * 3600 + 120, 90000)] == [
        "0 s",
        "59 s",
        "1 min 1 s",
        "3 h 2 min",
        "1 d 1 h",
    ]


def test_referrer_policy_keeps_origin_on_same_origin_posts() -> None:
    """no-referrer would send Origin: null on native form POSTs (Exit, Sign out)."""
    head = html(*base_headers())
    assert '<meta name="referrer" content="same-origin">' in head and "no-referrer" not in head


def test_app_shell() -> None:
    page = html(*app_page("Sign in", P("x"), brand=BRAND, theme=Theme.LIGHT, width="narrow"))
    assert 'class="skip-link"' in page and 'data-width="narrow"' in page
    assert re.search(r'data-theme-value="light" aria-pressed="true"', page)
    assert "Need help? Call the front desk." in page and HTMX_FILE not in page
    assert '<span class="brand-name">Control Panel</span>' in page
    assert '<a href="/" class="app-brand">' in page


def test_kiosk_facing_app_pages_can_drop_the_home_link() -> None:
    page = html(*app_page("Pair", P("x"), brand=BRAND, home_href=None))
    assert '<span class="app-brand">' in page and 'href="/"' not in page


def test_kiosk_shell_main_and_advanced() -> None:
    chips = (Chip("Lights", Health.ONLINE, ("lights",)), Chip("Sound", Health.OFFLINE, ("audio", "x32")))
    main = html(*kiosk_page("Main", P("x"), brand=BRAND, panel=PANEL, chips=chips))
    assert "kiosk-hardened" in main and "surface-kiosk" in main and "toasts-kiosk" in main
    assert '<h1 class="kiosk-title panel-name">Main Room</h1>' in main
    assert 'data-status="online"' in main and ">Online<" in main
    assert 'data-status="offline"' in main and 'data-devices="audio x32"' in main and ">Offline<" in main
    assert 'data-kiosk-action="gear"' in main and 'aria-haspopup="dialog"' in main
    assert "data-clock" in main and 'data-conn="connecting"' in main and "Need help?" in main
    assert HTMX_FILE not in main and "elevation-chip" not in main
    advanced = html(*kiosk_page("Adv", P("x"), brand=BRAND, panel=PANEL, section=Section.ADVANCED,
                                action="exit", expires_in=102))  # fmt: skip
    assert 'class="kiosk-title-sub">Advanced<' in advanced
    assert 'action="/panel/main/lock"' in advanced and 'method="post"' in advanced and ">Exit<" in advanced
    assert ">1:42<" in advanced and 'data-expires-in="102"' in advanced and 'role="timer"' in advanced
    assert "is-low" in html(*kiosk_page("Adv", brand=BRAND, panel=PANEL, expires_in=12))
    assert 'data-section="advanced"' in advanced


def test_brand_logos_are_content_hashed(tmp_path: Path) -> None:
    (tmp_path / "brand").mkdir()
    (tmp_path / "brand" / "logo.svg").write_text("<svg/>")
    with assets.use_brand_root(tmp_path):
        page = html(*kiosk_page("Main", brand=BrandSettings(logo="brand/logo.svg"), panel=PANEL))
        assert re.search(r'<img src="/brand/logo\.svg\?v=[0-9a-f]{12}"', page)
        (tmp_path / "brand" / "logo.svg").write_text("<svg><g/></svg>")  # replaced: a new URL
        again = html(*kiosk_page("Main", brand=BrandSettings(logo="brand/logo.svg"), panel=PANEL))
        assert again != page
        assert assets.brand_url("brand/missing.svg") == "/brand/missing.svg"
        assert assets.brand_url("../secrets/x.svg") == "/../secrets/x.svg"  # invalid: never looked up


def test_brand_logos_swap_by_theme() -> None:
    assert assets.brand_root() is None  # no request: bare URLs
    brand = BrandSettings(logo="brand/logo.svg", logo_dark="brand/logo-dark.svg", org_name="Org")
    page = html(*kiosk_page("Main", brand=brand, panel=PANEL))
    assert '<img src="/brand/logo.svg" alt="Org" class="logo-light">' in page
    assert '<img src="/brand/logo-dark.svg" alt="Org" class="logo-dark">' in page
    single = html(*app_page("x", brand=BrandSettings(logo="brand/logo.svg")))
    assert '<img src="/brand/logo.svg" alt="">' in single
