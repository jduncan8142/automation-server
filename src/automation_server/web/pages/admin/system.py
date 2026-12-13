"""``/admin/system``: version, storage, drivers, backups and seeds.

Architecture §5.2, §6.4, §8.3, §8.5, §9.4, §11.5.

The page is health (``status.view``: operators see it read-only); every action needs ``config.edit``
and the backup every admin permission, and the page only offers what the viewer may do.

- **Facts**: version and build, uptime, Python and platform, the data directory, the database size
  (main file plus write-ahead log, which holds recent writes until a checkpoint), schema version and
  the backups directory; the driver registry (built-in and plugin kinds, the devices using each and
  their health).
- **Download backup** (``POST``; admins only: it needs ``config.edit``, ``users.manage`` **and**
  ``security.manage``, because the file holds every password and PIN hash): a fresh SQLite online
  backup (``Database.backup_to``) written to a private temp directory in the data dir, streamed, then
  deleted; audited ``backup_downloaded``.
- **Export seed** (``POST``): the site configuration as seed TOML (no secret values); audited
  ``seed_exported``.
- **Import seed**: upload or paste TOML → parse + the full §6.4 validation with the driver registry
  (errors refuse it; warnings are listed) → a **diff preview** of devices, controls and panels added,
  changed (field: old → new) and removed, with security-relevant changes listed and needing a ticked
  acknowledgement (``seed_diff``) → "Replace configuration" (confirmed) →
  ``seed.import_site(replace=True)`` → ``ControlService.reload()``; audited ``seed_imported`` (with the
  from/to values of panel access fields and device endpoints), written even when the reload fails. The
  confirm step re-parses and re-validates the text and refuses when the configuration changed since the
  preview (``seed_diff.fingerprint``). Removed panels lose their pairing, their elevations, their PIN
  lockouts and their sockets (4401); panels whose access mode or allowlist changed lose their
  elevations and their sockets reconnect (1012) to re-authorize. Panel ids can be reused by a later
  panel, so nothing keyed by a removed panel's id may outlive it.
- **Validation report**: the same report as the Dashboard's integrity card (``admin._validation``):
  the live report (``ControlService.report``, with runtime device and binding errors), or the last
  check of the saved configuration while it is current. "Check stored config" is the Dashboard's "Run
  validation" (``_validation.run_check``): it validates what is saved against the running drivers,
  applies **nothing** (saved changes that are not live yet are a warning) and is audited
  ``validation_run``.
- **Restart all drivers** (``ControlService.restart_device`` for every device; one failing restart does
  not stop the others; audited ``devices_restarted`` with any failures).
"""

from __future__ import annotations

import logging
import os
import platform
import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import anyio
from fasthtml.common import (
    H3,
    Code,
    Del,
    Details,
    Div,
    Form,
    Input,
    Ins,
    Label,
    Li,
    P,
    Span,
    Strong,
    Summary,
    Textarea,
    Ul,
)
from fasthtml.core import APIRouter as UIRouter
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import FileResponse, Response

from automation_server import __version__
from automation_server.auth.guards import NO_STORE
from automation_server.auth.permissions import Permission, has_permission
from automation_server.auth.sessions import UserSession
from automation_server.core.issues import Issue
from automation_server.core.model import PanelAuthMode, SiteConfig
from automation_server.core.validate import ValidationReport, validate_site
from automation_server.db import seed
from automation_server.db.migrations import SCHEMA_VERSION
from automation_server.db.repo import ConflictError
from automation_server.drivers.base import Health
from automation_server.drivers.registry import BUILTIN_DRIVERS, UnknownDriver
from automation_server.live.protocol import CLOSE_UNAUTHORIZED
from automation_server.services import Services, services
from automation_server.web.components.forms import Checkbox, TextArea
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card, HealthPill, StatusPill
from automation_server.web.components.tables import DataTable
from automation_server.web.pages.admin._system.common import (
    When,
    audit,
    duration_text,
    guard,
    guard_async,
    hx_done,
    local_text,
    plural,
    shell,
)
from automation_server.web.pages.admin._system.seed_diff import Change, SiteDiff, diff_sites, fingerprint
from automation_server.web.pages.admin._system.ui import Callout, KeyValues, StatTile, confirm
from automation_server.web.pages.admin._validation import SavedCheck, current_check, run_check, shown_report

__all__ = ["MAX_SEED_BYTES", "bytes_text", "router"]

router = UIRouter()
log = logging.getLogger(__name__)

