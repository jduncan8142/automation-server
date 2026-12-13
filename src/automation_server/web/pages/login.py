"""``GET/POST /login`` and ``POST /logout`` (architecture §9.1-9.2).

Sign-in follows ``auth.sessions.authenticate`` (the tested sign-in flow):

- the POST reads the form explicitly (:func:`read_small_form`, architecture §4.2 rule 5) — never handler
  parameters, which FastHTML would also fill from cookies, headers or the query string — and refuses
  to process bodies over :data:`MAX_FORM_BYTES` (``413``; see that function for what it cannot stop);
- throttles ``u:<name>`` and ``ip:<addr>`` → ``429`` with ``Retry-After``; a full verify queue
  (``Passwords.busy()``) is shed with ``429`` too;
- unknown users are verified against the dummy hash and get the **same generic message** as a wrong
  password (``401``);
- the failure that reaches ``security.hard_disable_after`` disables the account; its sockets are closed
  at once (``Hub.close_user``);
- success **rotates** the session (the pre-login row is deleted, a fresh sid goes into the cookie),
  closes the sockets opened with the replaced session (§4.2 rule 8), re-issues the remembered-device
  cookie (``as_device``, ``auth.devices``: this browser then has its own throttle key for the account)
  and answers ``303`` to ``/admin`` or to a safe same-site ``next`` (:func:`safe_next`);
- ``login_ok`` / ``login_fail`` are audited by ``authenticate``.

While no user exists the sign-in card says so first: it links to first-run setup (``/setup``) when
that page is available, and otherwise names the server command that creates the first admin.

``POST /logout`` deletes the session row, closes every socket opened with that session (4401) and
answers ``303`` to ``/login``. It is a plain form POST from the admin user menu (same-origin ``Origin``
passes the CSRF check). ``Cache-Control: no-store`` comes from the middleware for every path here.
"""

from __future__ import annotations

import re
from typing import Any, Final
from urllib.parse import unquote, urlsplit

import anyio
from fasthtml.common import H1, B, Br, Code, Div, Form, FtResponse, Input, P, Section, Span
from fasthtml.core import APIRouter as UIRouter
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from automation_server.auth.devices import set_device_cookie
from automation_server.auth.guards import client_ip, current_user, device_cookie, session_sid_of
from automation_server.auth.sessions import authenticate, end_session, hash_sid, start_session
from automation_server.auth.throttle import retry_after_header
from automation_server.core.model import ActorType
from automation_server.services import Services, services
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.forms import PasswordInput, TextInput
from automation_server.web.components.icons import Icon
from automation_server.web.components.layout import app_page
from automation_server.web.components.primitives import Btn

__all__ = [
    "DEFAULT_NEXT",
    "GENERIC_ERROR",
    "MAX_FORM_BYTES",
    "MAX_USERNAME_FIELD",
    "alert",
    "auth_card",
    "cli_hint",
    "form_text",
    "read_small_form",
    "router",
    "safe_next",
    "too_large",
    "wait_text",
]

router = UIRouter()

DEFAULT_NEXT: Final = "/admin"
GENERIC_ERROR: Final = "Invalid username or password."
MAX_USERNAME_FIELD: Final = 256
"""Longest username echoed back into the form (longer input is cut, never reflected whole)."""
MAX_NEXT_LENGTH: Final = 512
MAX_FORM_BYTES: Final = 16 * 1024
"""Largest urlencoded body the sign-in and setup forms accept (they hold a few short fields)."""
_CONTROL_CHARS: Final = re.compile(r"[\x00-\x1f\x7f]")


# --------------------------------------------------------------------------- helpers
def safe_next(raw: object) -> str | None:
    """A same-site path to continue to after sign-in, or None (open redirects are refused).

    Only ``/admin…`` and ``/panel/…`` paths are accepted, with no scheme or host, no ``//``, no
    backslash (browsers read ``/\\evil`` as ``//evil``), no control characters (browsers strip tabs
    and newlines, turning ``/\\t/evil`` into ``//evil``) and no ``.``/``..`` segments — also not
    percent-encoded ones (``%2e%2e``), which browsers resolve like the literal form (WHATWG URL).
    """
    if not isinstance(raw, str) or not raw or len(raw) > MAX_NEXT_LENGTH:
        return None
    if not raw.startswith("/") or "//" in raw or "\\" in raw or _CONTROL_CHARS.search(raw):
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc or parts.fragment:
        return None
    segments = parts.path.split("/")
    if any(unquote(seg).strip() in (".", "..") for seg in segments):
        return None
    if not (parts.path == "/admin" or parts.path.startswith("/admin/") or parts.path.startswith("/panel/")):
        return None
    return raw


