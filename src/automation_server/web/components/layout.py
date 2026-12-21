"""Page shells: document headers, the app shell, the admin shell and the kiosk shell.

**Head order** (FastHTML puts a handler's head elements *before* the app ``hdrs``):

1. ``<meta charset>`` — the first element every shell returns (:func:`head_start`);
2. ``<title>`` — from the shell; shells return no other head element;
3. the app ``hdrs`` (:func:`base_headers`), with ``web.beforeware`` inserting the ``color-scheme`` meta
   first — so it precedes every other ``<meta>``, ``<link>`` and ``<script>`` — and **appending the
   page stylesheet last** (:func:`page_stylesheets`), so ``panel.css`` and ``admin.css`` come after
   ``tokens.css``/``base.css``/``components.css``/``/brand/theme.css`` and win the cascade at equal
   specificity. The htmx config ``<meta>`` is part of ``base_headers`` (harmless where htmx is not
   loaded).

Shells therefore never return ``<link rel=stylesheet>`` or ``<meta>`` themselves; the page stylesheet
is chosen by path (kiosk paths → ``panel.css``, ``/admin`` → ``admin.css``). Static URLs carry a
content hash (``assets.static_url``), brand logos too (``assets.brand_url``).

**Referrer policy**: ``<meta name="referrer" content="same-origin">``. ``no-referrer`` would make
browsers send ``Origin: null`` on native same-origin form POSTs (Fetch: non-CORS requests serialize
the origin as ``null`` under ``no-referrer``), which the §9.7 Origin == Host check refuses — the
Exit and Sign out forms, and every plain form, would fail on a plain-HTTP LAN. ``same-origin`` still
sends nothing cross-site.

**Body**: each shell returns its root element, the page's single toast region
(``toasts.ToastRegion``; pages must not add another) and the design-system modules
(:data:`DESIGN_SCRIPTS`: theme toggle, toasts, sliders). Admin pages also load htmx first.

**Contracts** (the page modules call these):

- :func:`app_page` — ``/login``, ``/setup``, ``/pair``, ``/kiosk``: header with the product name and the
  app theme toggle (pass ``theme=beforeware.resolved_theme(req)``), no user. Kiosk-facing pages
  (``/pair``, ``/kiosk``) pass ``home_href=None`` so the brand is not a link to the admin sign-in.
- :func:`admin_page` — every ``/admin/*`` page (mockup B "Console"): left sidebar (:data:`ADMIN_NAV`
  grouped by :data:`ADMIN_NAV_GROUPS`, only the entries the user's role may open per
  :data:`ADMIN_NAV_PERMISSIONS`, ``active`` marked with ``aria-current``, optional counts and
  warning badges), top bar with breadcrumb, LIVE pill (on by default; ``admin.js`` flips it),
  theme toggle and the user menu (sign out), a page header (title, summary, actions) and the
  version + uptime footer (pass ``uptime_seconds=services(req).uptime()``).
- :func:`kiosk_page` — ``/panel/{slug}`` and ``/panel/{slug}/advanced`` (mockup A "Glass"): header
  with logo, panel name (``"<name> · Advanced"`` for the advanced section), one status :class:`Chip`
  per device group, the clock (``[data-clock]``, filled by live.js), and the gear (main) or Exit
  (advanced, a POST form to ``/panel/{slug}/lock``) in the same corner; ``expires_in`` shows the
  elevation countdown chip; footer with the support text and the connection status
  (``[data-conn]``, updated by live.js).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from fasthtml.common import (
    H1,
    A,
    B,
    Button,
    Details,
    Div,
    Footer,
    Form,
    Header,
    Img,
    Li,
    Link,
    Main,
    Meta,
    Nav,
    Ol,
    P,
    Script,
    Small,
    Span,
    Summary,
    Time,
    Title,
    Ul,
)

from automation_server import __version__
from automation_server.auth.permissions import Permission, has_permission
from automation_server.core.model import Panel, Section, Theme
from automation_server.drivers.base import Health
from automation_server.settings import BrandSettings
from automation_server.web.components.assets import brand_url, static_url
from automation_server.web.components.format import initials, uptime_text
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import (
    EmptyState,
    LivePill,
    PageHeader,
    coerce_health,
    health_presentation,
)
from automation_server.web.components.toasts import ToastRegion
from automation_server.web.components.toggles import ThemeToggle

if TYPE_CHECKING:
    from automation_server.auth.sessions import UserSession

__all__ = [
    "ADMIN_NAV",
    "ADMIN_NAV_GROUPS",
    "ADMIN_NAV_ICONS",
    "ADMIN_NAV_PERMISSIONS",
    "BASE_STYLESHEETS",
    "DESIGN_SCRIPTS",
    "HTMX_CONFIG",
    "HTMX_FILE",
    "Chip",
    "KioskAction",
    "KioskChip",
    "NavBadge",
    "admin_page",
    "app_page",
    "base_headers",
    "design_scripts",
    "error_page",
    "format_uptime",
    "head_start",
    "htmx_config_meta",
    "htmx_script",
    "kiosk_footer",
    "kiosk_header",
    "kiosk_page",
    "page_stylesheets",
]

BASE_STYLESHEETS: Final = (
    "/static/css/tokens.css",
    "/static/css/base.css",
    "/static/css/components.css",
    "/brand/theme.css",
)
"""Shared stylesheets, in cascade order (the brand's generated custom properties last)."""

DESIGN_SCRIPTS: Final = ("/static/js/theme.js", "/static/js/toasts.js", "/static/js/slider.js")
"""Design-system ES modules every shell loads (deferred; each binds itself once)."""

HTMX_FILE: Final = "/static/vendor/htmx-2.0.11.min.js"
HTMX_CONFIG: Final[Mapping[str, Any]] = {
    "selfRequestsOnly": True,
    "allowEval": False,
    "allowScriptTags": False,
    "includeIndicatorStyles": False,
    "historyCacheSize": 0,
    "refreshOnHistoryMiss": True,
}
"""architecture §9.7, plus no history snapshots of authenticated pages in localStorage."""

ADMIN_NAV: Final[tuple[tuple[str, str, str], ...]] = (
    ("dashboard", "Dashboard", "/admin"),
    ("panels", "Panels", "/admin/panels"),
    ("controls", "Controls", "/admin/controls"),
    ("devices", "Devices", "/admin/devices"),
    ("schedules", "Schedules", "/admin/schedules"),
    ("users", "Users", "/admin/users"),
    ("security", "Security", "/admin/security"),
    ("audit", "Audit", "/admin/audit"),
    ("settings", "Settings", "/admin/settings"),
    ("brand", "Brand", "/admin/brand"),
    ("system", "System", "/admin/system"),
)
"""``(key, label, href)`` of the admin sidebar; ``admin_page(active=<key>)``."""

ADMIN_NAV_GROUPS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("Operate", ("dashboard", "panels", "controls", "devices", "schedules")),
    ("Access", ("users", "security", "audit")),
    ("Configure", ("settings", "brand", "system")),
)
"""Sidebar groups (mockup B); every :data:`ADMIN_NAV` key appears exactly once."""

