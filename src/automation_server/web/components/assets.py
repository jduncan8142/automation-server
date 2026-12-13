"""Content-hashed URLs for packaged static assets (architecture §11.6, "vurl-style").

``/static`` is served by Starlette ``StaticFiles`` without ``Cache-Control``, so browsers may reuse a
cached copy heuristically for a long time after an upgrade. Every page therefore references
``/static/...`` files as ``/static/css/tokens.css?v=<sha256 prefix>``: a new release changes the
URL, an unchanged file keeps its cache entry.

The digest is recomputed when the file's size or mtime changes. Per-request URLs (page stylesheets,
scripts, the icon sprite) therefore follow edits at once; the shared stylesheets in
``layout.base_headers()`` are hashed when the app is created, so restart after editing those. A
missing file gets its bare path.

Brand assets (``brand/logo.svg`` and friends, served from ``<data_dir>/brand`` at ``/brand/...``)
get the same treatment through :func:`brand_url` (architecture §10.3), so a replaced logo shows at
once on long-running kiosks. Callers that have the settings pass the data directory (``root=``).
The page shells (``layout``) only receive ``BrandSettings`` and render deep inside page code that has
no request, so for them the data directory is **per request**, not per process: the web app's
:class:`BrandRootMiddleware` (installed by ``web.app.create_web``) sets a context variable for every
HTTP request and WebSocket it serves, and :func:`brand_url` reads it. Two apps with different data
directories in one process (tests) therefore never see each other's brand files. Outside a request
(and in unit tests that render a shell directly) the default is no root, so the bare URL is used, as
it is for a missing file; :func:`use_brand_root` sets one for a block.

Threading the data directory through every page shell's signature would touch every page module for
one cache-busting query string, so a ``ContextVar`` is the proportionate choice here.
"""

from __future__ import annotations

import functools
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Final

from starlette.types import ASGIApp, Receive, Scope, Send

from automation_server.settings import ASSET_PATH_RE

__all__ = [
    "STATIC_DIR",
    "STATIC_PREFIX",
    "BrandRootMiddleware",
    "brand_root",
    "brand_url",
    "static_url",
    "use_brand_root",
]

STATIC_PREFIX: Final = "/static/"
STATIC_DIR: Final = Path(__file__).resolve().parents[2] / "static"
"""``automation_server/static`` — the directory ``app.py`` mounts at ``/static``."""


@functools.lru_cache(maxsize=256)
def _digest(path: Path, size: int, mtime_ns: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def _versioned(url: str, file: Path) -> str:
    try:
        stat = file.stat()
        if not file.is_file():
            return url
        return f"{url}?v={_digest(file, stat.st_size, stat.st_mtime_ns)}"
    except OSError:
        return url


_BRAND_ROOT: ContextVar[Path | None] = ContextVar("brand_root", default=None)
"""The data directory of the instance serving the current request (None: no request, bare URLs)."""


def brand_root() -> Path | None:
    """The data directory brand asset paths are relative to in this context, if any."""
    return _BRAND_ROOT.get()


@contextmanager
def use_brand_root(data_dir: Path | None) -> Iterator[None]:
    """Resolve :func:`brand_url` against ``data_dir`` inside the ``with`` block (restored after)."""
    token = _BRAND_ROOT.set(Path(data_dir) if data_dir is not None else None)
    try:
        yield
    finally:
        _BRAND_ROOT.reset(token)


class BrandRootMiddleware:
    """Pure ASGI middleware: every HTTP request and WebSocket of this app sees its own data directory
    in :func:`brand_url`. Pure ASGI (not ``BaseHTTPMiddleware``), so the handler runs in this context;
    sync handlers run in a worker thread with a copy of it."""

    def __init__(self, app: ASGIApp, data_dir: Path) -> None:
        self.app = app
        self.data_dir = Path(data_dir)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        with use_brand_root(self.data_dir):
            await self.app(scope, receive, send)


def brand_url(path: str, *, root: Path | None = None) -> str:
    """``brand/logo.svg`` → ``/brand/logo.svg?v=<hash>`` (bare when no root or the file is missing).

    ``root`` is the data directory (default: the current request's, :func:`brand_root`).
    ``path`` must be a validated brand asset path (``settings.ASSET_PATH_RE``); anything else is
    returned as its plain ``/path`` without touching the filesystem.
    """
    url = f"/{path}"
    base = root if root is not None else _BRAND_ROOT.get()
    if base is None or not ASSET_PATH_RE.fullmatch(path) or path.endswith("/"):
        return url
    return _versioned(url, base / path)


def static_url(path: str) -> str:
    """``/static/js/theme.js`` → ``/static/js/theme.js?v=<hash>``; other paths are returned unchanged."""
    if not path.startswith(STATIC_PREFIX) or "?" in path or "#" in path:
        return path
    relative = path.removeprefix(STATIC_PREFIX)
    if not relative or any(part in ("", ".", "..") for part in relative.split("/")):
        return path
    return _versioned(path, STATIC_DIR / relative)
