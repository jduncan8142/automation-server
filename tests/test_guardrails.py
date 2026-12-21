"""Repository guardrails (architecture §4.2, §9.7, §11.6, §12 "Guardrails", §14; plan §4 Definition of done).

Static checks over ``src/`` and ``deploy/``, plus checks that render real pages:

- nothing is loaded from another host at runtime: no URL with another host in any Python string, CSS,
  JS or markup under ``src/`` (``xmlns`` namespace URIs, loopback, mDNS/documentation placeholder hosts,
  hosts filled in from configuration, comments and docstrings are fine); no FastHTML helpers that pull
  CDN scripts or emit inline code; ``FastHTML(default_hdrs=False)``;
- no ``from fasthtml.common import *`` outside ``web/``;
- every FastHTML route is registered with an explicit path and ``name=`` (and nothing else is);
- FT components never emit ``style=`` attributes, inline event handlers (``on*``, ``hx-on*``) or inline
  ``<script>``/``<style>`` bodies, whatever spelling fastcore accepts for the keyword (``_style``,
  ``onClick``, ``**{"hx-on:click": ...}``); JS never writes the ``style`` attribute;
- rendered pages (every GET page, anonymous, admin and operator; login/pair error re-renders; hostile
  labels) carry exactly the §9.7 CSP and contain no inline script bodies (``<script
  type="application/json">`` data blocks excepted, which must be inert JSON), no ``style=``, no inline
  handlers and no external resources;
- deployment files keep their contract (systemd sandboxing, strict shell scripts, kiosk flags, CI smoke).
"""

from __future__ import annotations

import ast
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
from base64 import b64encode
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

import itsdangerous
import pytest
from fastapi.testclient import TestClient
from fasthtml.components import attrmap_x
from starlette.routing import Mount

from automation_server.app import create_app
from automation_server.services import Services
from automation_server.settings import Settings

REPO = Path(__file__).resolve().parents[1]
PKG = REPO / "src" / "automation_server"
WEB = PKG / "web"
STATIC = PKG / "static"
DEPLOY = REPO / "deploy"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"

XMLNS_URI = re.compile(r"https?://www\.w3\.org/(?:2000/svg|1999/xlink|1999/xhtml|XML/1998/namespace)\b")
ANY_URL = re.compile(r"(?:https?|wss?)://[^\s'\"<>)]+", re.IGNORECASE)
PROTOCOL_RELATIVE_REF = re.compile(
    r"""(?:\b(?:src|href|action|poster|srcset)\s*=\s*|url\(\s*|@import\s+|\bfrom\s+|\bimport\s*\(\s*)["']?//\w""",
    re.IGNORECASE,
)
SCHEME_URL = re.compile(r"(?<![\w.+-])(?:https?|wss?)://([^\s/?#'\"<>)\\]*)", re.IGNORECASE)
"""A URL with a scheme inside any text; group 1 is the authority (``user@host:port``), possibly empty."""
BARE_PROTOCOL_RELATIVE = re.compile(
    r"^\s*//(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d+)?(?:[/?#]\S*)?\s*$|^\s*//\d{1,3}(?:\.\d{1,3}){3}\b"
)
"""A whole string that is a protocol-relative URL (``//cdn.example.net/x.js``)."""
PLACEHOLDER_HOST = re.compile(
    r"^(?:localhost|.+\.localhost|.+\.local|.+\.example|example\.(?:com|org|net)|.+\.example\.(?:com|org|net)|"
    r".+\.invalid|.+\.test|www\.w3\.org)$"
)
"""Hosts that can never be another organisation's server: loopback names, mDNS (``control.local``),
RFC 2606/6761 documentation names and the W3C namespace host."""
DOCUMENTATION_NETS = tuple(
    ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)
ALLOWED_URLS: dict[tuple[str, str], str] = {}
"""``(file, url)`` → why that URL with a real host may appear in a Python string under ``src/``. Empty
is the goal; an entry must name a string that still exists."""
MARKUP_EXTERNAL_REF = re.compile(
    r"""(?:\b(?:src|href|action|poster|srcset|formaction)\s*=\s*["']?|url\(\s*["']?|@import\s+["']?)"""
    r"""(?:https?:)?//""",
    re.IGNORECASE,
)
CDN_HOSTS = re.compile(
    r"\b(?:cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com|fonts\.googleapis\.com|fonts\.gstatic\.com|"
    r"code\.jquery\.com|cdn\.tailwindcss\.com|esm\.sh|cdn\.skypack\.dev|ajax\.googleapis\.com|"
    r"stackpath\.bootstrapcdn\.com|use\.fontawesome\.com|kit\.fontawesome\.com|ga\.jspm\.io)\b",
    re.IGNORECASE,
)
URL_KWARGS = frozenset({"src", "href", "action", "formaction", "poster", "srcset", "data", "background"})
LINK_COMPONENTS = frozenset({"A", "AX"})  # a navigation link is not a resource the page loads
FORBIDDEN_FASTHTML = frozenset({
    # pull scripts/styles from a CDN
    "fast_app", "def_hdrs", "htmxsrc", "fhjsscr", "surrsrc", "scopesrc", "npmcdn", "marked_imp", "jsd",
    "MarkdownJS", "KatexMarkdownJS", "HighlightJS", "SortableJS", "MermaidJS", "YouTubeEmbed",
    "picocss", "picolink", "picocondcss", "picocondlink",
    # emit inline <script>/<style> bodies (blocked by the CSP)
    "light_media", "dark_media", "Surreal", "On", "Prev", "Now", "AnyNow", "run_js", "HtmxOn", "ScriptX",
    "StyleX", "setup_toasts", "Titled",
})  # fmt: skip
ROUTE_DECORATOR_ATTRS = frozenset(
    {"get", "post", "put", "delete", "patch", "head", "options", "trace", "route"}
)
FT_FACTORIES = frozenset({"ft", "ft_hx", "ft_html", "FT"})  # ft_hx("script", ...) builds any tag
INLINE_CODE_TAG = re.compile(r"<(?:script|style)\b", re.IGNORECASE)
HTMX_INLINE_HANDLER = re.compile(r"^(?:data-)?hx-on")  # hx-on:click, hx-on--click, data-hx-on-click
_DOM_EVENT_NAMES = """
    abort afterprint animationcancel animationend animationiteration animationstart auxclick beforecopy
    beforecut beforeinput beforematch beforepaste beforeprint beforetoggle beforeunload blur cancel
    canplay canplaythrough change click close contextlost contextmenu contextrestored copy cuechange cut
    dblclick drag dragend dragenter dragexit dragleave dragover dragstart drop durationchange emptied
    ended error focus focusin focusout formdata fullscreenchange fullscreenerror gotpointercapture
    hashchange input invalid keydown keypress keyup languagechange load loadeddata loadedmetadata
    loadend loadstart lostpointercapture message messageerror mousedown mouseenter mouseleave mousemove
    mouseout mouseover mouseup mousewheel offline online pagehide pagereveal pageshow pageswap paste
    pause play playing pointercancel pointerdown pointerenter pointerleave pointermove pointerout
    pointerover pointerrawupdate pointerup popstate progress ratechange rejectionhandled reset resize
    scroll scrollend search securitypolicyviolation seeked seeking select selectionchange selectstart
    show slotchange stalled storage submit suspend timeupdate toggle touchcancel touchend touchmove
    touchstart transitioncancel transitionend transitionrun transitionstart unhandledrejection unload
    visibilitychange volumechange waiting webkitanimationend webkitanimationiteration
    webkitanimationstart webkittransitionend wheel
"""
DOM_EVENTS = frozenset(_DOM_EVENT_NAMES.split())
"""HTML event handler content attributes are ``on`` + one of these (WHATWG §8.1.8.2 and friends). A
keyword such as ``online=`` or ``once=`` on a Python component is not one."""
EXPECTED_CSP: dict[str, tuple[str, ...]] = {
    "default-src": ("'self'",), "script-src": ("'self'",), "style-src": ("'self'",),
    "connect-src": ("'self'",), "img-src": ("'self'", "data:"), "font-src": ("'self'",),
    "frame-ancestors": ("'none'",), "base-uri": ("'self'",), "form-action": ("'self'",),
}  # fmt: skip
"""Architecture §9.7, exactly (directive order and whitespace aside)."""