ADMIN_NAV_ICONS: Final[Mapping[str, str]] = {
    "dashboard": "layout-dashboard",
    "panels": "panels-top-left",
    "controls": "sliders-horizontal",
    "devices": "server",
    "schedules": "calendar-clock",
    "users": "users",
    "security": "shield",
    "audit": "scroll-text",
    "settings": "settings",
    "brand": "palette",
    "system": "cpu",
}

ADMIN_NAV_PERMISSIONS: Final[Mapping[str, Permission]] = {
    "dashboard": Permission.STATUS_VIEW,
    "panels": Permission.STATUS_VIEW,
    "controls": Permission.STATUS_VIEW,
    "devices": Permission.STATUS_VIEW,
    "schedules": Permission.STATUS_VIEW,
    "users": Permission.USERS_MANAGE,
    "security": Permission.SECURITY_MANAGE,
    "audit": Permission.STATUS_VIEW,
    "settings": Permission.CONFIG_EDIT,
    "brand": Permission.CONFIG_EDIT,
    "system": Permission.STATUS_VIEW,
}
"""The permission each page's GET guard checks: the sidebar lists only the pages the user can open
(an operator sees no Users, Security, Settings or Brand; the server still refuses them)."""

KioskAction = Literal["gear", "exit"]
ConnectionState = Literal["connecting", "connected", "offline"]
_CONNECTION_WORDS: Final[Mapping[str, str]] = {
    "connecting": "Connecting…",
    "connected": "Connected",
    "offline": "Offline",
}
_GENERIC_MARK: Final = "sliders-vertical"