async def read_small_form(req: Request, limit: int = MAX_FORM_BYTES) -> FormData | None:
    """The submitted form, or None when it is larger than ``limit`` bytes (answer :func:`too_large`).

    A declared ``Content-Length`` over the limit is refused without looking at the form; a body
    without one (chunked) is measured field by field. FastHTML parses every request body before any
    handler runs (``fasthtml.core._wrap_req`` → ``parse_form``), so the memory guard is the ASGI
    :class:`~automation_server.web.middleware.BodyLimitMiddleware` in ``create_app``, which refuses a
    body over 16 KiB on this path before anything reads it. This check is defence in depth: it refuses
    to *process* an oversized form (no throttle charge, no Argon2 verify) and works with both encodings
    (FastHTML forms post ``multipart/form-data``)."""
    declared = req.headers.get("content-length")
    if declared is not None and (not declared.strip().isdigit() or int(declared) > limit):
        return None
    form = await req.form()  # already parsed (and cached) by FastHTML
    size = 0
    for key, value in form.multi_items():
        size += len(key.encode()) + (len(value.encode()) if isinstance(value, str) else (value.size or 0))
        if size > limit:
            return None
    return form


def too_large() -> Response:
    """``413`` for a form body over :data:`MAX_FORM_BYTES`."""
    return PlainTextResponse("Request body too large", status_code=413)


def form_text(form: FormData, name: str, limit: int | None = None) -> str:
    """A text field of a parsed form ("" when missing or a file upload); cut to ``limit``."""
    value = form.get(name)
    if not isinstance(value, str):
        return ""
    return value[:limit] if limit is not None else value