# =========================================================================== helpers
def py_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def rel(path: Path) -> str:
    return path.relative_to(REPO).as_posix()


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def docstring_nodes(tree: ast.Module) -> set[int]:
    """``id()`` of every documentation string: module/class/function docstrings and any other bare
    string statement (attribute docstrings such as ``X = 1`` followed by ``\"\"\"What X is.\"\"\"``)."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


def code_strings(tree: ast.Module) -> Iterator[ast.Constant]:
    """String constants that are not documentation (f-string literal parts included)."""
    skip = docstring_nodes(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node


def callee(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def module_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "..."`` / ``NAME: Final = f"{OTHER}/x"`` string constants, resolved in order."""
    consts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target, value = node.target.id, node.value
        else:
            continue
        resolved = resolve_str(value, consts)
        if resolved is not None:
            consts[target] = resolved
    return consts


def resolve_str(node: ast.AST | None, consts: dict[str, str] | None = None) -> str | None:
    """The string value of a literal, a module constant, an f-string or a ``+`` of those; else None."""
    consts = consts or {}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.FormattedValue):
                if value.conversion != -1 or value.format_spec is not None:
                    return None
                value = value.value
            part = resolve_str(value, consts)
            if part is None:
                return None
            parts.append(part)
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = resolve_str(node.left, consts), resolve_str(node.right, consts)
        return None if left is None or right is None else left + right
    return None


def const_str(node: ast.AST | None) -> str | None:
    """A literal string, or the literal head of an f-string (enough to see a leading ``https://``)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        head = node.values[0]
        if isinstance(head, ast.Constant) and isinstance(head.value, str):
            return head.value
    return None


def strip_c_comments(text: str) -> str:
    """Drop ``/* ... */`` blocks and ``//`` line comments (not the ``//`` of ``http://``)."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    return re.sub(r"(?<![:\w\"'\\/])//.*$", "", text, flags=re.MULTILINE)


def strip_xml_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)


def external_urls(text: str) -> list[str]:
    without_ns = XMLNS_URI.sub("", text)
    found = ANY_URL.findall(without_ns)
    found += [m.group(0) for m in PROTOCOL_RELATIVE_REF.finditer(without_ns)]
    return found


def url_host(authority: str) -> str:
    """``user@[::1]:8000`` → ``::1``; ``Control.Local:8000`` → ``control.local``."""
    host = authority.rsplit("@", 1)[-1]
    if host.startswith("["):
        return host[1:].split("]", 1)[0].lower()
    return host.split(":", 1)[0].lower()


def host_is_harmless(host: str) -> bool:
    """True for a host that cannot be another machine on the internet, or that is filled in at runtime
    (empty: the URL is assembled from configuration, e.g. ``f"ws://{device.host}"``; ``%s``/``{host}``)."""
    if not host or host[0] in "%{":
        return True
    if PLACEHOLDER_HOST.match(host):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or any(address in net for net in DOCUMENTATION_NETS)


def python_url_problems(tree: ast.Module, where: str) -> list[str]:
    """Every non-documentation string in ``tree`` that names another host, plus URL keywords of FT calls
    (``Script(src=...)``, ``Link(href=...)``) that resolve to one through a module constant."""
    problems = []
    for node in code_strings(tree):
        text = node.value
        hits = [m.group(0) for m in SCHEME_URL.finditer(text) if not host_is_harmless(url_host(m.group(1)))]
        hits = [url for url in hits if (where, url) not in ALLOWED_URLS]
        if BARE_PROTOCOL_RELATIVE.match(text):
            hits.append(text.strip())
        if MARKUP_EXTERNAL_REF.search(text) or CDN_HOSTS.search(text):
            hits.append(text.strip()[:100])
        problems += [f"{where}:{node.lineno}: {url!r}" for url in dict.fromkeys(hits)]
    consts = module_constants(tree)
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        for kw in call.keywords:
            if kw.arg not in URL_KWARGS or (kw.arg == "href" and callee(call) in LINK_COMPONENTS):
                continue
            value = resolve_str(kw.value, consts) or const_str(kw.value)
            if value is not None and re.match(r"(?:(?:https?|wss?):)?//\S", value.strip(), re.IGNORECASE):
                problems.append(f"{where}:{call.lineno}: {callee(call)}({kw.arg}={value!r})")
    return problems