PAGE: Final = "/admin/system"
MAX_SEED_BYTES: Final = 1_048_576
BACKUP_PERMISSIONS: Final = (Permission.CONFIG_EDIT, Permission.USERS_MANAGE, Permission.SECURITY_MANAGE)


def bytes_text(size: int) -> str:
    """``812 B``, ``48 KB``, ``2.4 MB``."""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    if size < 1024**3:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{size / 1024**3:.2f} GB"


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


# --------------------------------------------------------------------------- model
@dataclass(frozen=True, slots=True)
class DriverRow:
    kind: str
    builtin: bool
    implementation: str
    devices: tuple[tuple[str, str, Health], ...]
    """``(device id, name, health)``."""


@dataclass(frozen=True, slots=True)
class SystemModel:
    now: datetime
    build: str
    started_at: datetime
    uptime_s: float
    data_dir: Path
    config_path: Path
    db_path: Path
    db_bytes: int
    wal_bytes: int
    schema: int
    backup_dir: Path
    backups: int
    newest_backup: datetime | None
    drivers: tuple[DriverRow, ...]
    report: ValidationReport
    """What the validation card shows (``_validation.shown_report``, like the Dashboard)."""
    check: SavedCheck | None
    """The last check of the saved configuration while it is current."""
    site: SiteConfig
    can_backup: bool
    can_edit: bool
    """``config.edit``: seed export/import, restart, validation."""

    @property
    def db_total(self) -> int:
        """The database's size on disk: the main file plus the write-ahead log."""
        return self.db_bytes + self.wal_bytes


def _drivers(svc: Services) -> tuple[DriverRow, ...]:
    registry = svc.devices.registry
    health = svc.controls.health()
    rows = []
    for kind in registry.kinds():
        try:
            cls = registry.get(kind)
            implementation = f"{cls.__module__}.{cls.__qualname__}"
        except UnknownDriver as exc:
            implementation = f"cannot be loaded: {exc}"
        devices = tuple(
            (d.id, d.name, health[d.id].status if d.id in health else Health.UNKNOWN)
            for d in svc.controls.site.devices
            if d.driver == kind
        )
        rows.append(DriverRow(kind, kind in BUILTIN_DRIVERS, implementation, devices))
    return tuple(rows)


def load_model(svc: Services, me: UserSession) -> SystemModel:
    """Everything the page shows (sync: file system and DB)."""
    settings = svc.settings
    backups = sorted(settings.backup_dir.glob("app-*.db")) if settings.backup_dir.is_dir() else []
    newest = max((p.stat().st_mtime for p in backups), default=None)
    db_path = settings.db_path
    return SystemModel(
        now=svc.clock.now(),
        build=svc.build,
        started_at=datetime.fromtimestamp(svc.started_at, UTC),
        uptime_s=svc.uptime(),
        data_dir=settings.data_dir,
        config_path=settings.config_path,
        db_path=db_path,
        db_bytes=_size(db_path),
        wal_bytes=_size(db_path.with_name(db_path.name + "-wal")),
        schema=svc.db.user_version(),
        backup_dir=settings.backup_dir,
        backups=len(backups),
        newest_backup=datetime.fromtimestamp(newest, UTC) if newest is not None else None,
        drivers=_drivers(svc),
        report=shown_report(svc),
        check=current_check(svc),
        site=svc.controls.site,
        can_backup=all(has_permission(me.role, p) for p in BACKUP_PERMISSIONS),
        can_edit=has_permission(me.role, Permission.CONFIG_EDIT),
    )


async def _model(req: Request, me: UserSession) -> SystemModel:
    return await anyio.to_thread.run_sync(load_model, services(req), me)


# --------------------------------------------------------------------------- cards
def StatsStrip(model: SystemModel) -> Any:
    schema_note = "" if model.schema == SCHEMA_VERSION else f" (code expects v{SCHEMA_VERSION})"
    return Div(
        StatTile(
            "Version",
            f"v{__version__}",
            sub=f"Build {model.build}" if model.build != __version__ else "Release build",
            icon="cpu",
        ),
        StatTile(
            "Uptime", duration_text(model.uptime_s), sub=f"Since {local_text(model.started_at)}", icon="timer"
        ),
        StatTile(
            "Python",
            platform.python_version(),
            sub=f"{platform.system()} {platform.machine()}".strip(),
            icon="server",
        ),
        StatTile(
            "Database",
            bytes_text(model.db_total),
            sub=f"Schema v{model.schema}{schema_note} · log {bytes_text(model.wal_bytes)}",
            icon="save",
            tone="warn" if schema_note else None,
            title=f"Main file {bytes_text(model.db_bytes)}, write-ahead log {bytes_text(model.wal_bytes)}",
        ),
        cls="sys-stats sys-stats-4",
    )


