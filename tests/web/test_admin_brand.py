"""``/admin/brand``: ``config.edit`` only; a read-only preview of the brand pack with contrast warnings
(``web.brand.contrast_warnings``), generated tokens, logos (missing files flagged), a light/dark kiosk
sample and how to change it (architecture §10.3)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from tests.web.test_admin_system_support import assert_csp_safe, login

from automation_server.app import create_app
from automation_server.settings import Settings
from automation_server.web.pages.admin.brand import pretty_css


@pytest.fixture
def branded(make_settings: Callable[..., Settings]) -> Iterator[Callable[..., TestClient]]:
    clients: list[TestClient] = []

    def factory(**brand: object) -> TestClient:
        client = TestClient(create_app(make_settings(brand=brand)))
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def test_permissions(client: TestClient) -> None:
    assert client.get("/admin/brand", follow_redirects=False).status_code == 303
    login(client, "operator")
    assert client.get("/admin/brand", follow_redirects=False).status_code == 403


def test_preview_shows_the_brand_pack(client: TestClient) -> None:
    login(client)
    response = client.get("/admin/brand")
    assert response.status_code == 200
    html = response.text
    for needle in (
        "Control Panel", "brand.product_name", "Demo instance with simulated devices.", "System font stack",
        "Contrast passes", "Contrast OK", "--brand-accent:#3b6ea5;", "/brand/theme.css", "Kiosk sample",
        'role="slider"', "scheme-light", "scheme-dark", "surface-kiosk", "mute-btn", "[brand]",
        'product_name = "Control Panel"', "systemctl restart automation-server", "Generic mark",
    ):  # fmt: skip
        assert needle in html, needle
    assert "inert" in html  # the sample is not interactive
    accent = html[html.index('id="accent-card"') :]
    assert "Contrast OK" in accent[: accent.index("</header>")]  # on the card, not the page background
    assert "<form" not in html.split('id="main"')[1].split("sys-dialog")[0]  # read only
    assert_csp_safe(html)


def test_contrast_warnings_are_listed(branded: Callable[..., TestClient]) -> None:
    client = branded(accent="#ffe14d", accent_dark="#1a1a40")
    login(client)
    html = client.get("/admin/brand").text
    assert "Contrast warnings" in html and "contrast warning" in html
    assert "Accent text on light background" in html and "needs 4.5:1" in html
    assert "Accent fills on dark background" in html and "needs 3:1" in html
    assert 'data-fg="#' in html and 'data-bg="#' in html
    assert "Contrast passes" not in html


def test_missing_logo_files_are_flagged(branded: Callable[..., TestClient], settings: Settings) -> None:
    client = branded(logo="brand/logo.svg", logo_dark="brand/logo-dark.svg")
    (settings.brand_dir / "logo-dark.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    login(client)
    html = client.get("/admin/brand").text
    assert "Missing files" in html and "brand/logo.svg" in html
    assert "File not found" in html
    assert "/brand/logo-dark.svg?v=" in html  # an existing file gets a content-hashed URL
    logos = html[html.index('class="sys-logos"') :]
    assert 'class="sys-mark-missing"' in logos  # never a broken-image glyph for the missing file
    assert 'alt="Light theme logo"' not in logos and 'alt="Dark theme logo"' in logos


def test_logos_are_previewed_in_the_kiosk_header_box(
    branded: Callable[..., TestClient], settings: Settings
) -> None:
    """The preview uses the header's own logo box, so a wide wordmark looks as it will on a kiosk."""
    (settings.brand_dir / "logo.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 32"/>'
    )
    (settings.brand_dir / "favicon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"/>'
    )
    client = branded(logo="brand/logo.svg", favicon="brand/favicon.svg")
    login(client)
    html = client.get("/admin/brand").text
    logos = html[html.index('class="sys-logos"') :]
    boxed = re.findall(r'<span class="kiosk-logo"><img src="/brand/([a-z.]+)\?v=\w+" alt="([^"]+)"', logos)
    assert boxed == [("logo.svg", "Light theme logo"), ("logo.svg", "Dark theme logo")]  # not the favicon
    assert "/brand/favicon.svg?v=" in logos
    assert "32 px in the admin and sign-in headers, 44 px on kiosks" in logos


def test_invalid_font_files_are_reported(branded: Callable[..., TestClient]) -> None:
    client = branded(font_family="Brand Sans", font_files=["brand/BrandSans.ttf"])
    login(client)
    html = client.get("/admin/brand").text
    assert "must be a .woff2 or .woff file; it is skipped." in html
    assert '--brand-font:"Brand Sans"' in html.replace("&quot;", '"')


def test_pretty_css() -> None:
    css = ':root{--brand-accent:#3b6ea5;--brand-font:"A", sans-serif;}\n'
    assert pretty_css(css) == ':root {\n  --brand-accent:#3b6ea5;\n  --brand-font:"A", sans-serif;\n}'