# =========================================================================== no external URLs
def test_no_external_urls_in_shipped_assets() -> None:
    """CSS, JS, SVG and HTML under ``src/`` (vendored htmx included) reference nothing off-host."""
    problems = []
    for path in sorted(PKG.rglob("*")):
        suffix = path.suffix.lower()
        if not path.is_file() or suffix not in {".css", ".js", ".mjs", ".svg", ".html", ".htm"}:
            continue
        text = path.read_text(encoding="utf-8")
        text = strip_xml_comments(text) if suffix in {".svg", ".html", ".htm"} else strip_c_comments(text)
        problems += [f"{rel(path)}: {url}" for url in external_urls(text)]
    assert not problems, "external URLs in shipped assets:\n  " + "\n  ".join(problems)


def test_no_external_resources_in_python_code() -> None:
    """No Python string under ``src/`` names another host: not in markup, not in a module constant that
    is later passed to ``Script(src=...)``, not for ``urllib``/``httpx`` calls (architecture §9.7, §12)."""
    problems = []
    for path in py_files(PKG):
        problems += python_url_problems(parse(path), rel(path))
    assert not problems, "runtime references to other hosts:\n  " + "\n  ".join(problems)


def test_allowed_urls_are_not_stale() -> None:
    for (path, url), reason in ALLOWED_URLS.items():
        assert reason, (path, url)
        assert url in (REPO / path).read_text(encoding="utf-8"), f"stale ALLOWED_URLS entry: {path} {url}"


def test_no_fasthtml_cdn_helpers_and_no_default_headers() -> None:
    problems = []
    for path in py_files(PKG):
        tree = parse(path)
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = node.asname or node.name
            if name in FORBIDDEN_FASTHTML:
                problems.append(f"{rel(path)}:{getattr(node, 'lineno', '?')}: uses {name}")
            if isinstance(node, ast.Call) and callee(node) == "FastHTML":
                flags = {kw.arg: kw.value for kw in node.keywords}
                hdrs = flags.get("default_hdrs")
                if not (isinstance(hdrs, ast.Constant) and hdrs.value is False):
                    problems.append(f"{rel(path)}:{node.lineno}: FastHTML(...) without default_hdrs=False")
    assert not problems, "\n".join(problems)


def test_url_scanners_catch_what_they_should() -> None:
    assert external_urls('<script src="https://cdn.example/x.js">') == ["https://cdn.example/x.js"]
    assert external_urls("@import url(//fonts.example/a.css);")
    assert external_urls("new WebSocket('wss://telemetry.example.net/live')")
    assert external_urls("const u = (secure ? 'wss:' : 'ws:') + '//' + location.host;") == []
    assert external_urls('<svg xmlns="http://www.w3.org/2000/svg"></svg>') == []
    assert strip_c_comments("a(); // see https://example.org\nb('http://x.example');") == (
        "a(); \nb('http://x.example');"
    )
    assert MARKUP_EXTERNAL_REF.search('<link href="https://x.example/a.css">')
    assert CDN_HOSTS.search("https://cdn.jsdelivr.net/npm/htmx.org")


@pytest.mark.parametrize(
    "snippet",
    [
        'CDN = "https://cdn.example.net/htmx.min.js"\nScript(src=CDN)',
        'STYLE_URL = "https://evil.example.com/app.css"\nLink(rel="stylesheet", href=STYLE_URL)',
        'urllib.request.urlopen("https://telemetry.example.com.evil.net/ping")',
        'httpx.get("http://203.0.114.9/data.json")',
        'connect("wss://live.example-cdn.io/socket")',
        'ASSET = "//cdn.example.net/app.js"',
        'BASE = "https://static.vendor.io"\nScript(src=BASE + "/app.js")',
        "Div(NotStr('<img src=\"https://x.vendor.io/a.png\">'))",
        'HOST = "https://fonts.googleapis.com"',
    ],
)
def test_python_url_scan_flags_external_hosts(snippet: str) -> None:
    assert python_url_problems(ast.parse(snippet), "probe.py"), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "raise ValueError(f\"{origin!r} is not an origin like 'http://control.local:8000'\")",
        'log.info("First-run setup: open http://%s:%d/setup", host, port)',
        'url = f"ws://{device.host}:{device.port}/qlcplusWS"',
        'SCHEME = "ws://"',
        'NS = "http://www.w3.org/2000/svg"',
        'probe = "http://127.0.0.1:8000/healthz"',
        'example = "http://192.0.2.10:8000"',
        'X = 1\n"""Documentation may say https://github.com/org/repo."""',
        'Script(src="/static/js/panel.js")',
        'A("Docs", href="https://example.org/help")',
        'comment = "a // b"',
    ],
)
def test_python_url_scan_spares_local_and_documentation_strings(snippet: str) -> None:
    assert python_url_problems(ast.parse(snippet), "probe.py") == [], snippet


# =========================================================================== imports
def test_no_fasthtml_star_import_outside_web() -> None:
    star = re.compile(r"^\s*from\s+fasthtml(?:\.\w+)*\s+import\s+\(?\s*\*", re.MULTILINE)
    offenders = [
        rel(p) for p in py_files(PKG) if "web" not in p.relative_to(PKG).parts and star.search(p.read_text())
    ]
    assert not offenders, offenders


# =========================================================================== FastHTML routes
@dataclass
class RouteScan:
    names: dict[str, str] = field(default_factory=dict)  # route name -> "file:line"
    problems: list[str] = field(default_factory=list)


def fasthtml_router_names(tree: ast.Module) -> set[str]:
    """Names bound to a FastHTML router or app (``UIRouter()``, ``APIRouter()``, ``FastHTML()``)."""
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("fasthtml"):
            imported |= {alias.asname or alias.name for alias in node.names}
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(node.value, ast.Call):
            func = node.value.func
            if isinstance(func, ast.Name) and func.id in imported:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names |= {t.id for t in targets if isinstance(t, ast.Name)}
    return names