def _action_row(icon: str, title: str, text: str, action: Any) -> Any:
    return Div(
        Span(Icon(icon), cls="sys-action-icon", aria_hidden="true"),
        Div(Strong(title), P(text, cls="sys-meta")),
        Div(action, cls="sys-action-btn"),
        cls="sys-action",
    )


def _admins_only() -> Any:
    return StatusPill("Admins only", tone="off", icon="lock")


def BackupCard(model: SystemModel) -> Any:
    backup = (
        Form(
            Btn("Download backup", variant="primary", icon="download", type="submit"),
            method="post",
            action=f"{PAGE}/backup",
        )
        if model.can_backup
        else _admins_only()
    )
    export = (
        Form(
            Btn("Export seed", icon="download", type="submit"),
            method="post",
            action=f"{PAGE}/seed/export",
        )
        if model.can_edit
        else _admins_only()
    )
    return Card(
        _action_row(
            "save",
            "Database backup",
            "A consistent copy of the whole database: users with their password and PIN hashes, the "
            "configuration and the audit log. Store it somewhere private.",
            backup,
        ),
        _action_row(
            "download",
            "Export seed",
            "The site configuration (devices, controls, panels) as TOML, for git or another server. "
            "Secret values are never included." + (" Import one below." if model.can_edit else ""),
            export,
        ),
        title="Backup and seed",
        sub="Downloads are audited",
        cls="sys-card sys-actions-card",
    )


def _in_data_dir(model: SystemModel, path: Path) -> str:
    """``app.db`` for a file inside the data directory, else the absolute path."""
    try:
        return str(path.relative_to(model.data_dir))
    except ValueError:
        return str(path)


def ServerCard(model: SystemModel) -> Any:
    backups = (
        Span(f"{model.backups} · newest ", When(model.newest_backup, model.now))
        if model.backups
        else Span("None yet", cls="faint")
    )
    return Card(
        KeyValues(
            (
                ("Data directory", Code(str(model.data_dir))),
                ("Instance config", Code(_in_data_dir(model, model.config_path))),
                (
                    "Database file",
                    Span(
                        Code(_in_data_dir(model, model.db_path)),
                        f" · {bytes_text(model.db_total)} with its log",
                    ),
                ),
                (f"Backups in {_in_data_dir(model, model.backup_dir)}/", backups),
                ("Started", Span(local_text(model.started_at, seconds=True), cls="tnum")),
                ("Platform", platform.platform(terse=True)),
                (
                    "Site",
                    f"{plural(len(model.site.devices), 'device')} · "
                    f"{plural(len(model.site.controls), 'control')} · "
                    f"{plural(len(model.site.panels), 'panel')}",
                ),
                ("Process", f"PID {os.getpid()} · one worker"),
            ),
            cls="sys-kv-grid",
        ),
        title="Server",
        sub=f"automation-server {__version__} · nightly backups keep the last 14",
        cls="sys-card",
    )


def _worst(devices: tuple[tuple[str, str, Health], ...]) -> Health | None:
    return max((h for *_, h in devices), key=lambda h: h.severity, default=None)


def DriversCard(model: SystemModel, *, oob: bool = False) -> Any:
    rows = []
    for row in model.drivers:
        worst = _worst(row.devices)
        used = ", ".join(name for _, name, _ in row.devices) or "Not used"
        rows.append(
            [
                Div(
                    Span(row.kind, cls="cell-main mono"),
                    Span(row.implementation.rpartition(".")[2], cls="cell-sub", title=row.implementation),
                    Span(used, cls="cell-sub sys-phone-only"),  # phones hide the Devices column
                ),
                StatusPill("Built-in", tone="off")
                if row.builtin
                else StatusPill("Plugin", tone="accent", icon="zap"),
                Div(
                    *(Span(name, cls="sys-device", title=device_id) for device_id, name, _ in row.devices),
                    cls="sys-devices",
                )
                if row.devices
                else Span("Not used", cls="faint"),
                HealthPill(worst) if worst is not None else Span("—", cls="faint"),
            ]
        )
    return Card(
        DataTable(
            ["Driver", "Source", "Devices", "Health"],
            rows,
            caption="Driver registry",
            caption_hidden=True,
            empty="No drivers registered",
            cls="sys-drivers-table",
        ),
        title="Drivers",
        sub=f"{plural(len(model.drivers), 'kind')} registered",
        actions=Btn(
            "Restart all",
            size="sm",
            icon="refresh-cw",
            hx_post=f"{PAGE}/drivers/restart",
            hx_target="#drivers-card",
            hx_swap="outerHTML",
            hx_disabled_elt="this",
            **confirm(
                "Restart every device driver? Each reconnects at once; control states are re-read.",
                ok="Restart",
                tone="primary",
            ),
        )
        if model.can_edit
        else None,
        flush=True,
        id="drivers-card",
        cls="sys-card",
        hx_swap_oob="true" if oob else None,
    )


