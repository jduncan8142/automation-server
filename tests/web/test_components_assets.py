"""Static design-system assets: sprite, vendored htmx, CSS and JS hygiene, versioned URLs."""

from __future__ import annotations

import base64
import hashlib
import re
import shutil
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from automation_server.app import create_app
from automation_server.settings import Settings
from automation_server.web.components.assets import (
    STATIC_DIR,
    brand_root,
    brand_url,
    static_url,
    use_brand_root,
)
from automation_server.web.components.layout import DESIGN_SCRIPTS, HTMX_FILE

CSS = {
    name: (STATIC_DIR / "css" / f"{name}.css").read_text(encoding="utf-8")
    for name in ("tokens", "base", "components")
}
CSS_ADMIN = (STATIC_DIR / "css" / "admin.css").read_text(encoding="utf-8")
JS = {
    name: (STATIC_DIR / "js" / f"{name}.js").read_text(encoding="utf-8")
    for name in ("theme", "slider", "toasts")
}


def test_sprite_is_geometry_only_and_licensed() -> None:
    sprite = (STATIC_DIR / "icons" / "sprite.svg").read_text(encoding="utf-8")
    symbols = re.findall(r'<symbol id="([a-z0-9-]+)" viewBox="0 0 24 24">', sprite)
    assert len(symbols) == len(set(symbols)) >= 50
    assert sprite.count("<symbol") == len(symbols)
    body = sprite.split("-->", 1)[1].replace('<svg xmlns="http://www.w3.org/2000/svg">', "", 1)
    for forbidden in ("<script", "style", "href", "http", "<image", "<foreignObject"):
        assert forbidden not in body, forbidden
    assert not re.search(r"\son\w+\s*=", body)
    license_text = (STATIC_DIR / "icons" / "LICENSE").read_text(encoding="utf-8")
    assert "ISC License" in license_text and "Lucide" in license_text


def test_vendored_htmx_matches_the_recorded_digest() -> None:
    path = STATIC_DIR / HTMX_FILE.removeprefix("/static/")
    data = path.read_bytes()
    readme = (STATIC_DIR / "vendor" / "README.md").read_text(encoding="utf-8")
    sri = "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode()
    assert sri in readme
    assert hashlib.sha256(data).hexdigest() in readme
    assert "2.0.11" in readme and data.startswith(b"var htmx=function(){")
    assert (STATIC_DIR / "vendor" / "htmx.LICENSE").read_text(encoding="utf-8").startswith("Zero-Clause BSD")


def test_tokens_define_the_shared_contract() -> None:
    tokens = CSS["tokens"]
    for name in ("--bg", "--surface", "--surface-2", "--border", "--text", "--text-muted", "--accent",
                 "--accent-soft", "--accent-contrast", "--ok", "--warn", "--danger", "--danger-fill",
                 "--radius", "--tap-min", "--gap", "--brand-accent", "--brand-accent-dark", "--brand-font",
                 "--dur", "--z-toast"):  # fmt: skip
        assert re.search(rf"^\s*{re.escape(name)}:", tokens, re.MULTILINE), name
    assert ':root[data-theme="light"] { color-scheme: light; }' in tokens
    assert ':root[data-theme="dark"] { color-scheme: dark; }' in tokens
    assert ':root[data-effects="reduced"]' in tokens
    for status in ("#0d7f55", "#3dd68c", "#a85507", "#f5b544", "#c92a36", "#ff6b6e", "#d42f3c", "#d63842"):
        assert status in tokens, status


def _token_pair(tokens: str, name: str) -> tuple[str, str]:
    """``(light, dark)`` hex values of a ``light-dark()`` (or single-value) colour token."""
    match = re.search(rf"^\s*{re.escape(name)}:\s*([^;]+);", tokens, re.MULTILINE)
    assert match, name
    found = re.findall(r"#[0-9a-fA-F]{6}\b", match.group(1))
    assert len(found) in (1, 2), (name, match.group(1))
    return (found[0], found[-1])


def _contrast(fg: str, bg: str) -> float:
    def luminance(hex_colour: str) -> float:
        channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    hi, lo = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_danger_fill_text_meets_wcag_aa_in_both_themes() -> None:
    """The MUTED label (20px/650) and the 13px Delete buttons are normal-size text: 4.5:1 (WCAG 1.4.3)."""
    fill = _token_pair(CSS["tokens"], "--danger-fill")
    text = _token_pair(CSS["tokens"], "--danger-contrast")
    for scheme, (fg, bg) in zip(("light", "dark"), zip(text, fill, strict=True), strict=True):
        assert _contrast(fg, bg) >= 4.5, f"{scheme}: {fg} on {bg} is {_contrast(fg, bg):.2f}:1"