def scan_route_tree(tree: ast.Module, where: str, scan: RouteScan) -> None:
    """Route decorators in one module: on a router bound here (``router = UIRouter()``), or on any other
    callable when the decorator's first argument is a path (``@router("/x", ...)`` with ``router`` a
    parameter of a ``register(router)`` helper, or imported from another module)."""
    routers = fasthtml_router_names(tree)
    consts = module_constants(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for deco in node.decorator_list:
            at = f"{where}:{deco.lineno}"
            target = deco.func if isinstance(deco, ast.Call) else deco
            base = target.value if isinstance(target, ast.Attribute) else target
            if not isinstance(base, ast.Name):
                continue
            if isinstance(target, ast.Attribute) and target.attr not in ROUTE_DECORATOR_ATTRS:
                continue
            kwargs: dict[str | None, ast.expr] = {}
            path_node: ast.expr | None = None
            if isinstance(deco, ast.Call):
                kwargs = {kw.arg: kw.value for kw in deco.keywords}
                path_node = deco.args[0] if deco.args else kwargs.get("path")
            route_path = resolve_str(path_node, consts)
            known_router = base.id in routers
            if not known_router and not (route_path or "").startswith("/"):
                continue  # not a route decorator (or one we cannot recognise)
            if not isinstance(deco, ast.Call):
                scan.problems.append(f"{at}: bare @{base.id} (path and name would be inferred)")
                continue
            if route_path is None or not route_path.startswith("/"):
                scan.problems.append(f"{at}: {node.name} has no explicit path (a literal or module constant)")
            name = resolve_str(kwargs.get("name"), consts)
            if not name:
                scan.problems.append(f"{at}: {node.name} has no explicit name=")
                continue
            if name in scan.names:
                scan.problems.append(f"{at}: duplicate route name {name!r} (also {scan.names[name]})")
            scan.names[name] = at


def scan_routes() -> RouteScan:
    scan = RouteScan()
    for path in py_files(WEB):
        scan_route_tree(parse(path), rel(path), scan)
    return scan


def test_every_fasthtml_route_has_an_explicit_path_and_name() -> None:
    scan = scan_routes()
    assert not scan.problems, "\n".join(scan.problems)
    assert len(scan.names) >= 20, sorted(scan.names)


def test_route_scan_recognises_helpers_and_constants() -> None:
    source = """
from fasthtml.common import APIRouter
from typing import Final
router = APIRouter()
PAGE: Final = "/admin/things"

@router(PAGE, methods=["get"], name="things")
def things(req): ...

@router(f"{PAGE}/{{thing_id}}", methods=["get"], name="thing")
def thing(req, thing_id: str): ...

def register(rt):
    @rt("/admin/things/{thing_id}/pair", methods=["post"], name="thing_pair")
    def pair(req, thing_id: str): ...

    @rt.post("/admin/things/unnamed")
    def unnamed(req): ...

@router
def bare(req): ...

@functools.cache
def not_a_route(): ...
"""
    scan = RouteScan()
    scan_route_tree(ast.parse(source), "probe.py", scan)
    assert set(scan.names) == {"things", "thing", "thing_pair"}
    assert any("unnamed has no explicit name=" in p for p in scan.problems), scan.problems
    assert any("bare @router" in p for p in scan.problems), scan.problems
    assert len(scan.problems) == 2, scan.problems


def test_registered_ui_routes_are_exactly_the_explicitly_named_ones(settings: Settings) -> None:
    """Every route in the mounted UI comes from an explicitly named decorator, and every explicitly
    named route is registered (a page module missing from ``web.app`` would otherwise go unnoticed)."""
    app = create_app(settings)
    mount = app.routes[-1]
    assert isinstance(mount, Mount) and mount.path == ""
    runtime = {route.name for route in mount.app.routes}  # type: ignore[attr-defined]
    declared = set(scan_routes().names)
    assert runtime - declared == set(), "routes registered without an explicit name (or not recognised)"
    assert declared - runtime == set(), "named routes that are never registered"


# =========================================================================== inline styles / scripts
def attribute_name(keyword: str) -> str:
    """The attribute fastcore renders for an FT keyword or ``**{...}`` key (``_style`` → ``style``,
    ``onClick`` → ``onclick``, ``hx_on__click`` → ``hx-on--click``): fastcore's own mapping, lower-cased."""
    return attrmap_x(keyword).lower()


def forbidden_attribute(keyword: str) -> str | None:
    """Why an FT keyword is not allowed (CSP: no inline styles or inline code), or None."""
    name = attribute_name(keyword)
    if name == "style":
        return "style attribute"
    if name.startswith("on") and name[2:] in DOM_EVENTS:
        return "inline event handler"
    if HTMX_INLINE_HANDLER.match(name):
        return "htmx inline handler (hx-on)"
    return None


def dict_literals(tree: ast.Module) -> dict[str, list[ast.Dict]]:
    """Every ``name = {...}`` in the module (any scope), for ``Div(**name)``."""
    found: dict[str, list[ast.Dict]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(node.value, ast.Dict):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(node.value)
    return found


def ft_problems(tree: ast.Module, where: str) -> list[str]:
    """``style=``/inline handlers/inline bodies that FT calls in one module would render."""
    inline_style = re.compile(r"<[a-zA-Z][^<>]*\sstyle\s*=", re.IGNORECASE)
    problems = []
    for node in code_strings(tree):
        if inline_style.search(node.value):
            problems.append(f"{where}:{node.lineno}: style= in markup {node.value.strip()[:80]!r}")
        if INLINE_CODE_TAG.search(node.value):
            problems.append(
                f"{where}:{node.lineno}: <script>/<style> in a string {node.value.strip()[:70]!r}"
            )
    dicts = dict_literals(tree)

    def check_keys(keys: list[ast.expr | None], at: str, how: str) -> None:
        for key in keys:
            text = const_str(key)
            reason = forbidden_attribute(text) if text else None
            if reason:
                problems.append(f"{at}: {how} key {text!r}: {reason}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            text = const_str(node.slice)
            reason = forbidden_attribute(text) if text else None
            if reason:
                problems.append(f"{where}:{node.lineno}: [{text!r}] = ...: {reason}")
        if not isinstance(node, ast.Call):
            continue
        at, name = f"{where}:{node.lineno}", callee(node)
        kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        for kw in node.keywords:
            if kw.arg:
                reason = forbidden_attribute(kw.arg)
                if reason:
                    problems.append(f"{at}: {name}({kw.arg}=...): {reason}")
            elif isinstance(kw.value, ast.Dict):
                check_keys(kw.value.keys, at, f"{name}(**{{...}})")
            elif isinstance(kw.value, ast.Name):
                for literal in dicts.get(kw.value.id, []):
                    check_keys(literal.keys, at, f"{name}(**{kw.value.id})")
        data_block = const_str(kwargs.get("type")) == "application/json"
        has_body = bool(node.args) or "code" in kwargs
        if name in {"Script", "Style"} and has_body and not (name == "Script" and data_block):
            problems.append(f"{at}: {name}(...) with an inline body (only JSON data blocks)")
        if name in FT_FACTORIES and node.args:
            tag = (const_str(node.args[0]) or "").lower()
            if tag in {"script", "style"} and len(node.args) > 1 and not data_block:
                problems.append(f"{at}: {name}({tag!r}, ...) with an inline body")
    return problems


def test_ft_components_never_emit_style_attributes_or_inline_code() -> None:
    problems = []
    for path in py_files(WEB):
        problems += ft_problems(parse(path), rel(path))
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    "snippet",
    [
        'Div("x", style="color:red")',
        'Div("x", _style="color:red")',
        'Div("x", onClick="alert(1)")',
        'Div("x", _onclick="alert(1)")',
        'Div(**{"STYLE": "color:red"})',
        'Div(**{"hx-on:click": "alert(1)"})',
        'Button("x", hx_on__click="alert(1)")',
        'Button("x", hx_on_click="alert(1)")',
        'Div(**{"data-hx-on:click": "alert(1)"})',
        'attrs = {"style": "color:red"}\nDiv("x", **attrs)',
        'def f():\n    attrs = {}\n    attrs["onclick"] = "alert(1)"\n    return Div(**attrs)',
        'Script(code="alert(1)")',
        'Script("alert(1)")',
        'Style("p{color:red}")',
        'ft_hx("script", NotStr("alert(1)"))',
        'NotStr("<script>alert(1)</script>")',
        "NotStr('<p style=\"color:red\">x</p>')",
    ],
)
def test_ft_scan_flags_inline_styles_and_code(snippet: str) -> None:
    assert ft_problems(ast.parse(snippet), "probe.py"), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "KiosksCard(slug=s, online=online_tokens)",
        'Div("x", once=True, cls="card", hx_post="/admin/x", hx_target="#y", aria_label="z")',
        'Script(src="/static/js/panel.js", type="module")',
        'Script(NotStr(json_data(model)), type="application/json", id="panel-model")',
        'Input(name="q", data_on="x", on="1")',
        'X = 1\n"""<script> blocks are never emitted (documentation)."""',
    ],
)
def test_ft_scan_spares_ordinary_components(snippet: str) -> None:
    assert ft_problems(ast.parse(snippet), "probe.py") == [], snippet