@dataclass(frozen=True, slots=True)
class Chip:
    """One kiosk header status chip: a device group ("Lights", "Sound") and its worst health.

    Built from ``Device.group`` (devices sharing a group share a chip) and
    ``ControlService.health()``; ``live.js`` updates it from ``health`` messages by ``devices``
    (set ``data-status`` to the new :class:`Health` value and the ``.chip-state`` word/icon from
    ``primitives.HEALTH_PRESENTATION``).
    """

    label: str
    status: Health
    devices: tuple[str, ...] = ()
    capped: tuple[str, ...] = ()
    """Feedback-only members, counted at most DEGRADED (``controls.feedback_only_devices``)."""


@dataclass(frozen=True, slots=True)
class NavBadge:
    """A sidebar count (``NavBadge(3)``) or warning (``NavBadge(1, tone="warn", label="1 degraded")``)."""

    value: int | str
    tone: Literal["neutral", "warn", "danger"] = "neutral"
    label: str | None = None


# --------------------------------------------------------------------------- head & scripts
def head_start(title: str) -> tuple[Any, ...]:
    """The first head elements of every page: charset, then the title."""
    return (Meta(charset="utf-8"), Title(title))


def base_headers() -> list[Any]:
    """Shared ``<head>`` items (``FastHTML(hdrs=...)``); the beforeware adds the page stylesheet."""
    return [
        Meta(name="viewport", content="width=device-width, initial-scale=1, viewport-fit=cover"),
        Meta(name="referrer", content="same-origin"),
        htmx_config_meta(),
        Link(rel="manifest", href="/manifest.webmanifest"),
        *(Link(rel="stylesheet", href=static_url(href)) for href in BASE_STYLESHEETS),
    ]


def page_stylesheets(path: str) -> tuple[str, ...]:
    """The page-specific stylesheet(s) for a request path, appended after :data:`BASE_STYLESHEETS`."""
    if path == "/panel" or path.startswith("/panel/"):
        return ("/static/css/panel.css",)
    if path == "/admin" or path.startswith("/admin/"):
        return ("/static/css/admin.css",)
    return ()


def design_scripts() -> tuple[Any, ...]:
    """``<script type="module">`` tags for :data:`DESIGN_SCRIPTS` (versioned URLs)."""
    return tuple(Script(type="module", src=static_url(src)) for src in DESIGN_SCRIPTS)


def htmx_config_meta() -> Any:
    """``<meta name="htmx-config">`` (:data:`HTMX_CONFIG`); part of :func:`base_headers`."""
    return Meta(name="htmx-config", content=json.dumps(dict(HTMX_CONFIG), separators=(",", ":")))


def htmx_script() -> Any:
    """The deferred htmx ``<script>``; shells place it *before* the page content, so htmx is ready
    before page modules run."""
    return Script(src=static_url(HTMX_FILE), defer=True)


def format_uptime(seconds: float) -> str:
    """How long the server has been up (the admin sidebar footer), in the same words as Admin → System
    (``format.uptime_text``: ``2 min 30 s``, ``3 d 4 h``)."""
    return uptime_text(seconds)


# --------------------------------------------------------------------------- brand marks
def _logo_images(brand: BrandSettings, alt: str) -> list[Any]:
    images: list[Any] = []
    if brand.logo:
        images.append(Img(src=brand_url(brand.logo), alt=alt, cls="logo-light" if brand.logo_dark else None))
    if brand.logo_dark:
        images.append(Img(src=brand_url(brand.logo_dark), alt=alt, cls="logo-dark" if brand.logo else None))
    return images


def _brand_mark(brand: BrandSettings, cls: str) -> Any:
    images = _logo_images(brand, alt="")
    return Span(*(images or [Icon(_GENERIC_MARK)]), cls=cls, aria_hidden="true")


