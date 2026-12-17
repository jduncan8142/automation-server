"""Kiosk scripts stay runnable on the oldest supported kiosk browser, iPad Safari 15.4 (issue #12).

Not a parser: a list of APIs and syntax newer than Safari 15.4 that would break a kiosk page if used
without a feature test. Extend it when a new one is worth guarding; admin scripts are exempt
(admins use evergreen browsers).
"""

from __future__ import annotations

import re
from pathlib import Path

import automation_server

JS_DIR = Path(automation_server.__file__).parent / "static" / "js"
KIOSK_SCRIPTS = (
    "guard.js",
    "idle.js",
    "keypad.js",
    "live.js",
    "panel.js",
    "slider.js",
    "theme.js",
    "tiles.js",
    "toasts.js",
)
TOO_NEW = {
    r"\.toSorted\(|\.toReversed\(|\.toSpliced\(": "Safari 16",
    r"\bPromise\.withResolvers\b": "Safari 17.4",
    r"\b(?:Object|Map)\.groupBy\b": "Safari 17.4",
    r"\bArray\.fromAsync\b": "Safari 16.4",
    r"\.(?:union|intersection|difference|symmetricDifference)\(": "Safari 17 (Set methods)",
    r"\.showPopover\(|\.hidePopover\(|\.togglePopover\(": "Safari 17",
    r"/[^/\n]+/[a-z]*v[a-z]*\.(?:test|exec)\(": "Safari 17 (regex v flag)",
}
"""Pattern → first Safari that has it."""
FEATURE_TESTED = {"checkVisibility", "requestSubmit"}
"""Newer APIs the kiosk scripts already call behind a ``typeof`` check."""


def test_kiosk_scripts_avoid_apis_newer_than_safari_15_4() -> None:
    for name in KIOSK_SCRIPTS:
        text = (JS_DIR / name).read_text(encoding="utf-8")
        for pattern, since in TOO_NEW.items():
            match = re.search(pattern, text)
            assert match is None, f"{name}: {match.group(0) if match else ''} needs {since}"


def test_newer_apis_are_feature_tested() -> None:
    for name in KIOSK_SCRIPTS:
        text = (JS_DIR / name).read_text(encoding="utf-8")
        for api in FEATURE_TESTED:
            if f".{api}(" in text:
                assert re.search(rf"typeof [\w.?]+\.{api} === 'function'", text), f"{name}: {api}"
