"""Admin → Panels (architecture §11.5, §9.6).

Routes (pages need ``status.view`` — operators get a read-only view; every POST needs ``config.edit``):

- ``GET /admin/panels`` (``admin_panels``): list — name, URL, kiosk theme, access mode, paired kiosks,
  online presence, layout size, and per row "Pair" (for ``security.manage``) and Edit/View.
- ``GET|POST /admin/panels/new``: create (name, URL slug, theme, access, networks, reduced effects).
- ``GET /admin/panels/{slug}``: edit page — layout editor (main/advanced placements with caps, mute
  pairing and label overrides), settings, kiosks (pair, revoke) and delete. ``?pair=1`` (the list's
  "Pair" and the dashboard's "Pair a kiosk") issues a code as soon as the page has loaded, with the
  pair dialog open. A panel in open or allowlist access shows the address its kiosk starts at
  (``/kiosk?panel=<slug>``, ``PANEL=<slug>`` in the kiosk launcher's ``kiosk.conf``) instead of
  pushing pairing.
- ``POST …/settings``, ``POST …/layout`` (edit operations + save), ``POST …/pair`` (issue a code),
  ``POST …/pair/cancel`` (burn the unused code when the dialog closes), ``GET …/kiosks`` (kiosk table;
  polled while the pair dialog is open), ``POST …/tokens/{id}/revoke``, ``POST …/delete``.

Pairing and revoking mint and withdraw kiosk credentials, so they need ``security.manage`` (the auth
contract's "PINs, pairing, lockouts"); everything else needs ``config.edit``.

Every change is written through ``Repo`` in a worker thread, then ``ControlService.reload()`` makes it
live (kiosks whose layout changed reload, a theme-only change is pushed as ``theme``) and the change is
audited (``config_changed``; ``panel_revoked`` for a revoked kiosk, ``pairing_code_issued`` /
``pairing_code_cancelled`` for codes). When a panel's access is tightened (mode or networks), its open
panel sockets that the new rule no longer admits are closed with 4401, so they must authorize again.

Changing a panel's URL slug re-creates the panel under the new slug: it is asked for again (with the
number of kiosks it un-pairs) when kiosks are paired, the new panel is written first, the PIN override is
carried over, and only then are the old panel's kiosks revoked (sockets closed) and the old row deleted.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from fasthtml.common import A, Code, Dialog, Div, Fieldset, Form, FtResponse, Input, Label, P, Span, Textarea
from fasthtml.core import APIRouter as UIRouter
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from automation_server.audit import target_panel
from automation_server.auth.guards import client_ip
from automation_server.auth.panels import ip_in_networks
from automation_server.auth.sessions import UserSession
from automation_server.core.issues import Issue
from automation_server.core.model import (
    SLUG_RE,
    ActorType,
    Control,
    Panel,
    PanelAuthMode,
    SiteConfig,
    Theme,
    is_valid_slug,
)
from automation_server.db.repo import ConflictError, PanelRecord, PanelTokenRecord
from automation_server.live.hub import Connection
from automation_server.services import services
from automation_server.web.beforeware import EFFECTS_SETTING
from automation_server.web.components.format import ago
from automation_server.web.components.forms import ErrorSummary, TextInput
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card, EmptyState, StatusPill
from automation_server.web.components.tables import Column, DataTable
from automation_server.web.components.toasts import toast_trigger
from automation_server.web.components.toggles import Switch
from automation_server.web.pages.admin._common import cancel_pairing_codes, not_found
from automation_server.web.pages.admin._config.common import (
    AUTH_MODE_LABELS,
    EDIT,
    PAIR,
    RESERVED_IDS,
    THEME_LABELS,
    VIEW,
    Notice,
    ReadOnlyNote,
    breakable,
    can_edit,
    can_pair,
    commit,
    config_page,
    forbidden_page,
    guard,
    plural,
    redirect,
    run_db,
    text_field,
)
from automation_server.web.pages.admin._config.layout_editor import (
    LayoutEditor,
    apply_op,
    parse_rows,
    placements_from_state,
    state_from_panel,
)
from automation_server.web.pages.admin._config.pairing import (
    KiosksCard,
    PairDialogBody,
    PairedNotice,
    PairEndedNotice,
)

__all__ = ["router"]

router = UIRouter()

SETTINGS_ID: Final = "panel-settings"
_TOKEN_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_CIDRS: Final = 64
_BROAD_PREFIX: Final = {4: 16, 6: 48}
"""Allowlist networks shorter than this are saved with a warning (every device in them may use the panel)."""


# --------------------------------------------------------------------------- data
@dataclass(frozen=True, slots=True)
class _PanelData:
    panel: Panel
    record: PanelRecord
    tokens: list[PanelTokenRecord]
    controls: list[Control]
    site_mode: PanelAuthMode


def _site_mode(svc: Any) -> PanelAuthMode:
    try:
        return PanelAuthMode(svc.repo.get_setting("panel.auth_mode"))
    except ValueError:
        return PanelAuthMode.PAIRING


def _load(svc: Any, slug: str) -> _PanelData | None:
    """Worker thread: everything the edit page needs."""
    panel = svc.repo.get_panel(slug)
    record = svc.repo.get_panel_record(slug)
    if panel is None or record is None:
        return None
    return _PanelData(
        panel=panel,
        record=record,
        tokens=svc.repo.list_panel_tokens(record.id),
        controls=svc.repo.list_controls(),
        site_mode=_site_mode(svc),
    )


def _effective(mode: PanelAuthMode | None, site_mode: PanelAuthMode) -> PanelAuthMode:
    return mode if mode is not None else site_mode


def _online_tokens(svc: Any, slug: str) -> set[str]:
    return {c.token_id for c in svc.hub.connections(kind="panel", panel_slug=slug) if c.token_id}


def _kiosk_connections(svc: Any, slug: str | None = None) -> list[Connection]:
    """Panel sockets of kiosks (paired, allowlisted or open) — not a signed-in user previewing a panel."""
    return [c for c in svc.hub.connections(kind="panel", panel_slug=slug) if c.user_id is None]


def _still_admitted(mode: PanelAuthMode, cidrs: Sequence[str]) -> Callable[[Connection], bool]:
    """Whether an open panel socket would still be let in under ``mode`` / ``cidrs`` (auth.panels)."""

    def keep(conn: Connection) -> bool:
        if conn.user_id is not None:  # a signed-in user's socket is checked against its session
            return True
        if mode is PanelAuthMode.OPEN:
            return True
        if mode is PanelAuthMode.ALLOWLIST:
            return ip_in_networks(conn.ip, cidrs)
        return conn.token_id is not None  # pairing: revoked tokens are closed by the revoke listener

    return keep


def _panel_issues(svc: Any, slug: str) -> list[Issue]:
    """Live validation problems of a panel's layout (mute pairing, caps on non-levels…)."""
    return [i for i in svc.controls.report.issues if i.panel_slug == slug]