# --------------------------------------------------------------------------- app shell
def app_page(
    title: str,
    *content: Any,
    brand: BrandSettings,
    theme: Theme | str | None = None,
    toggle: bool = True,
    width: Literal["default", "narrow", "wide"] = "default",
    htmx: bool = False,
    home_href: str | None = "/",
) -> tuple[Any, ...]:
    """Shell for app pages without a user (``/login``, ``/setup``, ``/pair``, ``/kiosk``, ...).

    ``theme`` is the resolved app theme (``beforeware.resolved_theme(req)``) for the toggle's pressed
    state; ``width="narrow"`` centres a sign-in sized column. ``home_href=None`` renders the brand
    as plain text (kiosk-facing ``/pair`` and ``/kiosk``: a tap on the logo must not lead the public
    to the admin sign-in).
    """
    head = (htmx_script(),) if htmx else ()
    brand_parts = (_brand_mark(brand, "brand-mark"), Span(brand.product_name, cls="brand-name"))
    shell = Div(
        A("Skip to content", href="#main", cls="skip-link"),
        Header(
            A(*brand_parts, href=home_href, cls="app-brand")
            if home_href is not None
            else Span(*brand_parts, cls="app-brand"),
            Div(ThemeToggle(theme or Theme.SYSTEM), cls="app-header-tools") if toggle else "",
            cls="app-header",
        ),
        Main(*content, cls="app-main", id="main", data_width=None if width == "default" else width),
        Footer(P(brand.support_text), cls="app-footer") if brand.support_text else "",
        cls="app-shell",
    )
    return (*head_start(f"{title} · {brand.product_name}"), *head, shell, ToastRegion(), *design_scripts())


HOME_LINK: Final = ("Go to the home page", "/")
"""``/`` leads a signed-in user to the dashboard and everyone else to sign-in (or first-run setup)."""


def error_page(
    title: str,
    message: str,
    *,
    brand: BrandSettings,
    theme: Theme | str | None = None,
    links: Sequence[tuple[str, str]] = (HOME_LINK,),
    icon: str = "search",
) -> tuple[Any, ...]:
    """A not-found or refusal page in the app shell (brand, theme toggle, the chosen theme): a title,
    one sentence and a way back — the first link is the primary button."""
    actions = tuple(
        A(label, href=href, cls="btn btn-primary" if index == 0 else "btn")
        for index, (label, href) in enumerate(links)
    )
    body = Div(EmptyState(title, text=message, icon=icon, actions=actions or None), cls="card error-card")
    return app_page(title, body, brand=brand, theme=theme, width="narrow")


# --------------------------------------------------------------------------- admin shell
def _badge_text(item: NavBadge) -> tuple[Any, ...]:
    """The visible value, with ``label`` as screen-reader text instead (``aria-label`` on a plain
    ``<span>`` is not announced: generic role)."""
    if not item.label:
        return (str(item.value),)
    return (Span(str(item.value), aria_hidden="true"), Span(f" ({item.label})", cls="sr-only"))


def _nav_badge(badge: NavBadge | int | str) -> Any:
    item = badge if isinstance(badge, NavBadge) else NavBadge(badge)
    if item.tone == "neutral":
        return Span(*_badge_text(item), cls="nav-count", title=item.label)
    return Span(
        Icon("alert-triangle"),
        *_badge_text(item),
        cls="nav-flag is-danger" if item.tone == "danger" else "nav-flag",
        title=item.label,
    )


def _default_footer(uptime_seconds: float | None) -> Any:
    version = B(f"v{__version__}")
    if uptime_seconds is None:
        return version
    return (version, Span(" · ", aria_hidden="true"), Span(f"up {format_uptime(uptime_seconds)}"))


def _sidebar(
    brand: BrandSettings,
    active: str,
    badges: Mapping[str, NavBadge | int | str],
    footer: Any,
    role: str | None,
) -> Any:
    entries = {key: (label, href) for key, label, href in ADMIN_NAV}
    groups = []
    for index, (group, all_keys) in enumerate(ADMIN_NAV_GROUPS):
        keys = [k for k in all_keys if has_permission(role, ADMIN_NAV_PERMISSIONS[k])]
        if not keys:
            continue
        label_id = f"nav-group-{index}"
        links = []
        for key in keys:
            label, href = entries[key]
            links.append(
                Li(
                    A(
                        Icon(ADMIN_NAV_ICONS.get(key, "circle")),
                        Span(label, cls="nav-text"),
                        _nav_badge(badges[key]) if key in badges else "",
                        href=href,
                        cls="nav-link",
                        aria_current="page" if key == active else None,
                    )
                )
            )
        groups.append(
            Div(
                P(group, cls="nav-group-label", id=label_id),
                Ul(*links, cls="nav-list", role="list", aria_labelledby=label_id),
                cls="nav-group",
            )
        )
    return Div(
        A(
            _brand_mark(brand, "brand-mark"),
            Div(B(brand.product_name), Span(brand.org_name) if brand.org_name else "", cls="brand-text"),
            href="/admin",
            cls="sidebar-brand",
        ),
        Nav(*groups, cls="sidebar-nav admin-nav", aria_label="Admin"),
        Div(footer, cls="sidebar-foot"),
        cls="sidebar",
    )