def _issue(issue: Issue) -> Any:
    about = [
        (label, value)
        for label, value in (
            ("control", issue.control_id),
            ("device", issue.device_id),
            ("panel", issue.panel_slug),
        )
        if value
    ]
    return Li(
        StatusPill("Error", tone="danger", icon="x-circle")
        if issue.is_error
        else StatusPill("Warning", tone="warn", icon="alert-triangle"),
        Div(
            P(issue.message, cls="sys-issue-text"),
            Div(
                Code(issue.code),
                *(Span(f"{k} {v}", cls="sys-issue-tag") for k, v in about),
                cls="sys-issue-meta",
            ),
        ),
        cls="sys-issue",
    )


def ValidationCard(model: SystemModel, *, oob: bool = False) -> Any:
    """The validation report the Dashboard shows too: the live one, or the last check of the saved
    configuration while it is current (see the module docstring)."""
    report, saved = model.report, model.check
    errors, warnings = report.errors, report.warnings
    notes: list[Any] = []
    if saved is not None and saved.load_error:
        notes.append(
            Callout(
                f"The saved configuration cannot be loaded ({saved.load_error}); "
                "the server keeps running the current one.",
                tone="danger",
                title="Load failed",
            )
        )
    body: Any
    if not report.issues and not notes:
        body = Div(
            *notes,
            Callout(
                "Every device, control, binding and panel checks out.", tone="ok", title="No problems found"
            ),
            cls="sys-card-pad sys-stack",
        )
    else:
        body = Div(
            Div(*notes, cls="sys-card-pad") if notes else "",
            Ul(*(_issue(i) for i in [*errors, *warnings]), cls="sys-issues", role="list"),
        )
    pill = (
        StatusPill("Load failed", tone="danger", icon="x-circle")
        if notes
        else StatusPill(
            f"{len(errors)} error{'s' if len(errors) != 1 else ''}", tone="danger", icon="x-circle"
        )
        if errors
        else StatusPill(
            f"{len(warnings)} warning{'s' if len(warnings) != 1 else ''}", tone="warn", icon="alert-triangle"
        )
        if warnings
        else StatusPill("Valid", tone="ok", icon="check-circle")
    )
    check = (
        Btn(
            "Check stored config",
            size="sm",
            icon="refresh-cw",
            hx_post=f"{PAGE}/validate",
            hx_target="#validation-card",
            hx_swap="outerHTML",
            hx_disabled_elt="this",
            title="Validate the saved configuration without applying anything",
        )
        if model.can_edit
        else ""
    )
    return Card(
        body,
        title="Validation",
        sub=f"Stored config checked {local_text(datetime.fromtimestamp(saved.at, UTC))[-5:]}, nothing applied"
        if saved is not None
        else "Live configuration",
        actions=Div(pill, check, cls="sys-card-tools"),
        flush=True,
        id="validation-card",
        cls="sys-card",
        hx_swap_oob="true" if oob else None,
    )