def _over(hex_colour: str, alpha: float, surface: str) -> str:
    """``hex_colour`` at ``alpha`` composited over ``surface`` (what ``color-mix(…, transparent)`` paints)."""
    pairs = [(int(hex_colour[i : i + 2], 16), int(surface[i : i + 2], 16)) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(alpha * c + (1 - alpha) * s):02x}" for c, s in pairs)


@pytest.mark.parametrize("status", ["ok", "warn", "danger"])
def test_status_pills_meet_wcag_aa_on_every_surface(status: str) -> None:
    """F37: a pill's 12px word needs 4.5:1 on its soft fill, on every surface, in both themes and on
    every page (the darker light-theme shade lives in components.css, not only in the admin shell)."""
    tokens, components = CSS["tokens"], CSS["components"]
    rule = re.search(rf"^\.pill-{status} \{{([^}}]*)\}}", components, re.MULTILINE)
    assert rule, status
    text = re.findall(r"#[0-9a-fA-F]{6}\b", rule.group(1).split("background")[0])
    light_text = text[0] if text else _token_pair(tokens, f"--{status}")[0]
    soft = re.search(rf"--{status}-soft:.*?(\d+)%", tokens)
    assert soft, status
    alpha = int(soft.group(1)) / 100
    for scheme, fg in (("light", light_text), ("dark", _token_pair(tokens, f"--{status}")[1])):
        index = 0 if scheme == "light" else 1
        fill = _token_pair(tokens, f"--{status}")[index]
        for surface in ("--bg", "--surface", "--surface-2"):
            bg = _over(fill, alpha, _token_pair(tokens, surface)[index])
            ratio = _contrast(fg, bg)
            assert ratio >= 4.5, f"{scheme} .pill-{status} on {surface}: {fg} on {bg} is {ratio:.2f}:1"
    assert not re.search(rf"\.admin-shell \.pill-{status}\b", CSS_ADMIN)  # one rule, everywhere