def _is_loopback(host: str) -> bool:
    host = host.strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _server_url(req: Request, svc: Any, path: str) -> tuple[str, bool]:
    """``path`` on this server as a kiosk must type it, and whether it only works on the server itself.

    An admin on the server (or through an SSH tunnel) reaches it as ``127.0.0.1``, which on the kiosk
    would mean the kiosk; then a configured network address is used instead (``trusted_origins``, else
    ``allowed_hosts``)."""
    here = f"{req.url.scheme}://{req.url.netloc}{path}"
    if not _is_loopback(req.url.hostname or ""):
        return here, False
    server = svc.settings.server
    for origin in server.trusted_origins:
        if not _is_loopback(urlsplit(origin).hostname or ""):
            return f"{origin}{path}", False
    port = f":{req.url.port}" if req.url.port else ""
    for host in server.allowed_hosts:
        host = host.strip()
        if host and "*" not in host and not _is_loopback(host):
            shown = f"[{host}]" if ":" in host else host
            return f"{req.url.scheme}://{shown}{port}{path}", False
    return here, True


def _pair_url(req: Request, svc: Any) -> tuple[str, bool]:
    """The ``/pair`` URL to show a kiosk, and whether it only works on the server itself."""
    return _server_url(req, svc, "/pair")


# --------------------------------------------------------------------------- settings form
@dataclass(slots=True)
class _Settings:
    name: str = ""
    slug: str = ""
    theme: str = Theme.DARK.value
    auth: str = ""
    cidrs: str = ""
    effects: bool = False


def _settings_of(panel: Panel) -> _Settings:
    return _Settings(
        name=panel.name,
        slug=panel.slug,
        theme=panel.theme.value,
        auth=panel.auth_mode.value if panel.auth_mode else "",
        cidrs="\n".join(panel.allowed_cidrs),
        effects=panel.settings.get(EFFECTS_SETTING) == "reduced",
    )


def _settings_from_form(form: Any) -> _Settings:
    return _Settings(
        name=text_field(form, "name", max_len=120),
        slug=text_field(form, "slug", max_len=80).lower(),
        theme=text_field(form, "theme", max_len=16),
        auth=text_field(form, "auth", max_len=16),
        cidrs=text_field(form, "cidrs", max_len=4000),
        effects=form.get("effects") == "on",
    )


