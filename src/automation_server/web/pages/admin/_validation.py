"""Validating the saved configuration, read-only: the Dashboard's "Run validation" and System's "Check
stored config" (Wave 4: one implementation, so both pages always give the same verdict).

:func:`run_check` validates what is saved against the **running** drivers (``core.validate.validate_site``
like ``automation-server check``): devices whose saved settings equal the running ones are checked with
their running driver, and their runtime start or build failures (``DeviceManager.errors()``) are errors;
changed or new devices are built for checking only (never started). Saved changes that are not live yet
are a ``not_applied`` warning. It applies **nothing** (no reload, no driver restart), keeps the result
for the integrity card and the System page until another configuration goes live, audits
``validation_run`` and returns the toast both pages show.

:func:`shown_report` is what both pages show: the last check while it is current (plus the drivers'
current binding errors, which come and go with the devices), else the live report
(``ControlService.report``).
"""

from __future__ import annotations

from dataclasses import dataclass

import anyio
from starlette.requests import HTTPConnection

from automation_server.auth.sessions import UserSession
from automation_server.core.issues import Issue, Severity
from automation_server.core.model import SiteConfig
from automation_server.core.validate import ValidationReport, validate_site
from automation_server.services import Services
from automation_server.web.components.toasts import ToastKind
from automation_server.web.pages.admin._common import audit_user_action, plural

__all__ = [
    "LOAD_FAILED_TOAST",
    "SavedCheck",
    "binding_issues",
    "check_toast",
    "current_check",
    "live_since",
    "run_check",
    "shown_report",
    "validate_saved",
]

LOAD_FAILED_TOAST = "The saved configuration cannot be loaded; the running configuration is unchanged."


@dataclass(frozen=True, slots=True)
class SavedCheck:
    """The last check of the saved configuration (read-only; see the module docstring)."""

    at: float
    site: SiteConfig
    """The configuration that was live when it ran: the result stands until another one goes live."""
    issues: tuple[Issue, ...] = ()
    """Problems of the saved configuration (runtime binding errors are added live when shown)."""
    load_error: str | None = None


def current_check(svc: Services) -> SavedCheck | None:
    """The last check (``svc.console.last_check``) while the configuration it ran against is still the
    live one."""
    check = svc.console.last_check
    return check if isinstance(check, SavedCheck) and check.site is svc.controls.site else None


def live_since(svc: Services) -> float | None:
    """When the integrity card first saw the live configuration go live after startup (None: the
    startup configuration). Remembered in ``svc.console.site_seen``."""
    site = svc.controls.site
    seen = svc.console.site_seen
    if seen is None:
        svc.console.site_seen = seen = (site, None)
    elif seen[0] is not site:  # another configuration went live (an admin save)
        svc.console.site_seen = seen = (site, svc.clock.time())
    return seen[1]


def binding_issues(svc: Services) -> list[Issue]:
    """The drivers' current runtime binding errors (they come and go with the devices)."""
    return [i for i in svc.controls.report.issues if i.code == "binding_error"]


def shown_report(svc: Services) -> ValidationReport:
    """What the integrity card and the System page show: the last check while it is current, else the
    live report."""
    check = current_check(svc)
    if check is None:
        return svc.controls.report
    return ValidationReport([*check.issues, *binding_issues(svc)])


def _load_saved(svc: Services) -> SiteConfig | str:
    """The saved configuration, or why it cannot be loaded at all (worker thread)."""
    try:
        return svc.repo.load_site()
    except Exception as exc:  # any failure: the same ones ControlService.load degrades on
        return str(exc).splitlines()[0][:300] or type(exc).__name__


async def validate_saved(svc: Services) -> SavedCheck:
    """Validate the saved configuration against the running drivers, changing nothing."""
    running = svc.controls.site
    saved = await anyio.to_thread.run_sync(_load_saved, svc)
    now = svc.clock.time()
    if isinstance(saved, str):
        return SavedCheck(now, running, load_error=saved)
    live_devices = running.devices_by_id()
    drivers = svc.devices.drivers()
    unchanged = {d.id for d in saved.devices if live_devices.get(d.id) == d}
    built = {device_id: drivers[device_id] for device_id in unchanged if device_id in drivers}
    report = validate_site(saved, registry=svc.devices.registry, secrets=svc.secrets, built=built)
    flagged = {i.device_id for i in report.errors if i.device_id is not None}
    report.extend(
        Issue(Severity.ERROR, "device_error", f"device {device_id!r}: {message}", device_id=device_id)
        for device_id, message in sorted(svc.devices.errors().items())
        if device_id in unchanged and device_id not in flagged
    )
    if saved != running:
        report.add(
            Issue(
                Severity.WARNING,
                "not_applied",
                "Saved changes are not live yet (device changes take effect after Apply on the "
                "Devices page).",
            )
        )
    return SavedCheck(now, running, tuple(report.issues))


def check_toast(check: SavedCheck, report: ValidationReport) -> tuple[str, ToastKind]:
    """The toast for a finished check (the same words on both pages)."""
    if check.load_error is not None:
        return LOAD_FAILED_TOAST, "error"
    errors, warnings = len(report.errors), len(report.warnings)
    if errors:
        extra = f" and {plural(warnings, 'warning')}" if warnings else ""
        return f"Validation found {plural(errors, 'error')}{extra}.", "error"
    if warnings:
        return f"Validation passed with {plural(warnings, 'warning')}.", "warning"
    return "Validation passed: no problems found.", "success"


async def run_check(
    svc: Services, conn: HTTPConnection, user: UserSession
) -> tuple[SavedCheck, ValidationReport, str, ToastKind]:
    """Check the saved configuration (read-only), keep the result, audit ``validation_run``; returns
    ``(check, the report shown from now on, toast message, toast kind)``."""
    check = await validate_saved(svc)
    svc.console.last_check = check
    live_since(svc)  # so a later configuration is noticed as "applied"
    report = shown_report(svc)  # exactly what the pages show: saved-config issues + binding errors
    if check.load_error is not None:
        detail: dict[str, object] = {"errors": 1, "warnings": 0, "load_error": check.load_error}
    else:
        detail = {"errors": len(report.errors), "warnings": len(report.warnings)}
    audit_user_action(svc, conn, user, "validation_run", detail=detail)
    message, kind = check_toast(check, report)
    return check, report, message, kind