def _crumbs(items: Sequence[tuple[str, str | None]]) -> Any:
    last = len(items) - 1
    entries = []
    for i, (label, href) in enumerate(items):
        if i == last:
            entries.append(Li(label, aria_current="page"))
        else:
            entries.append(Li(A(label, href=href) if href else Span(label)))
    return Nav(Ol(*entries, role="list"), cls="crumbs", aria_label="Breadcrumb")


def _user_menu(user: UserSession) -> Any:
    who = user.display_name or user.username
    return Details(
        Summary(
            Span(initials(who), cls="avatar", aria_hidden="true"),
            Span(B(who), Small(user.role), cls="user-text"),
            Icon("chevron-down"),
            cls="user-btn",
            aria_label=f"Account menu for {who}",
        ),
        Div(
            P(f"Signed in as {user.username}", cls="menu-head"),
            Form(
                Button(Icon("log-out"), Span("Sign out"), type="submit", cls="menu-item"),
                method="post",
                action="/logout",
            ),
            cls="menu",
        ),
        cls="user-menu",
    )


def _default_crumbs(title: str, active: str) -> tuple[tuple[str, str | None], ...]:
    group = next((name for name, keys in ADMIN_NAV_GROUPS if active in keys), "Admin")
    return ((group, None), (title, None))


def admin_page(
    title: str,
    *content: Any,
    brand: BrandSettings,
    user: UserSession,
    active: str,
    theme: Theme = Theme.SYSTEM,
    summary: str | None = None,
    actions: Any = None,
    page_header: bool = True,
    crumbs: Sequence[tuple[str, str | None]] | None = None,
    nav_badges: Mapping[str, NavBadge | int | str] | None = None,
    live: bool | None = True,
    footer: Any = None,
    uptime_seconds: float | None = None,
) -> tuple[Any, ...]:
    """Shell for ``/admin/*`` (see module docstring).

    ``theme`` is the resolved app theme; ``summary``/``actions`` fill the page header (set
    ``page_header=False`` to render your own); ``crumbs`` are ``(label, href | None)`` pairs (default:
    group / title); ``nav_badges`` maps nav keys to counts or :class:`NavBadge` warnings; ``live``
    is the LIVE pill's initial state (``admin.js`` keeps it current; ``None`` hides it);
    ``uptime_seconds`` adds "up 3d 4h" to the version footer; ``footer`` replaces that footer.
    """
    topbar = Header(
        _crumbs(crumbs or _default_crumbs(title, active)),
        Div(
            LivePill(live) if live is not None else "",
            ThemeToggle(theme),
            Span(cls="vr", aria_hidden="true"),
            _user_menu(user),
            cls="topbar-tools",
        ),
        cls="topbar",
        data_theme_mode=Theme(theme).value,
    )
    body = (PageHeader(title, summary=summary, actions=actions), *content) if page_header else content
    shell = Div(
        A("Skip to content", href="#main", cls="skip-link"),
        _sidebar(
            brand,
            active,
            nav_badges or {},
            footer if footer is not None else _default_footer(uptime_seconds),
            user.role,
        ),
        Div(topbar, Main(*body, cls="admin-content admin-main-content", id="main"), cls="admin-main"),
        cls="admin-shell admin-layout",
    )
    return (
        *head_start(f"{title} · {brand.product_name}"),
        htmx_script(),
        shell,
        ToastRegion(),
        *design_scripts(),
    )