def _validate_settings(
    values: _Settings, *, taken: set[str], current_slug: str | None, site_mode: PanelAuthMode
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """The clean values (name, slug, theme, auth_mode, allowed_cidrs, effects), field errors, and
    warnings that do not block saving.

    Allowlist networks are checked against the *effective* mode (a panel on the site default follows the
    site's mode): an empty list there would lock everyone out; ``/0`` is refused (that is open access
    without its warning); ``192.0.2.31/24`` is refused (it would silently allow the whole network)."""
    errors: dict[str, str] = {}
    warnings: list[str] = []
    clean: dict[str, Any] = {}
    if not values.name:
        errors["name"] = "Enter a name"
    elif len(values.name) > 80:
        errors["name"] = "At most 80 characters"
    clean["name"] = values.name
    if not SLUG_RE.fullmatch(values.slug):
        errors["slug"] = "Use lowercase letters, digits and dashes (e.g. main-hall)"
    elif values.slug in RESERVED_IDS:
        errors["slug"] = f"“{values.slug}” is reserved; pick another"
    elif values.slug != current_slug and values.slug in taken:
        errors["slug"] = "Another panel already uses this address"
    clean["slug"] = values.slug
    try:
        clean["theme"] = Theme(values.theme)
    except ValueError:
        errors["theme"] = "Pick a theme"
    try:
        clean["auth_mode"] = PanelAuthMode(values.auth) if values.auth else None
    except ValueError:
        errors["auth"] = "Pick an access mode"
    cidrs: list[str] = []
    bad: list[str] = []
    host_bits: list[tuple[str, str]] = []
    catch_all: list[str] = []
    broad: list[str] = []
    for item in re.split(r"[\s,]+", values.cidrs):
        if not item:
            continue
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            bad.append(item)
            continue
        if str(network.network_address) != item.split("/", 1)[0] and network.num_addresses > 1:
            host_bits.append((item, str(network)))
        if network.prefixlen == 0:
            catch_all.append(item)
        elif network.prefixlen < _BROAD_PREFIX[network.version]:
            broad.append(str(network))
        cidrs.append(str(network))
    effective = _effective(clean.get("auth_mode"), site_mode)
    if bad:
        errors["cidrs"] = f"Not an IP address or network: {', '.join(bad[:3])}"
    elif host_bits:
        item, network = host_bits[0]
        errors["cidrs"] = (
            f"{item} would allow all of {network}: write {network} for the whole network, "
            f"or {item.split('/', 1)[0]} for one device"
        )
    elif catch_all:
        errors["cidrs"] = (
            f"{catch_all[0]} admits every address: use Open access instead (it says so), "
            "or list the kiosks' addresses"
        )
    elif len(cidrs) > MAX_CIDRS:
        errors["cidrs"] = f"At most {MAX_CIDRS} entries"
    elif effective is PanelAuthMode.ALLOWLIST and not cidrs:
        errors["cidrs"] = "Add at least one address or network, or nobody can open this panel" + (
            " (the site default is allowlist)" if clean.get("auth_mode") is None else ""
        )
    if broad and effective is PanelAuthMode.ALLOWLIST and "cidrs" not in errors:
        warnings.append(f"{', '.join(broad[:2])}: a wide range — every device in it can use this panel.")
    clean["allowed_cidrs"] = tuple(dict.fromkeys(cidrs))
    clean["effects"] = values.effects
    return clean, errors, warnings


def _theme_field(value: str) -> Any:
    buttons = []
    for mode, (word, icon) in THEME_LABELS.items():
        buttons.append(
            Label(
                Input(
                    type="radio", name="theme", value=mode.value, checked=value == mode.value, cls="seg-radio"
                ),
                Icon(icon),
                Span(word),
                cls="seg-btn",
            )
        )
    return Div(
        Span("Kiosk theme", cls="label", id="theme-label"),
        Div(*buttons, cls="seg seg-radios", role="radiogroup", aria_labelledby="theme-label"),
        P("What the wall panel shows. Admin pages follow your own theme.", cls="hint"),
        cls="field",
    )


def _access_field(values: _Settings, errors: dict[str, str], site_mode: PanelAuthMode) -> Any:
    site_word = AUTH_MODE_LABELS[site_mode][0]
    choices = [("", f"Site default · {site_word}", "Follows Admin → Security.")]
    choices += [(m.value, word, text) for m, (word, text) in AUTH_MODE_LABELS.items()]
    cards = []
    for value, title, text in choices:
        cards.append(
            Label(
                Input(
                    type="radio", name="auth", value=value, checked=values.auth == value, cls="choice-input"
                ),
                Span(
                    Span(title, cls="choice-title"),
                    Span(text, cls="choice-desc"),
                    cls="choice-text",
                ),
                cls="choice" + (" is-risky" if value == PanelAuthMode.OPEN.value else ""),
            )
        )
    cidr_error = errors.get("cidrs")
    return Div(
        Span("Access", cls="label", id="access-label"),
        Div(*cards, cls="choices", role="radiogroup", aria_labelledby="access-label"),
        Notice(
            Span("Open access: ", cls="notice-strong"),
            "anyone on the network can change lights and volume from the main page. "
            "Use it only for demos or an isolated network. The advanced page still needs the PIN.",
            tone="warn",
            cls="open-warning",
        ),
        Div(
            Label("Allowed addresses", fr="f-cidrs", cls="label"),
            Textarea(
                values.cidrs,
                name="cidrs",
                id="f-cidrs",
                rows="3",
                cls="input mono-input",
                placeholder="192.0.2.31\n192.0.2.0/28",
                spellcheck="false",
                aria_invalid="true" if cidr_error else None,
                aria_describedby="f-cidrs-hint" + (" f-cidrs-error" if cidr_error else ""),
            ),
            P("One IP address or network per line. Used in allowlist mode.", cls="hint", id="f-cidrs-hint"),
            P(Icon("alert-circle"), Span(cidr_error), cls="field-error", id="f-cidrs-error")
            if cidr_error
            else "",
            cls="field cidr-field" + (" has-error" if cidr_error else ""),
        ),
        cls="field access-block",
        data_site_mode=site_mode.value,
    )


_ERROR_TARGETS: Final[Mapping[str, str]] = {"name": "f-name", "slug": "f-slug", "cidrs": "f-cidrs"}
"""Error key -> the field its error-summary entry links to (the theme and access radios: none)."""


def SettingsForm(
    values: _Settings,
    *,
    errors: dict[str, str] | None = None,
    editable: bool,
    site_mode: PanelAuthMode,
    action: str,
    create: bool = False,
    confirm_slug: str | None = None,
    paired: int = 0,
) -> Any:
    """The panel settings form. ``confirm_slug``: the address change waiting for confirmation (it
    un-pairs ``paired`` kiosks)."""
    errors = errors or {}
    slug_error = errors.get("slug")
    slug_hint = (
        "The kiosk address. Lowercase letters, digits and dashes."
        if create
        else "Changing it moves the kiosk address and un-pairs this panel's kiosks (its PIN override moves "
        "with it)."
    )
    confirm: Any = ""
    if confirm_slug:
        confirm = Notice(
            Span("Change the address to /panel/" + confirm_slug + "? ", cls="notice-strong"),
            f"This un-pairs {plural(paired, 'kiosk')}: each one has to be paired again with a new code. "
            "Press “Change address” to go ahead.",
            Input(type="hidden", name="confirm_slug", value=confirm_slug),
            tone="warn",
            cls="rename-confirm",
        )
    body = Div(
        ErrorSummary((_ERROR_TARGETS.get(k), m) for k, m in errors.items()) if errors else "",
        confirm,
        TextInput(
            "name",
            label="Name",
            value=values.name,
            required=True,
            error=errors.get("name"),
            maxlength="80",
            autocomplete="off",
            data_slug_source="#f-slug" if create else None,
        ),
        Div(
            Label("Address", Span("*", cls="req", aria_hidden="true"), fr="f-slug", cls="label"),
            Div(
                Span("/panel/", cls="input-prefix", aria_hidden="true"),
                Input(
                    type="text",
                    name="slug",
                    id="f-slug",
                    value=values.slug,
                    cls="input mono-input",
                    required=True,
                    maxlength="64",
                    autocomplete="off",
                    spellcheck="false",
                    pattern=r"[a-z0-9]([a-z0-9\-]*[a-z0-9])?",  # \- : valid with the v flag browsers use
                    aria_invalid="true" if slug_error else None,
                    aria_describedby="f-slug-hint" + (" f-slug-error" if slug_error else ""),
                ),
                cls="input-group has-prefix",
            ),
            P(slug_hint, cls="hint", id="f-slug-hint"),
            P(Icon("alert-circle"), Span(slug_error), cls="field-error", id="f-slug-error")
            if slug_error
            else "",
            cls="field" + (" has-error" if slug_error else ""),
        ),
        _theme_field(values.theme),
        _access_field(values, errors, site_mode),
        Div(
            Switch("effects", label="Reduced effects", checked=values.effects, id="f-effects"),
            P("Turns off translucency and blur for slow single-board computers.", cls="hint"),
            cls="field",
        ),
        cls="form-stack",
    )
    return Form(
        Fieldset_(body, disabled=not editable),
        Div(
            Btn(
                "Create panel" if create else ("Change address" if confirm_slug else "Save settings"),
                variant="primary",
                type="submit",
                icon="plus" if create else ("arrow-right" if confirm_slug else "save"),
                cls="js-save",
            ),
            cls="form-actions",
        )
        if editable
        else "",
        id=SETTINGS_ID,
        cls="settings-form",
        method="post",
        action=action,
        hx_post=action,
        hx_target="this",
        hx_swap="outerHTML",
        hx_sync="this:drop",
        hx_disabled_elt="find .js-save",
        hx_disinherit="*",
        data_dirty_track=True if editable else None,
    )


def Fieldset_(*content: Any, disabled: bool) -> Any:
    return Fieldset(*content, disabled=disabled, cls="plain-fieldset")


# --------------------------------------------------------------------------- list page
def _access_cell(mode: PanelAuthMode | None, site_mode: PanelAuthMode, cidrs: Sequence[str] = ()) -> Any:
    effective = _effective(mode, site_mode)
    word = AUTH_MODE_LABELS[effective][0]
    everyone = effective is PanelAuthMode.ALLOWLIST and any(c.endswith("/0") for c in cidrs)
    pill = (
        StatusPill(word if not everyone else "Allowlist · everyone", tone="warn", icon="alert-triangle")
        if effective is PanelAuthMode.OPEN or everyone
        else StatusPill(
            word,
            tone="accent" if effective is PanelAuthMode.PAIRING else "off",
            icon="key-round" if effective is PanelAuthMode.PAIRING else "shield",
        )
    )
    return Div(pill, Span("site default", cls="cell-sub") if mode is None else "")


@router("/admin/panels", methods=["get"], name="admin_panels")
async def panels_page(req: Request) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)

    def load() -> tuple[list[Panel], list[PanelRecord], list[PanelTokenRecord], PanelAuthMode]:
        return (
            svc.repo.list_panels(),
            svc.repo.list_panel_records(),
            svc.repo.list_panel_tokens(),
            _site_mode(svc),
        )

    panels, records, tokens, site_mode = await run_db(load)
    ids = {r.slug: r.id for r in records}
    paired: dict[int, list[PanelTokenRecord]] = {}
    for token in tokens:
        paired.setdefault(token.panel_id, []).append(token)
    online: dict[str, int] = {}
    for conn in _kiosk_connections(svc):
        if conn.panel_slug:
            online[conn.panel_slug] = online.get(conn.panel_slug, 0) + 1
    problems: dict[str, int] = {}
    for issue in svc.controls.report.errors:
        if issue.panel_slug:
            problems[issue.panel_slug] = problems.get(issue.panel_slug, 0) + 1
    now = svc.clock.now()
    editable = can_edit(user)
    pairing = can_pair(user)
    rows = []
    for panel in panels:
        theme_word, theme_icon = THEME_LABELS[panel.theme]
        n_online = online.get(panel.slug, 0)
        kiosks = paired.get(ids.get(panel.slug, -1), [])
        main = sum(1 for p in panel.placements if p.section.value == "main")
        advanced = len(panel.placements) - main
        seen = max((t.last_seen_at or t.created_at for t in kiosks), default=None)
        if n_online:
            presence: Any = StatusPill(f"{n_online} online", tone="ok", dot=True)
        elif kiosks:
            presence = Div(
                StatusPill("Offline", tone="off", icon="wifi-off"),
                Span(f"seen {ago(seen, now)}", cls="cell-sub") if seen else "",
            )
        else:
            presence = StatusPill("No kiosk", tone="off", icon="tablet")
        n_problems = problems.get(panel.slug, 0)
        rows.append(
            [
                Div(
                    A(panel.name, href=f"/admin/panels/{panel.slug}", cls="cell-main"),
                    Code(*breakable(f"/panel/{panel.slug}"), cls="cell-sub cell-code"),
                ),
                Span(Icon(theme_icon), Span(theme_word), cls="icon-text"),
                _access_cell(panel.auth_mode, site_mode, panel.allowed_cidrs),
                Span(str(len(kiosks)), cls="tnum"),
                presence,
                Div(
                    Span(f"{main} main · {advanced} advanced", cls="muted"),
                    StatusPill(plural(n_problems, "problem"), tone="warn", icon="alert-triangle")
                    if n_problems
                    else "",
                    cls="layout-cell",
                ),
                Div(
                    Btn(
                        "Pair",
                        variant="ghost",
                        size="xs",
                        icon="key-round",
                        href=f"/admin/panels/{panel.slug}?pair=1",
                        aria_label=f"Pair a kiosk with {panel.name}",
                        title="Issue a pairing code for a kiosk of this panel",
                    )
                    if pairing
                    else "",
                    Btn(
                        "Edit" if editable else "View",
                        variant="ghost",
                        size="xs",
                        icon="pencil" if editable else "eye",
                        href=f"/admin/panels/{panel.slug}",
                        aria_label=f"{'Edit' if editable else 'View'} {panel.name}",
                    ),
                    cls="row-actions",
                ),
            ]
        )
    deleted = req.query_params.get("deleted", "")
    notices: list[Any] = []
    if deleted and is_valid_slug(deleted):
        notices.append(Notice(f"Panel “{deleted}” was deleted.", tone="ok"))
    if not editable:
        notices.append(ReadOnlyNote())
    body = (
        DataTable(
            [
                "Panel",
                "Kiosk theme",
                "Access",
                Column("Kiosks", numeric=True),
                "Online",
                "Layout",
                Column("", cls="actions"),
            ],
            rows,
            caption="Panels",
            cls="panels-table",
            caption_hidden=True,
        )
        if rows
        else EmptyState(
            "No panels yet",
            text="A panel is one wall location (/panel/<name>) with its own layout and kiosks.",
            icon="panels-top-left",
            actions=Btn("New panel", variant="primary", size="sm", icon="plus", href="/admin/panels/new")
            if editable
            else None,
        )
    )
    summary = f"{plural(len(panels), 'panel')} · {plural(sum(online.values()), 'kiosk')} online"
    return await config_page(
        req,
        user,
        "Panels",
        *notices,
        Card(body, title="All panels", sub="One per wall location", flush=True),
        active="panels",
        summary=summary,
        actions=Btn("New panel", variant="primary", icon="plus", href="/admin/panels/new")
        if editable
        else None,
    )