def SeedCard(result: Any = None) -> Any:
    return Card(
        Form(
            Div(
                Label(
                    Span(Icon("upload"), cls="sys-drop-icon", aria_hidden="true"),
                    Span(
                        Strong("Choose a seed file"),
                        Span(" or drop it here", cls="muted"),
                        cls="sys-drop-text",
                    ),
                    Span("TOML, up to 1 MB", cls="sys-drop-hint", data_file_name=True),
                    Input(
                        type="file",
                        name="file",
                        accept=".toml,text/plain,application/toml",
                        cls="sys-drop-input",
                    ),
                    cls="sys-drop",
                ),
                Details(
                    Summary("Paste TOML instead"),
                    TextArea(
                        "text",
                        label="Seed TOML",
                        rows=10,
                        hint="Used when no file is chosen.",
                        id="seed-text",
                        spellcheck="false",
                        placeholder='[devices.console]\nname = "Mixing console"\ndriver = "x32.osc"\n…',
                    ),
                    cls="sys-paste",
                ),
                cls="sys-seed-inputs",
            ),
            Div(
                P(
                    "Nothing changes until you confirm. Users, sessions, settings and the audit log are "
                    "kept; panels keep their pairing unless they are removed.",
                    cls="sys-form-note",
                ),
                Btn("Preview changes", variant="primary", type="submit", icon="eye"),
                cls="form-actions",
            ),
            method="post",
            action=f"{PAGE}/seed/preview",
            hx_post=f"{PAGE}/seed/preview",
            hx_encoding="multipart/form-data",
            hx_target="#seed-result",
            hx_swap="outerHTML",
            hx_sync="this:replace",
            hx_disabled_elt="find button[type=submit]",
            cls="sys-form",
        ),
        result if result is not None else Div(id="seed-result"),
        title="Import a seed",
        sub="Replace devices, controls and panels from TOML",
        id="seed-card",
        cls="sys-card",
    )


_SIGNS: Final = {"added": "+", "changed": "~", "removed": "−"}
_VALUE_ERROR: Final = "Value error, "


def _field_list(change: Change) -> Any:
    """``name: old → new`` per changed field (``main layout`` and the like without values)."""
    items = []
    for field in change.changes:
        if field.old is None and field.new is None:
            items.append(Li(Span(field.name, cls="sys-diff-field")))
            continue
        items.append(
            Li(
                Span(field.name, cls="sys-diff-field"),
                Del(field.text(field.old), cls="sys-diff-old"),
                Span("→", cls="sys-diff-arrow", aria_hidden="true"),
                Ins(field.text(field.new), cls="sys-diff-new"),
            )
        )
    return Ul(*items, cls="sys-diff-fields", role="list")


def _diff_groups(diff: SiteDiff) -> list[Any]:
    out = []
    for title, changes in diff.groups():
        if not changes:
            continue
        out.append(
            Div(
                H3(title, Span(str(len(changes)), cls="badge"), cls="sys-diff-title"),
                Ul(
                    *(
                        Li(
                            Span(_SIGNS[c.kind], cls="sys-diff-sign", aria_hidden="true"),
                            Span(c.kind, cls="sr-only"),
                            Span(Span(c.label, cls="sys-diff-label"), Code(c.ident), cls="sys-diff-name"),
                            _field_list(c) if c.changes else "",
                            cls=f"sys-diff-row is-{c.kind}",
                        )
                        for c in changes
                    ),
                    cls="sys-diff-list",
                    role="list",
                ),
                cls="sys-diff-group",
            )
        )
    return out


def _counts(diff: SiteDiff) -> Any:
    counts = diff.counts()
    return Div(
        Span(f"+{counts['added']} added", cls="sys-count-chip is-added"),
        Span(f"~{counts['changed']} changed", cls="sys-count-chip is-changed"),
        Span(f"−{counts['removed']} removed", cls="sys-count-chip is-removed"),
        cls="sys-diff-counts",
    )


def SeedProblems(errors: list[str], warnings: list[str] | None = None) -> Any:
    shown = errors[:40]
    more = len(errors) - len(shown)
    return Div(
        Callout(
            Ul(*(Li(e) for e in shown), *([Li(f"…and {more} more")] if more else []), cls="sys-problem-list"),
            tone="danger",
            title=f"This seed can't be imported ({len(errors)} problem{'s' if len(errors) != 1 else ''})",
        ),
        _warnings(warnings or []),
        id="seed-result",
        cls="sys-seed-result",
    )


def _warnings(warnings: list[str]) -> Any:
    if not warnings:
        return ""
    return Callout(
        Ul(*(Li(w) for w in warnings[:40]), cls="sys-problem-list"),
        tone="warn",
        title=f"{len(warnings)} warning{'s' if len(warnings) != 1 else ''} (the seed can still be imported)",
    )