# --------------------------------------------------------------------------- kiosk shell
def KioskChip(chip: Chip) -> Any:
    """One header status chip: health icon + group label + state word (never colour alone)."""
    status = coerce_health(chip.status)
    shown = health_presentation(status)
    return Span(
        Icon(shown.icon),
        B(chip.label, cls="chip-label"),
        Span(shown.word, cls="chip-state"),
        cls="chip",
        data_status=status.value,
        data_devices=" ".join(chip.devices),
        data_capped=" ".join(chip.capped) or None,
    )


def _countdown(seconds: int) -> Any:
    remaining = max(0, int(seconds))
    return Span(
        Icon("timer"),
        Span("Returns in", cls="chip-state"),
        B(f"{remaining // 60}:{remaining % 60:02d}", cls="chip-value tnum"),
        cls="chip chip-timer elevation-chip is-low" if remaining < 30 else "chip chip-timer elevation-chip",
        role="timer",
        aria_live="off",
        data_elevation_countdown=True,
        data_expires_in=str(remaining),
    )


def _kiosk_action(action: KioskAction, panel: Panel) -> Any:
    if action == "exit":
        return Form(
            Button(Icon("log-out"), Span("Exit"), type="submit", cls="btn btn-inverse btn-lg"),
            method="post",
            action=f"/panel/{panel.slug}/lock",
            cls="kiosk-exit",
            data_kiosk_action="exit",
        )
    return Button(
        Icon("settings"),
        type="button",
        cls="icon-btn icon-btn-lg kiosk-gear",
        data_kiosk_action="gear",
        aria_label="Advanced controls (PIN required)",
        aria_haspopup="dialog",
    )


def kiosk_header(
    *,
    brand: BrandSettings,
    panel: Panel,
    section: Section = Section.MAIN,
    chips: Sequence[Chip] = (),
    action: KioskAction = "gear",
    expires_in: int | None = None,
) -> Any:
    """The kiosk header row (also used by the style guide)."""
    logo = _logo_images(brand, alt=brand.org_name or brand.product_name)
    title = (
        H1(panel.name, cls="kiosk-title panel-name")
        if section is Section.MAIN
        else H1(
            panel.name,
            Span(" · ", cls="kiosk-title-sep"),
            Span("Advanced", cls="kiosk-title-sub"),
            cls="kiosk-title panel-name",
        )
    )
    return Header(
        Div(Span(*(logo or [Icon(_GENERIC_MARK)]), cls="kiosk-logo"), title, cls="kiosk-brand"),
        Div(*(KioskChip(c) for c in chips), cls="kiosk-status", role="group", aria_label="Device status")
        if chips
        else "",
        _countdown(expires_in) if expires_in is not None else "",
        Time(cls="kiosk-clock tnum", data_clock=True),
        _kiosk_action(action, panel),
        cls="kiosk-header",
    )


def kiosk_footer(brand: BrandSettings, connection: ConnectionState = "connecting") -> Any:
    """Support text on the left, live connection status on the right."""
    return Footer(
        Span(Icon("message-circle"), Span(brand.support_text), cls="kiosk-support")
        if brand.support_text
        else Span(),
        Span(
            Span(cls="dot", aria_hidden="true"),
            Span(_CONNECTION_WORDS[connection], cls="kiosk-conn-label"),
            cls="kiosk-conn",
            data_conn=connection,
            role="status",
        ),
        cls="kiosk-footer",
    )


def kiosk_page(
    title: str,
    *content: Any,
    brand: BrandSettings,
    panel: Panel,
    section: Section = Section.MAIN,
    chips: Sequence[Chip] = (),
    action: KioskAction = "gear",
    expires_in: int | None = None,
    connection: ConnectionState = "connecting",
    footer: bool = True,
) -> tuple[Any, ...]:
    """Shell for ``/panel/{slug}`` and ``/panel/{slug}/advanced`` (see module docstring)."""
    shell = Div(
        kiosk_header(
            brand=brand, panel=panel, section=section, chips=chips, action=action, expires_in=expires_in
        ),
        Main(*content, cls="kiosk-main", data_panel=panel.slug, data_section=section.value),
        kiosk_footer(brand, connection) if footer else Div(),
        cls="kiosk-shell kiosk-backdrop surface-kiosk kiosk-hardened",
        data_panel=panel.slug,
        data_section=section.value,
    )
    return (
        *head_start(f"{title} · {brand.short_name}"),
        shell,
        ToastRegion(variant="kiosk"),
        *design_scripts(),
    )