# --------------------------------------------------------------------------- create
@router("/admin/panels/new", methods=["get"], name="admin_panel_new")
async def panel_new_page(req: Request) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not can_edit(user):
        return await forbidden_page(
            req, user, "New panel", active="panels", back=("Back to panels", "/admin/panels")
        )
    svc = services(req)
    site_mode = await run_db(_site_mode, svc)
    form = SettingsForm(
        _Settings(), editable=True, site_mode=site_mode, action="/admin/panels/new", create=True
    )
    return await config_page(
        req,
        user,
        "New panel",
        Div(Card(form, title="Panel", sub="You can lay it out and pair kiosks next."), cls="cfg-narrow"),
        active="panels",
        summary="One wall location with its own address, layout and kiosks.",
        crumbs=(("Operate", None), ("Panels", "/admin/panels"), ("New panel", None)),
    )


@router("/admin/panels/new", methods=["post"], name="admin_panel_create")
async def panel_create(req: Request) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    form = await req.form()
    values = _settings_from_form(form)
    records, site_mode = await run_db(lambda: (svc.repo.list_panel_records(), _site_mode(svc)))
    clean, errors, _warnings = _validate_settings(
        values, taken={r.slug for r in records}, current_slug=None, site_mode=site_mode
    )
    panel: Panel | None = None
    if not errors:
        try:
            panel = Panel(
                slug=clean["slug"],
                name=clean["name"],
                theme=clean["theme"],
                auth_mode=clean["auth_mode"],
                allowed_cidrs=clean["allowed_cidrs"],
                settings={EFFECTS_SETTING: "reduced"} if clean["effects"] else {},
            )
        except ValidationError as exc:
            errors["name"] = exc.errors()[0]["msg"]
    if panel is None or errors:
        page = SettingsForm(
            values, errors=errors, editable=True, site_mode=site_mode, action="/admin/panels/new", create=True
        )
        return page, toast_trigger("Check the highlighted fields", "error")
    new_panel = panel

    def create() -> None:
        if svc.repo.get_panel_record(new_panel.slug) is not None:  # upsert would overwrite a racing create
            raise ConflictError("Another panel already uses this address")
        svc.repo.upsert_panel(new_panel)

    try:
        await run_db(create)
    except ConflictError as exc:
        return SettingsForm(
            values,
            errors={"slug": str(exc)},
            editable=True,
            site_mode=site_mode,
            action="/admin/panels/new",
            create=True,
        )
    await commit(
        req,
        user,
        action="config_changed",
        target=target_panel(panel.slug),
        detail={"what": "panel", "op": "create", "name": panel.name},
    )
    return redirect(req, f"/admin/panels/{panel.slug}?created=1")