def SeedPreview(
    diff: SiteDiff, warnings: list[str], text: str, base: str, *, ack_error: str | None = None
) -> Any:
    if diff.empty:
        return Div(
            Callout("The seed matches the current configuration.", tone="ok", title="No changes"),
            _warnings(warnings),
            id="seed-result",
            cls="sys-seed-result",
        )
    counts = diff.counts()
    total = sum(counts.values())
    risks = (
        Div(
            Callout(
                Ul(*(Li(r) for r in diff.risks), cls="sys-problem-list"),
                tone="danger",
                title="Review these security changes",
            ),
            Checkbox(
                "ack",
                label="I have reviewed these changes and want them",
                value="1",
                error=ack_error,
                form="seed-import",
                id="seed-ack",
            ),
            cls="sys-risks",
        )
        if diff.risks
        else ""
    )
    return Div(
        Div(Strong("Preview"), _counts(diff), cls="sys-diff-head"),
        Div(*_diff_groups(diff), cls="sys-diff"),
        _warnings(warnings),
        risks,
        Div(
            P(
                "Devices whose settings change restart; panels whose layout changes reload.",
                cls="sys-form-note",
            ),
            Btn(
                "Cancel",
                variant="ghost",
                hx_get=f"{PAGE}/seed/cancel",
                hx_target="#seed-result",
                hx_swap="outerHTML",
            ),
            Form(
                Textarea(text, name="seed", hidden=True, aria_hidden="true", tabindex="-1"),
                Input(type="hidden", name="base", value=base),
                Btn("Replace configuration", variant="danger", type="submit", icon="upload"),
                method="post",
                action=f"{PAGE}/seed/import",
                hx_post=f"{PAGE}/seed/import",
                hx_encoding="multipart/form-data",
                hx_target="#seed-result",
                hx_swap="outerHTML",
                hx_sync="this:drop",
                hx_disabled_elt="find button[type=submit]",
                id="seed-import",
                cls="sys-inline-form",
                **confirm(
                    f"Replace the site configuration? {total} change{'s' if total != 1 else ''} will be "
                    "applied at once.",
                    ok="Replace",
                ),
            ),
            cls="form-actions sys-confirm-bar",
        ),
        id="seed-result",
        cls="sys-seed-result",
    )


# --------------------------------------------------------------------------- page
@router(PAGE, methods=["get"], name="admin_system")
def system_page(req: Request) -> Any:
    me = guard(req, Permission.STATUS_VIEW)
    if not isinstance(me, UserSession):
        return me
    model = load_model(services(req), me)
    return shell(
        req,
        me,
        "System",
        StatsStrip(model),
        Div(BackupCard(model), ValidationCard(model), cls="sys-grid-2"),
        SeedCard() if model.can_edit else "",
        DriversCard(model),
        ServerCard(model),
        active="system",
        summary=f"Version {__version__}, up {duration_text(model.uptime_s)}: storage, drivers and backups",
    )


@router(f"{PAGE}/backup", methods=["post"], name="admin_system_backup")
def system_backup(req: Request) -> Any:
    me = guard(req, *BACKUP_PERMISSIONS)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    folder = Path(tempfile.mkdtemp(prefix=".backup-download-", dir=svc.settings.data_dir))
    path = folder / "app.db"
    try:
        svc.db.backup_to(path)
        size = path.stat().st_size
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    audit(
        svc,
        req,
        me,
        "backup_downloaded",
        target="database",
        detail={"bytes": size, "schema": svc.db.user_version()},
    )
    stamp = svc.clock.now().strftime("%Y%m%dT%H%M%SZ")
    return FileResponse(
        path,
        media_type="application/vnd.sqlite3",
        filename=f"automation-server-{stamp}.db",
        headers=dict(NO_STORE),
        background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True),
    )


@router(f"{PAGE}/seed/export", methods=["post"], name="admin_system_seed_export")
def system_seed_export(req: Request) -> Any:
    me = guard(req, Permission.CONFIG_EDIT)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    site = svc.repo.load_site()
    text = seed.dumps_seed(site)
    audit(
        svc,
        req,
        me,
        "seed_exported",
        target="site",
        detail={"devices": len(site.devices), "controls": len(site.controls), "panels": len(site.panels)},
    )
    stamp = svc.clock.now().strftime("%Y%m%dT%H%M%SZ")
    return Response(
        text,
        media_type="application/toml; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="seed-{stamp}.toml"', **NO_STORE},
    )


@dataclass(frozen=True, slots=True)
class SeedForm:
    text: str | None
    error: str | None = None
    base: str = ""
    ack: bool = False


