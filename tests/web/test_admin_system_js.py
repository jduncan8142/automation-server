"""``static/js/admin-system.js`` pure helpers under Node: the duration read-out mirrors the server's
``duration_text``, error toasts, popover placement and the digits-only filter. Skipped without Node 18+."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from automation_server.web.components.assets import STATIC_DIR
from automation_server.web.pages.admin._system.common import duration_text

NODE = shutil.which("node")
MODULE = (STATIC_DIR / "js" / "admin-system.js").as_uri()
ADMIN_MODULE = (STATIC_DIR / "js" / "admin.js").as_uri()  # error toasts are shared by every admin page
SECONDS = (0, 1, 45, 59, 60, 61, 90, 120, 150, 599, 3600, 3660, 5400, 7200, 86399, 86400, 93600, 1e6, 12.6)


def node_major() -> int:
    if NODE is None:
        return 0
    out = subprocess.run([NODE, "--version"], capture_output=True, text=True, check=False, timeout=30)  # noqa: S603
    try:
        return int(out.stdout.strip().lstrip("v").split(".")[0])
    except ValueError:
        return 0


def run_node(script: str) -> str:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "--input-type=module", "-e", script], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout


pytestmark = pytest.mark.skipif(node_major() < 18, reason="Node.js 18+ is needed")


def test_format_duration_mirrors_the_server() -> None:
    script = f"""
import {{ formatDuration }} from {json.dumps(MODULE)};
console.log(JSON.stringify({json.dumps(list(SECONDS))}.map(formatDuration)));
console.log(JSON.stringify([formatDuration(-1), formatDuration('abc'), formatDuration('120')]));
"""
    first, second = run_node(script).strip().splitlines()
    assert json.loads(first) == [duration_text(s) for s in SECONDS]
    assert json.loads(second) == ["", "", "2 min"]


def test_error_messages_placement_and_digits() -> None:
    script = f"""
import assert from 'node:assert/strict';
import {{ placeBelow, digitsOnly }} from {json.dumps(MODULE)};
import {{ errorMessage }} from {json.dumps(ADMIN_MODULE)};
assert.match(errorMessage(403), /permission/);
assert.match(errorMessage(0), /could not be reached/);
assert.match(errorMessage(413), /too large/);
assert.match(errorMessage(503), /\\(503\\)/);
const below = placeBelow({{top: 100, right: 500, bottom: 130}}, 200, 150, 1280, 800);
assert.deepEqual(below, {{left: 300, top: 136}});
const flipped = placeBelow({{top: 700, right: 100, bottom: 730}}, 200, 150, 1280, 800);
assert.deepEqual(flipped, {{left: 8, top: 544}});
assert.equal(digitsOnly('12a3 4-5'), '12345');
assert.equal(digitsOnly(null), '');
console.log('ok');
"""
    assert run_node(script).strip() == "ok"


def test_closed_menus_never_keep_a_style_attribute() -> None:
    """htmx copies a replaced element's ``style`` at settle (refused by CSP style-src 'self'), so a menu
    drops the placement it was given as soon as it closes, and before any swap."""
    script = f"""
import assert from 'node:assert/strict';
import {{ onToggle, onBeforeSwap, resetPopover }} from {json.dumps(MODULE)};
function fakeMenu() {{
  const attrs = new Map([['style', 'left: 10px; top: 20px;']]);
  return {{
    classList: {{ contains: (c) => c === 'sys-pop' }},
    hasAttribute: (n) => attrs.has(n),
    removeAttribute: (n) => attrs.delete(n),
    attrs,
  }};
}}
const menu = fakeMenu();
onToggle({{ target: menu, newState: 'closed' }});
assert.equal(menu.hasAttribute('style'), false);
const other = {{
  classList: {{ contains: () => false }},
  removeAttribute: () => {{ throw new Error('touched'); }},
}};
onToggle({{ target: other, newState: 'closed' }});
const inside = fakeMenu();
const card = {{
  classList: {{ contains: () => false }},
  querySelectorAll: (sel) => (sel === '.sys-pop[style]' ? [inside] : []),
}};
onBeforeSwap({{ detail: {{ target: card }} }});
assert.equal(inside.hasAttribute('style'), false);
onBeforeSwap({{ detail: {{}} }});
resetPopover(null);
console.log('ok');
"""
    assert run_node(script).strip() == "ok"