# --------------------------------------------------------------------------- edit page
def _danger_card(data: _PanelData) -> Any:
    tokens = len(data.tokens)
    consequence = (
        f" Its {tokens} paired kiosk{'s' if tokens != 1 else ''} will be disconnected." if tokens else ""
    )
    return Card(
        Div(
            Div(
                P("Delete this panel", cls="danger-title"),
                P(f"Removes /panel/{data.panel.slug}, its layout and its kiosk pairings.", cls="hint"),
            ),
            Btn(
                "Delete panel",
                variant="danger",
                size="sm",
                icon="trash-2",
                hx_post=f"/admin/panels/{data.panel.slug}/delete",
                hx_confirm=f"Delete the panel “{data.panel.name}”?{consequence} This cannot be undone.",
                data_confirm_title="Delete panel",
                data_confirm_ok="Delete panel",
                hx_disabled_elt="this",
            ),
            cls="danger-row",
        ),
        title="Danger zone",
        cls="danger-card",
    )


def _layout_card(data: _PanelData, *, editable: bool, issues: Sequence[Issue] = ()) -> Any:
    state = state_from_panel(data.panel.placements, {c.id: c for c in data.controls})
    return Card(
        LayoutEditor(
            state,
            data.controls,
            url=f"/admin/panels/{data.panel.slug}/layout",
            editable=editable,
            issues=issues,
        ),
        title="Layout",
        sub="Ordered as on the wall panel · caps limit panel users only",
        cls="layout-card",
        flush=True,
    )