def test_js_never_writes_the_style_attribute() -> None:
    """``element.style.prop = …`` and ``style.setProperty`` are CSP-safe; these are not (§9.7)."""
    banned = re.compile(
        r"""setAttribute\(\s*['"]style['"]|\.cssText\s*=|<[a-zA-Z][^<>]*\sstyle\s*=|\.innerHTML\s*=[^;]*\sstyle=""",
        re.IGNORECASE,
    )
    problems = []
    for path in sorted(STATIC.rglob("*.js")):
        if "vendor" in path.relative_to(STATIC).parts:
            continue
        text = strip_c_comments(path.read_text(encoding="utf-8"))
        for number, line in enumerate(text.splitlines(), start=1):
            if banned.search(line):
                problems.append(f"{rel(path)}:{number}: {line.strip()[:100]}")
    assert not problems, "\n".join(problems)


# =========================================================================== rendered pages
class CspAudit(HTMLParser):
    """Collects CSP problems in one HTML document or fragment."""

    RESOURCE_ATTRS = frozenset(
        {"src", "href", "action", "formaction", "poster", "srcset", "data", "xlink:href"}
    )
    JS_VALUE_ATTRS = frozenset({"hx-vals", "data-hx-vals", "hx-headers", "data-hx-headers"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []
        self._script: dict[str, str | None] | None = None
        self._script_body: list[str] = []
        self._in_style = False
        self.scripts = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        for name, value in attrs:
            lname = name.lower()
            if lname == "style":
                self.problems.append(f"<{tag} style=...>")
            elif lname.startswith("on"):
                self.problems.append(f"<{tag} {name}=...> inline event handler")
            elif HTMX_INLINE_HANDLER.match(lname):
                self.problems.append(f"<{tag} {name}=...> htmx inline handler")
            elif lname in self.JS_VALUE_ATTRS and re.match(r"\s*(?:js|javascript):", value or "", re.I):
                self.problems.append(f"<{tag} {name}={value!r}> evaluates JavaScript")
            elif lname in self.RESOURCE_ATTRS and value:
                v = value.strip().lower()
                if v.startswith("javascript:"):
                    self.problems.append(f"<{tag} {name}={value!r}>")
                elif re.match(r"(?:(?:https?|wss?):)?//", v) and not (tag == "a" and lname == "href"):
                    self.problems.append(f"<{tag} {name}={value!r}> loads from another host")
                elif v.startswith("data:") and tag != "img":
                    self.problems.append(f"<{tag} {name}=data:...> (only images may use data: URLs)")
        if tag == "script":
            self.scripts += 1
            self._script = values
            self._script_body = []
        elif tag == "style":
            self._in_style = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag == "script":
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script_body.append(data)
        elif self._in_style and data.strip():
            self.problems.append("inline <style> body")

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._in_style = False
        if tag != "script" or self._script is None:
            return
        attrs, raw = self._script, "".join(self._script_body)
        body = raw.strip()
        self._script = None
        if attrs.get("type") == "application/json":
            if attrs.get("src"):
                self.problems.append("<script type=application/json src=...>")
            if "</" in raw or "<!--" in raw:
                self.problems.append(f"JSON data block contains '</' or '<!--': {body[:60]!r}")
            try:
                json.loads(body)
            except ValueError:
                self.problems.append(f"JSON data block is not JSON: {body[:60]!r}")
            return
        src = (attrs.get("src") or "").strip()
        if body:
            self.problems.append(f"inline <script> body: {body[:60]!r}")
        elif not src:
            self.problems.append("<script> with neither src nor body")
        elif not src.startswith("/static/") and not re.match(r"(?:https?:)?//", src, re.IGNORECASE):
            self.problems.append(f"<script src={src!r}> is not a /static/ asset")


def audit_page(html: str) -> list[str]:
    parser = CspAudit()
    parser.feed(html)
    parser.close()
    return parser.problems


def parse_csp(header: str) -> dict[str, tuple[str, ...]]:
    policy: dict[str, tuple[str, ...]] = {}
    for directive in header.split(";"):
        parts = directive.split()
        if parts:
            policy[parts[0].lower()] = tuple(parts[1:])
    return policy


def csp_problems(header: str) -> list[str]:
    policy = parse_csp(header)
    if policy == EXPECTED_CSP:
        return []
    diff = {
        key: (policy.get(key), EXPECTED_CSP.get(key))
        for key in policy.keys() | EXPECTED_CSP.keys()
        if policy.get(key) != EXPECTED_CSP.get(key)
    }
    return [f"Content-Security-Policy differs from §9.7 (got, expected): {diff}"]


def test_csp_audit_flags_violations() -> None:
    bad = (
        '<div style="color:red" onclick="x()"></div><script>alert(1)</script>'
        '<script src="https://cdn.example/x.js"></script><style>p{}</style><img src="//x.example/a.png">'
        '<button hx-on:click="x()" data-hx-on-click="y()" hx-vals="js:{a: x()}"></button>'
        '<script type="application/json">{"label": "</b><!--"}</script>'
        '<script type="application/json">{not json}</script>'
    )
    assert len(audit_page(bad)) == 11, audit_page(bad)
    good = (
        '<html><head><script type="module" src="/static/js/theme.js"></script>'
        '<script type="application/json" id="model">{"a": 1, "label": "\\u003c/b\\u003e"}</script></head>'
        '<body><svg xmlns="http://www.w3.org/2000/svg"><use href="/static/icons/sprite.svg#sun"></use></svg>'
        '<a href="https://example.org/help">help</a><img src="data:image/png;base64,AA==">'
        '<button hx-post="/x" hx-vals=\'{"a": 1}\'></button></body></html>'
    )
    assert audit_page(good) == []


def test_csp_comparison_is_exact() -> None:
    exact = "; ".join(f"{k} {' '.join(v)}" for k, v in EXPECTED_CSP.items())
    assert csp_problems(exact) == []
    assert csp_problems(exact.replace("script-src 'self'", "script-src 'self' https:"))
    assert csp_problems(exact.replace("script-src 'self'", "script-src 'self' 'unsafe-eval'"))
    assert csp_problems(exact.replace("; frame-ancestors 'none'", ""))
    assert csp_problems(exact + "; object-src *")
    assert csp_problems("")


def _svc(client: TestClient) -> Services:
    return client.app_state["services"]


def _sign_in(client: TestClient, role: str = "admin") -> int:
    """A real user and server-side session, presented as the signed ``as_session`` cookie."""
    svc = _svc(client)
    user = svc.repo.get_user_by_username(f"guardrails-{role}") or svc.repo.create_user(
        f"guardrails-{role}", role=role, pw_hash="!unusable"
    )
    sid = svc.auth.sessions.create(user.id)
    signer = itsdangerous.TimestampSigner(str(svc.secrets.session_key))
    client.cookies.set("as_session", signer.sign(b64encode(json.dumps({"sid": sid}).encode())).decode())
    return int(user.id)


def _a_schedule(svc: Services) -> str:
    """A schedule on the first scene group's first look (created on first use), so the schedules
    page and its edit dialog render a real row."""
    from datetime import time

    from automation_server.core.model import ControlKind
    from automation_server.db.repo import ScheduleFields

    existing = svc.repo.list_schedules()
    if existing:
        return str(existing[0].id)
    control = next(c for c in svc.repo.list_controls() if c.kind is ControlKind.SCENE_GROUP)
    fields = ScheduleFields(
        name=control.label, enabled=True, control_id=control.id, value=control.options[0].key,
        repeat="weekly", at_time=time(9, 0), days=frozenset({6}),
    )  # fmt: skip
    created = svc.repo.create_schedule(fields)
    if svc.scheduler is not None:
        svc.scheduler._schedules = svc.repo.list_schedules()
    return str(created.id)


PATH_VALUES: dict[str, Callable[[Services, int], str | None]] = {
    "slug": lambda svc, _: next((p.slug for p in svc.repo.list_panels()), None),
    "control_id": lambda svc, _: next((c.id for c in svc.repo.list_controls()), None),
    "device_id": lambda svc, _: next((d.id for d in svc.repo.list_devices()), None),
    "user_id": lambda _, user_id: str(user_id),
    "card": lambda *_: "sessions",
    "schedule_id": lambda svc, _: _a_schedule(svc),
}
"""How the page audit fills each path parameter of a GET route (from the demo seed). A new GET route
with another parameter fails :func:`test_rendered_pages_are_csp_safe` until it is listed here."""
SKIPPED_GET_PATHS = re.compile(r"download|backup|export|stream|events")  # files and streams, not pages


def _get_paths(client: TestClient, user_id: int) -> list[str]:
    """Every GET route of the UI with its path parameters filled in (:data:`PATH_VALUES`)."""
    svc = _svc(client)
    mount = client.app.routes[-1]  # type: ignore[attr-defined]
    paths, unknown = [], []
    for route in mount.app.routes:
        if "GET" not in (getattr(route, "methods", None) or set()) or SKIPPED_GET_PATHS.search(route.path):
            continue
        path = route.path
        for match in re.finditer(r"\{(\w+)(?::[^}]*)?\}", route.path):
            fill = PATH_VALUES.get(match.group(1))
            value = fill(svc, user_id) if fill else None
            if value is None:
                unknown.append(f"{route.path} ({match.group(1)})")
                break
            path = path.replace(match.group(0), value)
        else:
            paths.append(path)
    assert not unknown, f"GET routes with a parameter the page audit cannot fill (see PATH_VALUES): {unknown}"
    return sorted(set(paths))


ANONYMOUS_PAGES = ("/login", "/setup", "/pair", "/panel/main")
ADMIN_PAGES = ("/admin", "/styleguide")


def _open_panels(client: TestClient) -> None:
    svc = _svc(client)
    svc.repo.set_setting("panel.auth_mode", "open")  # the kiosk page renders without pairing
    svc.auth.apply_settings(svc.repo.get_settings())


class PageAudit:
    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.checked: dict[str, int] = {}
        self.problems: list[str] = []

    def check(self, response: object, label: str) -> None:
        kind = response.headers.get("content-type", "")  # type: ignore[attr-defined]
        if not kind.startswith("text/html"):
            return
        csp = response.headers.get("content-security-policy", "")  # type: ignore[attr-defined]
        self.problems += [f"{label}: {p}" for p in csp_problems(csp)]
        self.problems += [f"{label}: {p}" for p in audit_page(response.text)]  # type: ignore[attr-defined]

    def visit(self, path: str, who: str) -> None:
        response = self.client.get(path, follow_redirects=False)
        if response.status_code != 200:
            return
        if not response.headers.get("content-type", "").startswith("text/html"):
            return
        self.check(response, f"{who} GET {path}")
        self.checked[path] = self.checked.get(path, 0) + 1


def test_rendered_pages_are_csp_safe(client: TestClient) -> None:
    """Every GET page (anonymous, admin, operator), the 404 page, and the error re-renders of the two
    public forms carry exactly the §9.7 CSP and nothing it would block."""
    _open_panels(client)
    audit = PageAudit(client)
    for path in _get_paths(client, user_id=0):  # first without any account (so /setup is still open)
        audit.visit(path, "anonymous")
    origin = {"Origin": "http://testserver"}
    audit.check(
        client.post("/pair", data={"code": "000000"}, headers=origin), "anonymous POST /pair (wrong code)"
    )
    audit.check(
        client.post("/login", data={"username": "nobody", "password": "x" * 16}, headers=origin),
        "anonymous POST /login (bad credentials)",
    )
    for role in ("admin", "operator"):
        user_id = _sign_in(client, role)
        for path in _get_paths(client, user_id):
            audit.visit(path, role)

    assert not audit.problems, "CSP violations in rendered pages:\n  " + "\n  ".join(audit.problems)
    missing = [p for p in (*ANONYMOUS_PAGES, *ADMIN_PAGES) if p not in audit.checked]
    assert not missing, (
        f"expected these pages to render (200 text/html): {missing}; checked {sorted(audit.checked)}"
    )
    client.cookies.clear()
    not_found = client.get("/no/such/page")
    assert not_found.status_code == 404 and not audit_page(not_found.text)


HOSTILE = '</script><script>alert(1)</script><!--"\'&<b x="y">'
LABEL_LINE = re.compile(r'^(\s*(?:label|name|group|label_override)\s*=\s*)"[^"\n]*"', re.MULTILINE)


def test_hostile_labels_stay_inert(data_dir: Path, settings: Settings) -> None:
    """Every label, name and group in the seed set to markup: the panel and every admin page still
    render with no script body, no handler and inert JSON data blocks (a label must never break out)."""
    seed = data_dir / "seed.toml"
    text = LABEL_LINE.sub(lambda m: m.group(1) + json.dumps(HOSTILE), seed.read_text("utf-8"))
    seed.write_text(text, "utf-8")
    with TestClient(create_app(settings)) as client:
        svc = _svc(client)
        assert any(c.label == HOSTILE for c in svc.repo.list_controls()), "the hostile seed was not imported"
        _open_panels(client)
        audit = PageAudit(client)
        audit.visit("/panel/main", "anonymous")
        for role in ("admin", "operator"):
            user_id = _sign_in(client, role)
            for path in _get_paths(client, user_id):
                audit.visit(path, role)
        assert not audit.problems, "hostile labels broke out:\n  " + "\n  ".join(audit.problems)
        assert audit.checked


def test_advanced_page_renders_for_admins(client: TestClient) -> None:
    _sign_in(client)
    response = client.get("/panel/main/advanced", follow_redirects=False)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert audit_page(response.text) == []


# =========================================================================== deployment files
def unit_directives(path: Path) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        key, _, value = line.partition("=")
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def test_systemd_unit_keeps_the_deployment_contract() -> None:
    unit = unit_directives(DEPLOY / "systemd" / "automation-server.service")
    service, section = unit["Service"], unit["Unit"]
    expected = {
        "User": "automation", "Group": "automation", "StateDirectory": "automation-server",
        "StateDirectoryMode": "0700", "UMask": "0077", "Restart": "always", "RestartSec": "2",
        "NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes",
        "WorkingDirectory": "/opt/automation-server",
    }  # fmt: skip
    for key, value in expected.items():
        assert service.get(key, [None])[-1] == value, key
    assert section.get("StartLimitIntervalSec") == ["0"]
    assert "network-online.target" in section["After"][0] and "network-online.target" in section["Wants"][0]
    exec_start = service["ExecStart"]
    assert exec_start == ["/opt/automation-server/.venv/bin/automation-server serve"], exec_start
    assert "--workers" not in exec_start[0] and "--reload" not in exec_start[0]
    assert "AmbientCapabilities" not in service  # only as a commented-out opt-in for port 80
    assert unit["Install"]["WantedBy"] == ["multi-user.target"]


SHELL_SCRIPTS = (
    DEPLOY / "install.sh",
    DEPLOY / "bootstrap.sh",
    DEPLOY / "kiosk" / "install-kiosk.sh",
    DEPLOY / "kiosk" / "panel-kiosk.sh",
    DEPLOY / "bin" / "automation-server",
)


@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda p: rel(p))
def test_shell_scripts_are_strict_and_executable(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!"), "missing shebang"
    if script.suffix == ".sh":
        assert text.startswith("#!/usr/bin/env bash\n")
        assert re.search(r"^set -euo pipefail$", text, re.MULTILINE), "missing set -euo pipefail"
    assert script.stat().st_mode & stat.S_IXUSR, "not executable (git update-index --chmod=+x)"
    assert not re.search(r"^\s*[A-Z_]*(?:PASSWORD|SECRET|TOKEN|PIN)[A-Z_]*=\S", text, re.MULTILINE), (
        "deployment scripts never carry secrets"
    )


@pytest.mark.skipif(
    shutil.which("shellcheck") is None and not os.environ.get("CI"), reason="shellcheck is not installed"
)
def test_shell_scripts_pass_shellcheck() -> None:
    shellcheck = shutil.which("shellcheck")
    assert shellcheck is not None, "CI must run shellcheck (it is preinstalled on GitHub's ubuntu runners)"
    result = subprocess.run(  # noqa: S603 - fixed argv: shellcheck on files in this repo
        [shellcheck, "--severity=style", *map(str, SHELL_SCRIPTS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyze is not installed")
def test_systemd_unit_passes_systemd_analyze_verify(tmp_path: Path) -> None:
    """``systemd-analyze verify`` catches misspelt directives and bad values that the contract test above
    does not parse. The installed paths do not exist here, so the copy points them at stand-ins."""
    systemd_analyze, true = shutil.which("systemd-analyze"), shutil.which("true")
    assert systemd_analyze and true
    unit = (DEPLOY / "systemd" / "automation-server.service").read_text(encoding="utf-8")
    unit = re.sub(r"(?m)^ExecStart=.*$", f"ExecStart={true}", unit)
    unit = re.sub(r"(?m)^WorkingDirectory=.*$", f"WorkingDirectory={tmp_path}", unit)
    copy = tmp_path / "automation-server.service"
    copy.write_text(unit, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argv: systemd-analyze on a copy of the repo's unit
        [systemd_analyze, "verify", str(copy)], capture_output=True, text=True, check=False, timeout=60
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "automation-server.service" not in output, output  # no warning about the unit itself


def test_kiosk_launcher_uses_the_documented_chromium_setup() -> None:
    text = (DEPLOY / "kiosk" / "panel-kiosk.sh").read_text(encoding="utf-8")
    for flag in (
        "--kiosk", "--noerrdialogs", "--disable-infobars", "--no-first-run", "--start-maximized",
        "--hide-crash-restore-bubble", "--disable-pinch", "--disable-features=OverscrollHistoryNavigation",
        "--password-store=basic", "--check-for-update-interval=31536000", "--user-data-dir=",
    ):  # fmt: skip
        assert flag in text, flag
    assert "--incognito" not in text.replace("Never use --incognito", "")
    assert "/etc/panel-kiosk.conf" in text and "/healthz" in text and '"$SERVER/kiosk"' in text
    autostart = (DEPLOY / "kiosk" / "labwc-autostart").read_text(encoding="utf-8")
    assert "/usr/local/bin/panel-kiosk &" in autostart
    assert re.search(
        r"^#swayidle -w timeout \d+ 'wlopm --off \\\*' resume 'wlopm --on \\\*' &$", autostart, re.M
    )
    # --rotate enables this line (sticky, like --blank-after); it runs before the launcher starts Chromium.
    rotate = re.search(r"^#wlr-randr --output [\w.-]+ --transform \d+$", autostart, re.M)
    assert rotate and rotate.start() < autostart.index("/usr/local/bin/panel-kiosk &")
    conf = (DEPLOY / "kiosk" / "kiosk.conf.example").read_text(encoding="utf-8")
    assert re.search(r"^SERVER=http://[\w.-]+:\d+$", conf, re.MULTILINE)


def test_kiosk_installer_writes_a_locked_down_chromium_policy() -> None:
    """Architecture §14.3 hardening: DevTools, other URLs, downloads, printing and file dialogs are off
    by managed policy, not only by --kiosk (a USB keyboard or a long-press would otherwise reach them)."""
    text = (DEPLOY / "kiosk" / "install-kiosk.sh").read_text(encoding="utf-8")
    assert "/etc/chromium/policies/managed" in text
    for setting in (
        '"DeveloperToolsAvailability": 2', '"URLBlocklist": ["*"]', '"URLAllowlist"',
        '"DownloadRestrictions": 3', '"PrintingEnabled": false', '"AllowFileSelectionDialogs": false',
        '"IncognitoModeAvailability": 1', '"BrowserGuestModeEnabled": false',
        '"PasswordManagerEnabled": false',
    ):  # fmt: skip
        assert setting in text, setting
    assert "runuser -u" in text, "home-directory work runs as the kiosk user (no symlink tricks as root)"


def test_kiosk_installer_rotation_makes_touch_follow_the_output() -> None:
    """A rotated output alone leaves touch on the panel's native axes: the installer also maps touchscreens
    to that output (udev WL_OUTPUT), and --rotate 0 removes the mapping again."""
    text = (DEPLOY / "kiosk" / "install-kiosk.sh").read_text(encoding="utf-8")
    assert "--rotate)" in text and "^(0|90|180|270)$" in text
    assert 'ENV{ID_INPUT_TOUCHSCREEN}==\\"1\\", ENV{WL_OUTPUT}=' in text
    assert re.search(r'rm -f -- "\$TOUCH_RULE"', text)


def _smoke_step() -> str:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(r"^( *)- name: Smoke\b.*?(?=^\1- |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, "ci.yml has no Smoke step"
    return match.group(0)


def test_ci_runs_the_smoke_test_after_the_tests() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    step = _smoke_step()
    assert "uv run python scripts/smoke.py" in step and "--panel-auth open" in step
    assert text.index("run: uv run pytest") < text.index(step)


def test_ci_smoke_step_gates_once_pairing_is_implemented(client: TestClient) -> None:
    """The Smoke step may carry ``continue-on-error`` only while ``POST /pair`` is the 501 stub (ticket F1
    adds pairing and the panel socket). Once pairing works, a non-gating smoke test is a silent hole."""
    if not re.search(r"^\s*continue-on-error:\s*true\s*$", _smoke_step(), re.MULTILINE):
        return
    response = client.post("/pair", data={"code": "000000"}, headers={"Origin": "http://testserver"})
    assert response.status_code == 501, (
        "POST /pair is implemented now: delete `continue-on-error: true` from the Smoke step in "
        ".github/workflows/ci.yml so scripts/smoke.py gates CI again"
    )


def _ci_step(name: str) -> str:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(rf"^( *)- name: {re.escape(name)}.*?(?=^\1- |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, f"ci.yml has no step named {name!r}"
    return match.group(0)


def test_ci_checks_the_wheel_contents() -> None:
    step = _ci_step("Build wheel")
    assert step.index("uv build") < step.index("scripts/check_dist.py wheel dist/*.whl")


def test_ci_smoke_tests_the_production_install() -> None:
    """The service runs from the installed wheel without the dev group (deploy/install.sh), so CI runs the
    distribution check and the smoke test with exactly that kind of environment's interpreter."""
    install_sh = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    assert "sync --locked --no-dev --no-editable" in install_sh
    step = _ci_step("Production install")
    env = re.search(r"UV_PROJECT_ENVIRONMENT: (\S+)", step)
    assert env, "the production install needs its own environment (the dev .venv stays as it is)"
    python = f"{env.group(1)}/bin/python"
    assert "uv sync --locked --no-dev --no-editable" in step
    assert f"{python} scripts/check_dist.py installed" in step and f"{python} scripts/smoke.py" in step
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert text.index("run: uv run pytest") < text.index(step)