async def _seed_form(req: Request) -> SeedForm:
    """The import form: an uploaded file wins over pasted text."""
    form = await req.form(max_files=1, max_fields=8, max_part_size=MAX_SEED_BYTES + 1024)
    upload = form.get("file")
    raw: bytes
    if isinstance(upload, UploadFile) and upload.filename:
        raw = await upload.read(MAX_SEED_BYTES + 1)
        await upload.close()
    else:
        raw = str(form.get("text") or form.get("seed") or "").encode("utf-8")
    if not raw.strip():
        return SeedForm(None, "Choose a seed file or paste its TOML.")
    if len(raw) > MAX_SEED_BYTES:
        return SeedForm(None, "The seed is larger than 1 MB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return SeedForm(None, "The file is not UTF-8 text.")
    return SeedForm(text, None, str(form.get("base", "")), str(form.get("ack", "")) == "1")


def _clean(message: str) -> str:
    """A validation message without pydantic's ``Value error, `` prefix."""
    return message.replace(_VALUE_ERROR, "")


def _check(svc: Services, text: str) -> tuple[SiteConfig | None, list[str], list[str]]:
    """Parse and validate (worker thread): ``(site or None, errors, warnings)``."""
    try:
        site = seed.parse_seed_text(text)
    except seed.SeedError as exc:
        return None, [_clean(e) for e in exc.errors], []
    except RecursionError:  # tomllib on absurdly deep nesting
        return None, ["The seed is nested too deeply to read."], []
    report = validate_site(site, registry=svc.devices.registry, secrets=svc.secrets)
    warnings = [_clean(i.message) for i in report.warnings]
    if not report.ok:
        return None, [_clean(i.message) for i in report.errors], warnings
    return site, [], warnings


def _site_mode(svc: Services) -> PanelAuthMode | None:
    try:
        return PanelAuthMode(svc.repo.get_setting("panel.auth_mode"))
    except (KeyError, ValueError):
        return None


@router(f"{PAGE}/seed/preview", methods=["post"], name="admin_system_seed_preview")
async def system_seed_preview(req: Request) -> Any:
    me = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    submitted = await _seed_form(req)
    text = submitted.text
    if text is None:
        return SeedProblems([submitted.error or "No seed."])

    def work() -> tuple[SiteDiff | None, list[str], list[str], str]:
        site, errors, warnings = _check(svc, text)
        if site is None:
            return None, errors, warnings, ""
        current = svc.repo.load_site()
        return diff_sites(current, site, site_mode=_site_mode(svc)), [], warnings, fingerprint(current)

    diff, errors, warnings, base = await anyio.to_thread.run_sync(work)
    if diff is None:
        return SeedProblems(errors, warnings)
    return SeedPreview(diff, warnings, text, base)


@router(f"{PAGE}/seed/cancel", methods=["get"], name="admin_system_seed_cancel")
def system_seed_cancel(req: Request) -> Any:
    me = guard(req, Permission.CONFIG_EDIT)
    if not isinstance(me, UserSession):
        return me
    return Div(id="seed-result")


@dataclass(frozen=True, slots=True)
class _Imported:
    """What ``system_seed_import``'s worker did (or why it did nothing)."""

    diff: SiteDiff | None
    errors: list[str]
    warnings: list[str]
    needs_ack: bool = False
    doomed_tokens: tuple[str, ...] = ()
    elevations_ended: tuple[str, ...] = ()
    pin_lockouts_cleared: int = 0


@router(f"{PAGE}/seed/import", methods=["post"], name="admin_system_seed_import")
async def system_seed_import(req: Request) -> Any:
    me = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    submitted = await _seed_form(req)
    text = submitted.text
    if text is None:
        return SeedProblems([submitted.error or "No seed."])

    def work() -> _Imported:
        site, errors, warnings = _check(svc, text)
        if site is None:
            return _Imported(None, errors, warnings)
        current = svc.repo.load_site()
        if fingerprint(current) != submitted.base:
            stale = "The configuration changed since this preview. Preview the seed again."
            return _Imported(None, [stale], [])
        diff = diff_sites(current, site, site_mode=_site_mode(svc))
        if diff.risks and not submitted.ack:
            return _Imported(diff, [], warnings, needs_ack=True)
        records = {slug: svc.repo.get_panel_record(slug) for slug in diff.removed_panels()}
        removed = [r for r in records.values() if r is not None]
        changed = [r for slug in diff.auth_changed_panels() if (r := svc.repo.get_panel_record(slug))]
        doomed = tuple(t.id for r in removed for t in svc.repo.list_panel_tokens(r.id))
        try:
            seed.import_site(svc.repo, site, replace=True, registry=svc.devices.registry, secrets=svc.secrets)
        except (seed.SeedError, ConflictError) as exc:
            return _Imported(None, [_clean(e) for e in getattr(exc, "errors", [str(exc)])], warnings)
        # A removed panel's id can be given to a later panel: nothing keyed by it may outlive it.
        ended = tuple(h for r in (*removed, *changed) for h in svc.auth.elevations.end_panel(r.id))
        prefixes = tuple(f"pin:{r.id}:" for r in removed)
        cleared = [k for k in svc.auth.pin_throttle.lockouts() if prefixes and k.startswith(prefixes)]
        for key in cleared:
            svc.auth.pin_throttle.reset(key)
        return _Imported(diff, [], warnings, False, doomed, ended, len(cleared))

    done = await anyio.to_thread.run_sync(work)
    diff = done.diff
    if diff is None:
        return SeedProblems(done.errors, done.warnings)
    if done.needs_ack:
        problem = "Tick this box to confirm the security changes, then replace again."
        return SeedPreview(diff, done.warnings, text, submitted.base, ack_error=problem)
    for elev_hash in done.elevations_ended:
        svc.hub.publish_elevation_end(elev_hash)
    counts = diff.counts()
    detail: dict[str, Any] = {
        "counts": counts,
        "devices": [c.ident for c in diff.devices],
        "controls": [c.ident for c in diff.controls],
        "panels": [c.ident for c in diff.panels],
        "kiosks_unpaired": len(done.doomed_tokens),
        "elevations_ended": len(done.elevations_ended),
        "pin_lockouts_cleared": done.pin_lockouts_cleared,
        **({"security": list(diff.risks)} if diff.risks else {}),
        **({"sensitive": diff.audit_detail()} if diff.audit_detail() else {}),
    }
    try:  # the database already changed: the audit row is written whatever happens next
        for token_id in done.doomed_tokens:
            await svc.hub.close_token(token_id)
        closed = await svc.hub.close_panels(diff.removed_panels(), code=CLOSE_UNAUTHORIZED)
        closed += await svc.hub.close_panels(diff.auth_changed_panels())
        detail["sockets_closed"] = closed
        report = await svc.controls.reload()
        detail["errors_after"] = len(report.errors)
    except Exception as exc:
        detail["reload_error"] = f"{type(exc).__name__}: {exc}"[:200]
        raise
    finally:
        audit(svc, req, me, "seed_imported", target="site", detail=detail)
    model = await _model(req, me)
    result = Div(
        Callout(
            f"+{counts['added']} added, ~{counts['changed']} changed, −{counts['removed']} removed. "
            + (
                f"{len(report.errors)} validation error{'s' if len(report.errors) != 1 else ''}; see below."
                if report.errors
                else "Validation passed."
            ),
            tone="warn" if report.errors else "ok",
            title="Configuration replaced",
        ),
        id="seed-result",
        cls="sys-seed-result",
    )
    return hx_done(
        req,
        result,
        ValidationCard(model, oob=True),
        DriversCard(model, oob=True),
        redirect=PAGE,
        toast="Seed imported.",
    )


@router(f"{PAGE}/drivers/restart", methods=["post"], name="admin_system_restart_drivers")
async def system_restart_drivers(req: Request) -> Any:
    me = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    ids = [d.id for d in svc.controls.site.devices]
    restarted: list[str] = []
    failed: dict[str, str] = {}
    try:
        for device_id in ids:
            try:
                await svc.controls.restart_device(device_id)
            except KeyError:  # removed meanwhile
                continue
            except Exception as exc:  # one broken driver must not stop the others
                log.exception("restarting device %r failed", device_id)
                failed[device_id] = f"{type(exc).__name__}: {exc}"[:200]
                continue
            restarted.append(device_id)
    finally:
        detail: dict[str, Any] = {"devices": restarted, **({"failed": failed} if failed else {})}
        audit(svc, req, me, "devices_restarted", target="devices", detail=detail)
    model = await _model(req, me)
    count = len(restarted)
    toast = f"Restarted {count} driver{'s' if count != 1 else ''}."
    if failed:
        toast += f" {len(failed)} could not be restarted: {', '.join(failed)}."
    return hx_done(
        req,
        DriversCard(model),
        ValidationCard(model, oob=True),
        redirect=PAGE,
        toast=toast,
        kind="warning" if failed else "success",
    )


@router(f"{PAGE}/validate", methods=["post"], name="admin_system_validate")
async def system_validate(req: Request) -> Any:
    me = await guard_async(req, Permission.CONFIG_EDIT)
    if not isinstance(me, UserSession):
        return me
    _check, _report, toast, kind = await run_check(services(req), req, me)  # checks only: applies nothing
    model = await _model(req, me)
    return hx_done(req, ValidationCard(model), redirect=PAGE, toast=toast, kind=kind)