def _kiosks(req: Request, svc: Any, data: _PanelData, *, editable: bool) -> Any:
    kiosk_url, local_only = _server_url(req, svc, f"/kiosk?panel={data.panel.slug}")
    return KiosksCard(
        slug=data.panel.slug,
        tokens=data.tokens,
        online=_online_tokens(svc, data.panel.slug),
        now=svc.clock.now(),
        editable=editable,
        mode=_effective(data.panel.auth_mode, data.site_mode),
        kiosk_url=kiosk_url,
        local_only=local_only,
    )


@router("/admin/panels/{slug}", methods=["get"], name="admin_panel")
async def panel_page(req: Request, slug: str) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug):
        return not_found(req, user, what="panel")
    svc = services(req)
    data = await run_db(_load, svc, slug)
    if data is None:
        return not_found(req, user, what="panel")
    editable = can_edit(user)
    pairing = can_pair(user)
    panel = data.panel
    mode = _effective(panel.auth_mode, data.site_mode)
    online = len(_kiosk_connections(svc, slug))
    notices: list[Any] = []
    if req.query_params.get("created"):
        notices.append(Notice("Panel created. Add controls to its layout, then pair a kiosk.", tone="ok"))
    if req.query_params.get("saved"):
        notices.append(Notice("Panel settings saved. Kiosks showing this panel were updated.", tone="ok"))
    if not editable:
        notices.append(ReadOnlyNote())
    settings = SettingsForm(
        _settings_of(panel),
        editable=editable,
        site_mode=data.site_mode,
        action=f"/admin/panels/{slug}/settings",
    )
    actions = (
        Btn("Open panel", icon="arrow-right", href=f"/panel/{slug}", target="_blank", rel="noopener"),
        Btn(
            "Pair a kiosk",
            # open and allowlist panels need no pairing (their kiosks start at the address in the
            # Kiosks card): pairing stays available, for switching to Pairing later, but not pushed
            variant="primary" if mode is PanelAuthMode.PAIRING else "secondary",
            icon="key-round",
            hx_post=f"/admin/panels/{slug}/pair",
            hx_target="#pair-dialog",
            hx_swap="innerHTML",
            hx_disabled_elt="this",
        )
        if pairing
        else "",
    )
    pair_now: Any = ""
    if pairing and req.query_params.get("pair") == "1":  # from "Pair": issue a code once loaded
        pair_now = Div(
            hidden=True,
            hx_post=f"/admin/panels/{slug}/pair",
            hx_trigger="load",
            hx_target="#pair-dialog",
            hx_swap="innerHTML",
            data_pair_auto=True,
        )
    summary = f"/panel/{slug} · {plural(len(data.tokens), 'kiosk')} paired · {online} online"
    return await config_page(
        req,
        user,
        panel.name,
        *notices,
        Div(
            Div(_layout_card(data, editable=editable, issues=_panel_issues(svc, slug)), cls="cfg-col"),
            Div(
                Card(settings, title="Settings", cls="settings-card"),
                _kiosks(req, svc, data, editable=pairing),
                _danger_card(data) if editable else "",
                cls="cfg-col",
            ),
            cls="cfg-grid",
        ),
        Dialog(id="pair-dialog", cls="dialog pair-dialog", aria_labelledby="pair-title"),
        pair_now,
        active="panels",
        summary=summary,
        actions=actions,
        crumbs=(("Operate", None), ("Panels", "/admin/panels"), (panel.name, None)),
    )