def _css_rules(text: str) -> list[tuple[str, str]]:
    """``(selector, declarations)`` of every innermost rule (``@media`` wrappers drop away)."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return [(sel.strip(), body) for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", text)]


def test_problem_chips_keep_their_state_word() -> None:
    """Header fit (panel.css): only healthy chips lose "Online" for width; a problem chip's word goes
    only in crowded headers (4+ groups, or 3+ on the advanced page, where the icon shape carries it)."""
    kiosk_css = CSS["components"] + (STATIC_DIR / "css" / "panel.css").read_text(encoding="utf-8")
    for selector, body in _css_rules(kiosk_css):
        if not re.search(r"display:\s*none", body):
            continue
        for part in selector.split(","):
            if ".chip-state" not in part or ".elevation-chip" in part:
                continue
            crowded = ":nth-child(4)" in part or (
                '[data-section="advanced"]' in part and ":nth-child(3)" in part
            )
            assert '[data-status="online"]' in part or crowded, part.strip()


def test_header_logos_are_sized_by_height() -> None:
    """A brand logo fills the box's height and keeps its shape (a wordmark is not squeezed into the
    square icon tile); the generic icon keeps the square tile."""
    rules = _css_rules(CSS["components"])

    def declarations(selector: str) -> str:
        return " ".join(body for sel, body in rules if selector in (s.strip() for s in sel.split(",")))

    for box in (".brand-mark", ".kiosk-logo"):
        assert re.search(r"width:\s*var\(--mark\)", declarations(box)), box  # square tile for the icon
        img = declarations(f"{box} img")
        assert re.search(r"height:\s*var\(--mark\)", img) and re.search(r"width:\s*auto", img), box
        assert not re.search(r"(?<!-)width:\s*100%", img), box
        has_img = declarations(f"{box}:has(img)")
        assert re.search(r"width:\s*auto", has_img) and re.search(
            r"max-width:\s*calc\(var\(--mark\) \* 4\)", has_img
        )


def test_css_loads_nothing_from_elsewhere() -> None:
    for name, text in CSS.items():
        assert "@import" not in text, name
        assert not re.search(r"url\(\s*['\"]?(?:https?:)?//", text), name
        assert "expression(" not in text, name


def test_translucency_is_only_an_enhancement() -> None:
    """backdrop-filter appears only inside @supports and never applies with data-effects=reduced."""
    components = CSS["components"]
    supports = components.index("@supports (backdrop-filter: blur(1px))")
    for match in re.finditer(r"backdrop-filter:", components):
        assert match.start() > supports
    block = components[supports:]
    selectors = re.findall(r"([^{}]+)\{\s*-webkit-backdrop-filter", block)
    assert selectors and all(':root:not([data-effects="reduced"])' in s for s in selectors)


def test_reduced_motion_and_kiosk_hardening_exist() -> None:
    base = CSS["base"]
    assert "@media (prefers-reduced-motion: reduce)" in base
    hardened = base[base.index(".kiosk-hardened {") :]
    for rule in ("overscroll-behavior: none", "user-select: none", "touch-action: pan-x pan-y"):
        assert rule in hardened, rule
    assert "font-variant-numeric: tabular-nums" in base
    assert ":focus-visible" in base
    assert "touch-action: none" in CSS["components"]  # sliders own their gestures


@pytest.mark.parametrize("name", ["theme", "slider", "toasts"])
def test_js_is_csp_safe(name: str) -> None:
    text = JS[name]
    for forbidden in ("setAttribute('style'", 'setAttribute("style"', ".cssText", "innerHTML", "outerHTML",
                      "eval(", "new Function", "document.write", "insertAdjacentHTML"):  # fmt: skip
        assert forbidden not in text, forbidden
    assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", text), "external URL"


def test_static_url_versions_existing_files_only() -> None:
    versioned = static_url("/static/css/tokens.css")
    digest = hashlib.sha256((STATIC_DIR / "css" / "tokens.css").read_bytes()).hexdigest()[:12]
    assert versioned == f"/static/css/tokens.css?v={digest}"
    assert static_url("/static/css/panel-not-written-yet.css") == "/static/css/panel-not-written-yet.css"
    assert static_url("/static/../settings.py") == "/static/../settings.py"
    assert static_url("/static/css/") == "/static/css/"
    assert static_url("/brand/theme.css") == "/brand/theme.css"
    assert static_url("/static/css/tokens.css?v=1") == "/static/css/tokens.css?v=1"


def test_static_url_follows_file_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from automation_server.web.components import assets

    (tmp_path / "a.css").write_text("one", encoding="utf-8")
    monkeypatch.setattr(assets, "STATIC_DIR", tmp_path)
    first = assets.static_url("/static/a.css")
    (tmp_path / "a.css").write_text("two!", encoding="utf-8")
    assert assets.static_url("/static/a.css") != first


def test_brand_root_is_per_context_not_per_process(tmp_path: Path) -> None:
    (tmp_path / "brand").mkdir()
    (tmp_path / "brand" / "logo.svg").write_text("<svg/>")
    assert brand_root() is None and brand_url("brand/logo.svg") == "/brand/logo.svg"  # no request: bare
    with use_brand_root(tmp_path):
        assert brand_root() == tmp_path
        assert re.fullmatch(r"/brand/logo\.svg\?v=[0-9a-f]{12}", brand_url("brand/logo.svg"))
    assert brand_root() is None  # restored after the block


def test_apps_with_different_data_dirs_keep_their_own_brand_urls(
    tmp_path: Path, data_dir: Path, make_settings: Callable[..., Settings]
) -> None:
    """Each app hashes logos from its own data directory, whichever app was created last."""
    expected: dict[str, str] = {}
    clients: dict[str, TestClient] = {}
    with ExitStack() as stack:  # a failure entering the second app still exits the first
        for name in ("one", "two"):
            root = tmp_path / name
            shutil.copytree(data_dir, root)
            logo = f'<svg xmlns="http://www.w3.org/2000/svg"><title>{name}</title></svg>'.encode()
            (root / "brand" / "logo.svg").write_bytes(logo)
            expected[name] = hashlib.sha256(logo).hexdigest()[:12]
            settings = make_settings(data_dir=root, brand={"logo": "brand/logo.svg"})
            clients[name] = stack.enter_context(TestClient(create_app(settings)))
        for name in ("one", "two", "one"):
            html = clients[name].get("/login").text
            assert re.findall(r'src="/brand/logo\.svg\?v=([0-9a-f]+)"', html) == [expected[name]], name
    assert brand_root() is None  # nothing leaked into the test's own context


def test_design_assets_are_served(client: TestClient) -> None:
    for path in (*DESIGN_SCRIPTS, HTMX_FILE, "/static/icons/sprite.svg", "/static/css/components.css"):
        response = client.get(static_url(path))
        assert response.status_code == 200, path
    assert (
        client.get("/static/js/slider.js")
        .headers["content-type"]
        .startswith(("text/javascript", "application/javascript"))
    )