def wait_text(seconds: float) -> str:
    """``"1 second"``, ``"12 seconds"``, ``"3 minutes"`` (rounded up)."""
    whole = int(retry_after_header(seconds))
    if whole < 120:
        return f"{whole} second{'s' if whole != 1 else ''}"
    minutes = -(-whole // 60)
    return f"{minutes} minutes"


def alert(message: str, *, tone: str = "error") -> Any:
    """A one-message alert at the top of a sign-in form (``role="alert"``, announced at once)."""
    icon = "alert-circle" if tone == "error" else "info"
    return Div(
        Div(Icon(icon), Span(message), cls="error-summary-title"),
        role="alert",
        cls="error-summary",
    )


def cli_hint(lead: str, command: str, tail: str = "") -> Any:
    """A hint naming a server command, which sits on its own line and never breaks mid-command."""
    return P(lead, Br(), Code(command, cls="nowrap"), tail, cls="hint")


def auth_card(title: str, subtitle: str, *body: Any, icon: str = "log-in") -> Any:
    """The centred sign-in card shared by ``/login`` and ``/setup`` (shared design-system classes
    only: ``admin.css`` is not loaded on these pages)."""
    return Section(
        Div(
            Div(
                Span(Icon(icon), cls="brand-mark", aria_hidden="true"),
                Div(H1(title), P(subtitle, cls="page-summary"), cls="spacer"),  # shrinks, never wraps
                cls="cluster",
            ),
            *body,
            cls="card-body stack",
        ),
        cls="card",
        aria_label=title,
    )


def first_run_notice(svc: Services) -> Any:
    """While no user exists: where the first admin is created (sync: reads the DB)."""
    if svc.repo.count_users():
        return ""
    from automation_server.web.pages.setup import setup_available  # here: setup imports this module

    if setup_available(svc):
        return Div(
            P(B("No admin account yet. "), "Create the first administrator to finish setting up."),
            Btn("Finish first-run setup", variant="primary", icon="arrow-right", href="/setup", block=True),
            cls="stack",
            role="status",
        )
    return cli_hint(
        "No admin account yet. Create the first administrator on the server:",
        "automation-server user create <name> --role admin",
    )


def _view(
    req: Request,
    svc: Services,
    *,
    username: str = "",
    error: str | None = None,
    next_path: str | None = None,
    notice: Any = "",
) -> tuple[Any, ...]:
    brand = svc.settings.brand
    form = Form(
        alert(error) if error else "",
        TextInput(
            "username",
            label="Username",
            value=username,
            required=True,
            autocomplete="username",
            autocapitalize="none",
            spellcheck="false",
            maxlength="64",
            autofocus=not username,
        ),
        PasswordInput("password", label="Password", required=True, autofocus=bool(username)),
        Input(type="hidden", name="next", value=next_path) if next_path else "",
        # on first run the setup link is the way forward: Sign in steps back
        Btn(
            "Sign in", variant="secondary" if notice else "primary", icon="log-in", type="submit", block=True
        ),
        method="post",
        action="/login",
        cls="stack",
    )
    card = auth_card("Sign in", f"{brand.product_name} admin console", notice, form)
    help_text = cli_hint(
        "Forgot your password? An administrator can reset it, or run this on the server:",
        "automation-server user passwd <name>",
    )
    return app_page("Sign in", card, help_text, brand=brand, theme=resolved_theme(req), width="narrow")


# --------------------------------------------------------------------------- routes
@router("/login", methods=["get"], name="login")
def login_page(req: Request) -> Any:
    next_path = safe_next(req.query_params.get("next"))
    if current_user(req) is not None:
        return RedirectResponse(next_path or DEFAULT_NEXT, status_code=303)
    svc = services(req)
    return _view(req, svc, next_path=next_path, notice=first_run_notice(svc))


@router("/login", methods=["post"], name="login_post")
async def login_submit(req: Request) -> Any:
    svc = services(req)
    form = await read_small_form(req)
    if form is None:
        return too_large()
    old_sid = session_sid_of(req)
    username = form_text(form, "username", MAX_USERNAME_FIELD)
    password = form_text(form, "password")
    next_path = safe_next(form_text(form, "next", MAX_NEXT_LENGTH + 1))
    result = await authenticate(
        svc.repo,
        svc.auth.passwords,
        svc.auth.login_throttle,
        svc.auth.sessions,
        username=username,
        password=password,
        ip=client_ip(req),
        user_agent=(req.headers.get("user-agent") or "")[:256] or None,
        old_sid=old_sid,
        device=device_cookie(req),
        disable_after=svc.settings.security.hard_disable_after,
        audit=svc.audit,
    )
    if result.disabled and result.user is not None:
        await svc.hub.close_user(result.user.id)  # its sessions are gone; sockets close now (§4.2 rule 8)
    if result.throttled:
        message = f"Too many sign-in attempts. Try again in {wait_text(result.retry_after)}."
        return FtResponse(
            _view(req, svc, username=username, error=message, next_path=next_path),
            status_code=429,
            headers={"Retry-After": retry_after_header(result.retry_after)},
        )
    if not result.ok or result.sid is None:
        notice = await anyio.to_thread.run_sync(first_run_notice, svc)
        return FtResponse(
            _view(req, svc, username=username, error=GENERIC_ERROR, next_path=next_path, notice=notice),
            status_code=401,
        )
    start_session(req.session, result.sid)
    if old_sid:  # the replaced session's row is gone: its sockets close now (§4.2 rule 8)
        await svc.hub.close_session(hash_sid(old_sid))
    response = RedirectResponse(next_path or DEFAULT_NEXT, status_code=303)
    if result.device_cookie:  # this browser is now a remembered device for the account (auth.devices)
        set_device_cookie(response, result.device_cookie, https=svc.settings.server.https)
    return response


@router("/logout", methods=["post"], name="logout")
async def logout(req: Request) -> Response:
    svc = services(req)
    sid = session_sid_of(req)
    if sid:
        sid_hash = hash_sid(sid)
        user = await anyio.to_thread.run_sync(svc.auth.sessions.resolve_hash, sid_hash)
        await anyio.to_thread.run_sync(svc.auth.sessions.revoke, sid)
        await svc.hub.close_session(sid_hash)
        if user is not None:
            svc.audit.record(
                "logout",
                actor_type=ActorType.USER,
                actor_id=user.username,
                detail={"user_id": user.user_id},
                ip=client_ip(req),
            )
    end_session(req.session)
    if "hx-request" in req.headers:
        return Response(status_code=204, headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)