@router("/admin/panels/{slug}/settings", methods=["post"], name="admin_panel_settings")
async def panel_settings(req: Request, slug: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug):
        return not_found(req, user, what="panel")
    svc = services(req)
    data = await run_db(_load, svc, slug)
    if data is None:
        return not_found(req, user, what="panel")
    form = await req.form()
    values = _settings_from_form(form)
    records = await run_db(svc.repo.list_panel_records)
    clean, errors, warnings = _validate_settings(
        values, taken={r.slug for r in records}, current_slug=slug, site_mode=data.site_mode
    )
    action = f"/admin/panels/{slug}/settings"
    if errors:
        return (
            SettingsForm(values, errors=errors, editable=True, site_mode=data.site_mode, action=action),
            toast_trigger("Check the highlighted fields", "error"),
        )
    settings = {k: v for k, v in data.panel.settings.items() if k != EFFECTS_SETTING}
    if clean["effects"]:
        settings[EFFECTS_SETTING] = "reduced"
    updated = Panel.model_validate(
        {
            **data.panel.model_dump(mode="json"),
            "slug": clean["slug"],
            "name": clean["name"],
            "theme": clean["theme"],
            "auth_mode": clean["auth_mode"],
            "allowed_cidrs": list(clean["allowed_cidrs"]),
            "settings": settings,
        }
    )
    renamed = updated.slug != slug
    if renamed and data.tokens and text_field(form, "confirm_slug", max_len=80) != updated.slug:
        return (
            SettingsForm(
                values,
                editable=True,
                site_mode=data.site_mode,
                action=action,
                confirm_slug=updated.slug,
                paired=len(data.tokens),
            ),
            toast_trigger("Confirm the address change: it un-pairs this panel's kiosks", "warning"),
        )

    def write() -> int:
        """Returns how many PIN overrides moved to the new address."""
        if not renamed:
            svc.repo.upsert_panel(updated)
            return 0
        if svc.repo.get_panel_record(updated.slug) is not None:  # upsert would overwrite that panel
            raise ConflictError("Another panel already uses this address")
        pins = [pin for pin in svc.repo.list_pins() if pin.panel_id == data.record.id]
        new_id = svc.repo.upsert_panel(updated)  # first: if this fails, nothing was revoked or lost
        for pin in pins:
            svc.repo.set_pin(pin_hash=pin.pin_hash, panel_id=new_id, label=pin.label)
        svc.auth.panels.revoke_panel(slug)  # closes the paired kiosks' sockets (4401)
        svc.repo.delete_panel(slug)  # cascades to the old placements, tokens, PINs and codes
        return len(pins)

    try:
        moved_pins = await run_db(write)
    except ConflictError as exc:
        errors = {"slug": str(exc)}
        return SettingsForm(values, errors=errors, editable=True, site_mode=data.site_mode, action=action)
    before = (_effective(data.panel.auth_mode, data.site_mode), data.panel.allowed_cidrs)
    after = (_effective(updated.auth_mode, data.site_mode), updated.allowed_cidrs)
    if renamed:
        await svc.hub.close_panel(slug)  # open/allowlist sockets of the old address
    elif after != before:
        await svc.hub.close_panel(slug, keep=_still_admitted(*after))
    detail: dict[str, Any] = {
        "what": "panel",
        "op": "settings",
        "name": updated.name,
        "theme": updated.theme.value,
        "auth_mode": updated.auth_mode.value if updated.auth_mode else None,
    }
    if renamed:
        detail["renamed_from"] = slug
        detail["pins_moved"] = moved_pins
    await commit(req, user, action="config_changed", target=target_panel(updated.slug), detail=detail)
    if renamed or updated.name != data.panel.name:
        return redirect(req, f"/admin/panels/{updated.slug}?saved=1")  # the title and URL changed
    message, kind = "Panel settings saved", "success"
    if warnings:
        message, kind = f"Saved · {warnings[0]}", "warning"
    return (
        SettingsForm(_settings_of(updated), editable=True, site_mode=data.site_mode, action=action),
        toast_trigger(message, kind),  # type: ignore[arg-type]
    )


@router("/admin/panels/{slug}/layout", methods=["post"], name="admin_panel_layout")
async def panel_layout(req: Request, slug: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug):
        return not_found(req, user, what="panel")
    svc = services(req)
    data = await run_db(_load, svc, slug)
    if data is None:
        return not_found(req, user, what="panel")
    form = await req.form()
    url = f"/admin/panels/{slug}/layout"
    controls = {c.id: c for c in data.controls}
    state = parse_rows(form, controls)
    op = text_field(form, "op", max_len=40)
    live_issues = _panel_issues(svc, slug)
    if op:
        state, focus, notice = apply_op(state, op)
        return LayoutEditor(
            state,
            data.controls,
            url=url,
            editable=True,
            focus=focus,
            dirty=True,
            notice=notice,
            issues=live_issues,
        )
    placements, ok = placements_from_state(state, controls, data.panel.placements)
    error_count = sum(1 for rows in state.values() for row in rows if row.errors)
    if ok:
        try:
            updated = Panel.model_validate(
                {
                    **data.panel.model_dump(mode="json"),
                    "placements": [p.model_dump(mode="json") for p in placements],
                }
            )
            site = await run_db(svc.repo.load_site)
            SiteConfig.model_validate(
                {
                    **site.model_dump(mode="json"),
                    "panels": [
                        (updated if p.slug == slug else p).model_dump(mode="json") for p in site.panels
                    ],
                }
            )
        except ValidationError as exc:
            message = exc.errors()[0]["msg"]
            return (
                LayoutEditor(
                    state,
                    data.controls,
                    url=url,
                    editable=True,
                    dirty=True,
                    error_count=1,
                    issues=live_issues,
                ),
                toast_trigger(f"Layout not saved: {message}", "error"),
            )
        try:
            await run_db(svc.repo.upsert_panel, updated)
        except ConflictError as exc:
            return (
                LayoutEditor(state, data.controls, url=url, editable=True, dirty=True, issues=live_issues),
                toast_trigger(f"Layout not saved: {exc}", "error"),
            )
        report = await commit(
            req,
            user,
            action="config_changed",
            target=target_panel(slug),
            detail={
                "what": "panel",
                "op": "layout",
                "main": [p.control for p in updated.placements if p.section.value == "main"],
                "advanced": [p.control for p in updated.placements if p.section.value == "advanced"],
            },
        )
        fresh = state_from_panel(updated.placements, controls)
        issues = [i for i in report.issues if i.panel_slug == slug]
        panel_errors = [i for i in report.errors if i.panel_slug == slug]
        message = (
            "Layout saved · kiosks reload"
            if not panel_errors
            else f"Saved with a problem: {panel_errors[0].message}"
        )
        return (
            LayoutEditor(fresh, data.controls, url=url, editable=True, issues=issues),
            toast_trigger(message, "success" if not panel_errors else "warning"),
        )
    return (
        LayoutEditor(
            state,
            data.controls,
            url=url,
            editable=True,
            dirty=True,
            error_count=error_count,
            issues=live_issues,
        ),
        toast_trigger("Layout not saved: fix the highlighted rows", "error"),
    )


