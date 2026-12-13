"""Brand pack: generated theme.css (validated, never raw), contrast picks, ETags, the manifest."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from automation_server.app import create_app
from automation_server.settings import BrandSettings, Settings
from automation_server.web.brand import (
    FALLBACK_CSS,
    BrandValueError,
    accent_contrast,
    accent_ink,
    contrast_ratio,
    contrast_warnings,
    etag_for,
    font_faces,
    manifest_data,
    mix_oklab,
    theme_css,
)


def unchecked(**values: object) -> BrandSettings:
    """A BrandSettings that skipped pydantic validation (a hand-built or future-loader object)."""
    return BrandSettings.model_construct(**{**BrandSettings().model_dump(), **values})


# --------------------------------------------------------------------------- generated CSS
def test_default_theme_css_sets_only_brand_inputs() -> None:
    css = theme_css(BrandSettings())
    assert "--brand-accent:#3b6ea5;" in css and "--brand-accent-dark:#3b6ea5;" in css
    assert "--brand-accent-contrast:#ffffff;" in css
    assert "--brand-font:ui-sans-serif" in css
    assert "@font-face" not in css and "url(" not in css


def test_dark_accent_font_and_font_files() -> None:
    brand = BrandSettings(
        accent="#C8102E",
        accent_dark="#FFD966",
        font_family="Brand Sans",
        font_files=["brand/fonts/BrandSans.woff2", "brand/fonts/BrandSans.woff"],
    )
    css = theme_css(brand)
    assert "--brand-accent:#c8102e;" in css and "--brand-accent-dark:#ffd966;" in css
    assert "--brand-accent-dark-contrast:#000000;" in css  # pale yellow takes black text
    assert '--brand-font:"Brand Sans", ui-sans-serif' in css
    assert (
        '@font-face{font-family:"Brand Sans";src:url("/brand/fonts/BrandSans.woff2") format("woff2"), '
        'url("/brand/fonts/BrandSans.woff") format("woff");'
    ) in css
    assert "font-weight:100 900;font-style:normal;font-display:swap" in css  # one variable font


def test_static_weights_get_one_font_face_each() -> None:
    brand = BrandSettings(
        font_family="Brand Sans",
        font_files=[
            "brand/fonts/BrandSans-Regular.woff",
            "brand/fonts/BrandSans-Regular.woff2",
            "brand/fonts/BrandSans-Bold.woff2",
            "brand/fonts/BrandSans-SemiBoldItalic.woff2",
            "brand/fonts/BrandSans-Italic.woff2",
            "brand/fonts/InterVariable-Italic.woff2",
        ],
    )
    faces = [(f.weight, f.style, [fmt for _, fmt in f.sources]) for f in font_faces(brand)]
    assert faces == [
        ("400", "normal", ["woff2", "woff"]),  # grouped, woff2 first
        ("700", "normal", ["woff2"]),
        ("600", "italic", ["woff2"]),
        ("400", "italic", ["woff2"]),
        ("100 900", "italic", ["woff2"]),  # "Variable" in the name
    ]
    css = theme_css(brand)
    assert css.count("@font-face") == 5
    assert "font-weight:700;font-style:normal" in css and "font-weight:600;font-style:italic" in css


@pytest.mark.parametrize(
    "values",
    [
        {"accent": "#fff;}body{display:none}"},
        {"accent": "red"},
        {"accent": "#12345g"},
        {"accent_dark": "#000000}"},
        {"font_family": 'Inter";} body {color:red'},
        {"font_family": "Inter\\"},
        {"font_family": "x" * 65},
        {"font_family": "Brand", "font_files": ["brand/../secrets/session_key.woff2"]},
        {"font_files": ['brand/a.woff2") ;}body{x:url("y']},
        {"font_files": ["brand/font.ttf"]},
        {"font_files": ["/etc/passwd"]},
    ],
)
def test_injection_attempts_are_rejected_twice(values: dict[str, object]) -> None:
    """Pydantic refuses them at load time, and theme_css refuses them again if they slip through."""
    with pytest.raises(BrandValueError):
        theme_css(unchecked(**values))
    if values.get("font_files") != ["brand/font.ttf"]:  # the suffix rule lives in theme_css only
        with pytest.raises(ValidationError):
            BrandSettings(**values)  # type: ignore[arg-type]


def test_font_files_without_a_family_are_ignored() -> None:
    assert "@font-face" not in theme_css(BrandSettings(font_files=["brand/f.woff2"]))


def test_invalid_font_entries_can_be_skipped() -> None:
    brand = BrandSettings(font_family="Brand Sans", font_files=["brand/a.ttf", "brand/b.woff2"])
    problems: list[str] = []
    css = theme_css(brand, on_invalid_font=problems.append)
    assert css.count("@font-face") == 1 and "/brand/b.woff2" in css and "a.ttf" not in css
    assert len(problems) == 1 and "brand/a.ttf" in problems[0]


# --------------------------------------------------------------------------- contrast
def test_contrast_math_and_text_on_accent_pick() -> None:
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast_ratio("#777777", "#777777") == pytest.approx(1.0)
    assert accent_contrast("#2f6feb") == "#ffffff"  # white passes AA (4.57), so white is kept
    assert accent_contrast("#3b6ea5") == "#ffffff"
    assert accent_contrast("#ffff00") == "#000000"
    assert accent_contrast("#e9a23b") == "#000000"
    with pytest.raises(BrandValueError):
        contrast_ratio("#fff", "#000000")


def test_accent_ink_mirrors_the_css_color_mix() -> None:
    assert mix_oklab("#2f6feb", "#000000", 1.0) == "#2f6feb"
    assert mix_oklab("#2f6feb", "#ffffff", 0.0) == "#ffffff"
    assert mix_oklab("#808080", "#000000", 0.5) == "#2e2e2e"  # OKLab L 0.60 -> 0.30
    assert accent_ink("#2f6feb", dark=False) == mix_oklab("#2f6feb", "#000000", 0.86)
    assert accent_ink("#2f6feb", dark=True) == mix_oklab("#2f6feb", "#ffffff", 0.60)


def test_contrast_warnings_flag_weak_pairs() -> None:
    # The design default and the shipped default pass once text is checked as rendered (accent-ink).
    assert contrast_warnings(BrandSettings(accent="#2f6feb")) == []
    assert contrast_warnings(BrandSettings(accent="#3b6ea5")) == []
    assert contrast_warnings(BrandSettings(accent="#1d4ed8", accent_dark="#7aa2f7")) == []
    dark_only = contrast_warnings(BrandSettings(accent="#1d4ed8"))  # a dim fill on the dark background
    assert [(w.what, w.minimum) for w in dark_only] == [("Accent fills on dark background", 3.0)]
    pale = contrast_warnings(BrandSettings(accent="#ffe066", accent_dark="#14213d"))
    whats = {w.what for w in pale}
    assert {"Accent text on light background", "Accent text on dark background"} <= whats
    assert {"Accent fills on light background", "Accent fills on dark background"} <= whats
    assert all(w.ratio < w.minimum for w in pale)


# --------------------------------------------------------------------------- HTTP
def test_theme_css_route_has_etag_and_no_cache(client: TestClient) -> None:
    response = client.get("/brand/theme.css")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert response.headers["cache-control"] == "no-cache"
    etag = response.headers["etag"]
    assert etag == etag_for(response.text)
    for header in (etag, f"W/{etag}", f'"nope", {etag}', "*"):
        revalidated = client.get("/brand/theme.css", headers={"if-none-match": header})
        assert revalidated.status_code == 304, header
        assert revalidated.headers["etag"] == etag
    assert client.get("/brand/theme.css", headers={"if-none-match": '"stale"'}).status_code == 200


def test_a_ttf_font_never_breaks_theme_css(
    make_settings: Callable[..., Settings], caplog: pytest.LogCaptureFixture
) -> None:
    """Settings accept any brand/ path; /brand serves only woff2/woff, so the entry is skipped."""
    settings = make_settings(
        brand={"accent": "#b4005a", "font_family": "Brand Sans", "font_files": ["brand/fonts/BrandSans.ttf"]}
    )
    with caplog.at_level(logging.WARNING), TestClient(create_app(settings)) as client:
        for _ in range(2):
            response = client.get("/brand/theme.css")
            assert response.status_code == 200
            assert "--brand-accent:#b4005a;" in response.text and "@font-face" not in response.text
    warnings = [r for r in caplog.records if "BrandSans.ttf" in r.getMessage()]
    assert len(warnings) <= 1  # once per process (an earlier test may already have logged it)


def test_rejected_brand_values_serve_the_default_theme(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = client.app_state["services"].settings
    monkeypatch.setattr(settings, "brand", unchecked(accent="#fff;}body{display:none}"))
    response = client.get("/brand/theme.css")
    assert response.status_code == 200 and response.text == FALLBACK_CSS


def test_brand_font_and_favicon_urls_are_content_hashed(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(
        brand={
            "font_family": "Brand Sans",
            "font_files": ["brand/fonts/BrandSans.woff2"],
            "favicon": "brand/icon.svg",
        }
    )
    fonts = Path(settings.data_dir) / "brand" / "fonts"
    fonts.mkdir(parents=True)
    (fonts / "BrandSans.woff2").write_bytes(b"wOF2 test")
    (Path(settings.data_dir) / "brand" / "icon.svg").write_text("<svg/>")
    with TestClient(create_app(settings)) as client:
        css = client.get("/brand/theme.css").text
        assert re.search(r'url\("/brand/fonts/BrandSans\.woff2\?v=[0-9a-f]{12}"\) format\("woff2"\)', css)
        icon = client.get("/manifest.webmanifest").json()["icons"][0]["src"]
        assert re.fullmatch(r"/brand/icon\.svg\?v=[0-9a-f]{12}", icon)
        assert client.get(icon).status_code == 200


def test_theme_css_follows_the_configured_brand(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(brand={"accent": "#0E8A70", "product_name": "Hall Controls"})
    with TestClient(create_app(settings)) as client:
        css = client.get("/brand/theme.css").text
        assert "--brand-accent:#0e8a70;" in css
        manifest = client.get("/manifest.webmanifest").json()
        assert manifest["name"] == "Hall Controls" and manifest["theme_color"] == "#0e8a70"


def test_manifest_route(client: TestClient) -> None:
    response = client.get("/manifest.webmanifest")
    assert response.headers["content-type"].startswith("application/manifest+json")
    assert response.headers["cache-control"] == "no-cache"
    body = response.json()
    assert body["start_url"] == "/" and body["display"] == "standalone" and body["icons"] == []
    again = client.get("/manifest.webmanifest", headers={"if-none-match": response.headers["etag"]})
    assert again.status_code == 304


def test_manifest_icon_type_follows_the_favicon() -> None:
    assert manifest_data(BrandSettings(favicon="brand/favicon.svg"))["icons"] == [
        {"src": "/brand/favicon.svg", "sizes": "any", "type": "image/svg+xml"}
    ]
    assert manifest_data(BrandSettings(favicon="brand/icon.png"))["icons"][0]["type"] == "image/png"  # type: ignore[index]
    assert manifest_data(unchecked(favicon="../secrets/x.svg"))["icons"] == []
