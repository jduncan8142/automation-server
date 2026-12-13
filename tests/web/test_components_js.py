"""Runs the browser-module tests in ``tests/js`` (slider display law, drag, throttling, caps; theme
persistence) under Node's built-in test runner. Skipped when Node 18+ is not installed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

JS_TESTS = Path(__file__).resolve().parents[1] / "js"
NODE = shutil.which("node")


def node_major() -> int:
    if NODE is None:
        return 0
    out = subprocess.run([NODE, "--version"], capture_output=True, text=True, check=False, timeout=30)  # noqa: S603
    try:
        return int(out.stdout.strip().lstrip("v").split(".")[0])
    except ValueError:
        return 0


@pytest.mark.skipif(node_major() < 18, reason="Node.js 18+ is needed for node --test")
def test_browser_modules_under_node() -> None:
    files = sorted(str(p) for p in JS_TESTS.glob("*.test.mjs"))
    assert files, "no JS tests found"
    result = subprocess.run(  # noqa: S603
        [NODE, "--test", *files], capture_output=True, text=True, check=False, timeout=120
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