# --------------------------------------------------------------------------- kiosks
@router("/admin/panels/{slug}/pair", methods=["post"], name="admin_panel_pair")
async def panel_pair(req: Request, slug: str) -> Any:
    user = await guard(req, PAIR)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug):
        return not_found(req, user, what="panel")
    svc = services(req)
    data = await run_db(_load, svc, slug)
    if data is None:
        return not_found(req, user, what="panel")
    code, expires_at = await run_db(svc.auth.panels.issue_pairing_code, slug, created_by=user.user_id)
    now = svc.clock.now()
    ttl = max(0, round((expires_at - now).total_seconds()))
    svc.audit.record(
        "pairing_code_issued",
        actor_type=ActorType.USER,
        actor_id=user.username,
        target=target_panel(slug),
        detail={"expires_at": expires_at.isoformat()},
        ip=client_ip(req),
    )
    pair_url, local_only = _pair_url(req, svc)
    return PairDialogBody(
        panel_name=data.panel.name,
        slug=slug,
        code=code,
        ttl_seconds=ttl,
        issued_at=now.timestamp(),
        pair_url=pair_url,
        mode=_effective(data.panel.auth_mode, data.site_mode),
        local_only=local_only,
    )


@router("/admin/panels/{slug}/pair/cancel", methods=["post"], name="admin_panel_pair_cancel")
async def panel_pair_cancel(req: Request, slug: str) -> Any:
    """The pair dialog was closed without a pairing: burn the panel's unused code."""
    user = await guard(req, PAIR)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug):
        return not_found(req, user, what="panel")
    svc = services(req)
    record = await run_db(svc.repo.get_panel_record, slug)
    if record is None:
        return not_found(req, user, what="panel")
    await cancel_pairing_codes(svc, req, user, record.id, record.slug)
    return Response(status_code=204)


@router("/admin/panels/{slug}/kiosks", methods=["get"], name="admin_panel_kiosks")
async def panel_kiosks(req: Request, slug: str) -> Any:
    user = await guard(req, VIEW)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug):
        return not_found(req, user, what="panel")
    svc = services(req)
    data = await run_db(_load, svc, slug)
    if data is None:
        return not_found(req, user, what="panel")
    card = _kiosks(req, svc, data, editable=can_pair(user))
    try:
        since = float(req.query_params.get("since", ""))
    except ValueError:
        return card
    if any(t.created_at.timestamp() >= since for t in data.tokens):
        return card, PairedNotice()
    outstanding = await run_db(svc.repo.list_pairing_codes, panel_id=data.record.id, outstanding_only=True)
    if not outstanding:  # expired, burned after wrong attempts, or replaced: 286 stops the poller
        return FtResponse((card, PairEndedNotice()), status_code=286)
    return card


@router("/admin/panels/{slug}/tokens/{token_id}/revoke", methods=["post"], name="admin_panel_revoke")
async def panel_revoke(req: Request, slug: str, token_id: str) -> Any:
    user = await guard(req, PAIR)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug) or not _TOKEN_ID_RE.fullmatch(token_id):
        return not_found(req, user, what="panel")
    svc = services(req)
    data = await run_db(_load, svc, slug)
    token = await run_db(svc.repo.get_panel_token, token_id)
    if data is None or token is None or token.panel_id != data.record.id:
        return not_found(req, user, what="panel")
    revoked = await run_db(svc.auth.panels.revoke_token, token_id)
    if revoked:
        svc.audit.record(
            "panel_revoked",
            actor_type=ActorType.USER,
            actor_id=user.username,
            target=target_panel(slug),
            detail={"token_id": token_id},
            ip=client_ip(req),
        )
    data = await run_db(_load, svc, slug)
    if data is None:
        return not_found(req, user, what="panel")
    message = ("Kiosk revoked and disconnected", "success") if revoked else ("Already revoked", "info")
    return _kiosks(req, svc, data, editable=True), toast_trigger(message[0], message[1])  # type: ignore[arg-type]


@router("/admin/panels/{slug}/delete", methods=["post"], name="admin_panel_delete")
async def panel_delete(req: Request, slug: str) -> Any:
    user = await guard(req, EDIT)
    if not isinstance(user, UserSession):
        return user
    if not is_valid_slug(slug):
        return not_found(req, user, what="panel")
    svc = services(req)
    data = await run_db(_load, svc, slug)
    if data is None:
        return not_found(req, user, what="panel")

    def write() -> list[str]:
        revoked = svc.auth.panels.revoke_panel(slug)  # closes the kiosks' sockets (4401)
        svc.repo.delete_panel(slug)
        return revoked

    revoked = await run_db(write)
    await svc.hub.close_panel(slug)  # open / allowlisted sockets too
    await commit(
        req,
        user,
        action="config_changed",
        target=target_panel(slug),
        detail={"what": "panel", "op": "delete", "name": data.panel.name, "revoked": len(revoked)},
    )
    return redirect(req, f"/admin/panels?deleted={slug}")
