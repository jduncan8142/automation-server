"""The Dashboard's Integrity card: validation, broken controls, lockouts, PIN failures."""

from __future__ import annotations

from typing import Any, Final

from fasthtml.common import H2, A, Article, B, Details, Div, Li, P, Span, Summary, Ul

from automation_server.auth.pin import SITE_ALERT_PER_HOUR
from automation_server.core.issues import Issue, Severity
from automation_server.services import Services
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import StatusPill
from automation_server.web.pages.admin._dashboard.common import local_clock
from automation_server.web.pages.admin._validation import current_check, live_since, shown_report

MAX_ISSUES_SHOWN: Final = 6


# =========================================================================== integrity
def _count_cell(value: int, *, warn_at: int = 1, danger_at: int | None = None) -> Any:
    if danger_at is not None and value >= danger_at:
        return B(Icon("alert-circle"), str(value), cls="is-danger")
    if value >= warn_at:
        return B(Icon("alert-triangle"), str(value), cls="is-warn")
    return B(Icon("check"), str(value), cls="is-ok")


def _lockouts(svc: Services) -> tuple[int, str]:
    """Distinct locked-out subjects — accounts, client addresses, PIN holders — and a breakdown.

    One throttle key per subject: a remembered device's ``u:<name>@device:<id>`` key is the account,
    and an address locked for sign-in, setup and pairing at once is one address."""
    auth = svc.auth
    accounts: set[str] = set()
    addresses: set[str] = set()
    for key in auth.login_throttle.lockouts():
        if key.startswith("u:"):
            accounts.add(key[2:].split("@", 1)[0])
        elif key.startswith(("ip:", "setup:ip:")):
            addresses.add(key.rsplit("ip:", 1)[1])
    for key in auth.pair_throttle.lockouts():
        if key.startswith("pair:ip:"):
            addresses.add(key[len("pair:ip:") :])
    holders = set(auth.pin_throttle.lockouts())
    counts = (
        (len(accounts), "account", "accounts"),
        (len(addresses), "address", "addresses"),
        (len(holders), "PIN holder", "PIN holders"),
    )
    parts = [f"{n} {one if n == 1 else many}" for n, one, many in counts if n]
    return len(accounts) + len(addresses) + len(holders), ", ".join(parts) or "Nothing is locked out"


def _validated_label(svc: Services) -> str:
    run = current_check(svc)
    if run is not None:
        return f"Last validation {local_clock(run.at)[0][:5]}"
    since = live_since(svc)
    if since is None:
        return f"Checked at startup {local_clock(svc.started_at)[0][:5]}"
    return f"Checked when applied {local_clock(since)[0][:5]}"


def integrity_card(svc: Services) -> Any:
    report = shown_report(svc)
    errors, warnings = report.errors, report.warnings
    broken = svc.controls.broken()
    if errors:
        pill = StatusPill(
            f"{len(errors)} error{'s' if len(errors) != 1 else ''}", tone="danger", icon="x-circle"
        )
    elif warnings:
        noun = "warning" if len(warnings) == 1 else "warnings"
        pill = StatusPill(f"{len(warnings)} {noun}", tone="warn", icon="alert-triangle")
    else:
        pill = StatusPill("Valid", tone="ok", icon="check")
    ran = current_check(svc)
    when = _validated_label(svc)
    issues = [*errors, *warnings]
    if ran is not None and ran.load_error:
        pill = StatusPill("Load failed", tone="danger", icon="x-circle")
        issues.insert(
            0,
            Issue(
                Severity.ERROR,
                "load_failed",
                f"The saved configuration cannot be loaded ({ran.load_error}); "
                "the server keeps running the current one.",
            ),
        )
    listing: Any = ""
    if issues:
        shown = issues[:MAX_ISSUES_SHOWN]
        more = len(issues) - len(shown)
        listing = Details(
            Summary(f"Show {len(issues)} issue{'s' if len(issues) != 1 else ''}"),
            Ul(
                *(Li(Span(i.message), cls="is-error" if i.is_error else "is-warning") for i in shown),
                Li(A(f"…and {more} more", href="/admin/system")) if more > 0 else "",
                role="list",
                cls="dash-issues",
            ),
            cls="dash-issues-wrap",
        )
    pin_failures = svc.auth.pin_failures.count()
    lockouts, lockout_detail = _lockouts(svc)
    return Article(
        Div(Span(Icon("shield"), cls="dash-ico", aria_hidden="true"), pill, cls="dash-hc-top"),
        Div(H2("Integrity", cls="dash-hc-name"), P(when, cls="dash-hc-drv")),
        Ul(
            Li(Span("Broken controls"), _count_cell(len(broken))),
            Li(Span("Active lockouts"), _count_cell(lockouts), title=lockout_detail),
            Li(
                Span("PIN failures, last hour"),
                _count_cell(pin_failures, danger_at=SITE_ALERT_PER_HOUR),
            ),
            role="list",
            cls="dash-integ",
        ),
        listing,
        id="dash-integrity",
        cls="card dash-hc dash-integrity",
        hx_get="/admin/dashboard/integrity",
        hx_trigger="dash:audit from:body delay:800ms",
        hx_swap="outerHTML",
    )
