"""``GET/POST /setup``: first-run admin creation (architecture §9.3).

The page exists only while **all** of these hold: ``security.setup_page`` is true, no user exists, and
the one-time token ``secrets/setup_token`` is present (the lifespan writes it on first run and logs the
URL). Otherwise both methods answer 404 — so once the first admin exists the route is gone for good.

The token is a POST field, never a URL parameter (a plain text field marked ``one-time-code``, so
password managers neither save it nor offer it as the new admin's password), and is compared in
constant time (``SecretStore.verify_setup_token``). Nothing is processed before the page is known to
be available, nor any form over ``MAX_FORM_BYTES`` (``413``). Attempts are throttled per client IP
(``setup:ip:<addr>`` on the login throttle) and audited (``setup_fail`` / ``setup_completed``). The
new admin's password must pass the policy (``Passwords.check_policy``, NIST SP 800-63B-4). Creating the
user and consuming the token happen under one lock after re-checking that no user exists, so two
concurrent submissions can never both create an admin. On success the token is deleted, the new admin
is signed in (fresh session) and sent to ``/admin``.
"""

from __future__ import annotations

import threading
from typing import Any, Final

import anyio
from fasthtml.common import Form, FtResponse
from fasthtml.core import APIRouter as UIRouter
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse

from automation_server.auth.devices import set_device_cookie
from automation_server.auth.guards import client_ip, device_cookie, session_sid_of
from automation_server.auth.passwords import PasswordPolicyError, brand_words
from automation_server.auth.permissions import Role
from automation_server.auth.sessions import USERNAME_RE, normalize_username, start_session, validate_username
from automation_server.auth.throttle import retry_after_header
from automation_server.core.model import ActorType
from automation_server.db.repo import ConflictError, UserRecord
from automation_server.services import Services, services
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.forms import ErrorSummary, PasswordInput, TextInput
from automation_server.web.components.layout import app_page
from automation_server.web.components.primitives import Btn
from automation_server.web.pages.login import (
    alert,
    auth_card,
    cli_hint,
    form_text,
    read_small_form,
    too_large,
    wait_text,
)

__all__ = ["USERNAME_RE", "router", "setup_available"]

router = UIRouter()

MAX_DISPLAY_NAME: Final = 64
MAX_TOKEN_FIELD: Final = 256
_CREATE_LOCK: Final = threading.Lock()


def setup_available(svc: Services) -> bool:
    """True while ``/setup`` may be used (sync: reads the DB and the secrets directory)."""
    if not svc.settings.security.setup_page:
        return False
    if svc.secrets.setup_token() is None:
        return False
    return svc.repo.count_users() == 0


def _throttle_key(req: Request) -> str:
    return f"setup:ip:{client_ip(req) or 'unknown'}"


def _view(
    req: Request,
    svc: Services,
    *,
    error: str | None = None,
    errors: dict[str, str] | None = None,
    username: str = "",
    display_name: str = "",
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> Any:
    brand = svc.settings.brand
    errs = errors or {}
    form = Form(
        # field errors: the shared summary (linked to each field, focused on load); else one message
        ErrorSummary((f"f-{k}", m) for k, m in errs.items()) if errs else (alert(error) if error else ""),
        TextInput(
            "token",
            label="Setup token",
            autocomplete="one-time-code",
            spellcheck="false",
            autocapitalize="off",
            required=True,
            hint="Stored in secrets/setup_token in the data directory (the server log names the file), "
            "e.g. sudo cat /var/lib/automation-server/secrets/setup_token",
            error=errs.get("token"),
            autofocus=not errs,  # after a failed submit the error summary takes focus
        ),
        TextInput(
            "username",
            label="Username",
            value=username,
            required=True,
            autocomplete="username",
            autocapitalize="none",
            spellcheck="false",
            maxlength="64",
            hint="Lower-case letters, digits and . _ - @",
            error=errs.get("username"),
        ),
        TextInput(
            "display_name",
            label="Display name",
            value=display_name,
            autocomplete="name",
            maxlength=str(MAX_DISPLAY_NAME),
            error=errs.get("display_name"),
        ),
        PasswordInput(
            "password",
            label="Password",
            autocomplete="new-password",
            required=True,
            hint=f"At least {svc.auth.passwords.min_length} characters. A short sentence works well.",
            error=errs.get("password"),
        ),
        PasswordInput(
            "confirm",
            label="Repeat the password",
            autocomplete="new-password",
            required=True,
            error=errs.get("confirm"),
        ),
        Btn("Create admin account", variant="primary", type="submit", icon="shield", block=True),
        method="post",
        action="/setup",
        cls="stack",
    )
    card = auth_card(
        "First-run setup",
        f"Create the first administrator for {brand.product_name}.",
        form,
        icon="shield",
    )
    note = cli_hint(
        "Prefer the command line? Run this on the server instead:",
        "automation-server user create <name> --role admin",
    )
    page = app_page("First-run setup", card, note, brand=brand, theme=resolved_theme(req), width="narrow")
    if status_code == 200 and not headers:
        return page
    return FtResponse(page, status_code=status_code, headers=headers)


@router("/setup", methods=["get"], name="setup")
def setup_page(req: Request) -> Any:
    svc = services(req)
    if not setup_available(svc):
        raise HTTPException(status_code=404)
    return _view(req, svc)


def _validate(svc: Services, username: str, display_name: str, password: str, confirm: str) -> dict[str, str]:
    errors: dict[str, str] = {}
    if (problem := validate_username(username)) is not None:
        errors["username"] = problem
    if len(display_name) > MAX_DISPLAY_NAME:
        errors["display_name"] = f"Use at most {MAX_DISPLAY_NAME} characters."
    try:
        svc.auth.passwords.check_policy(
            password, username=username or None, context=brand_words(svc.settings.brand)
        )
    except PasswordPolicyError as exc:
        errors["password"] = str(exc)
    if "password" not in errors and password != confirm:
        errors["confirm"] = "The two passwords do not match."
    return errors


def _create_admin(
    svc: Services, token: str, username: str, display_name: str, pw_hash: str
) -> UserRecord | None:
    """Create the first admin and consume the token, atomically with respect to other submissions."""
    with _CREATE_LOCK:
        if svc.repo.count_users() > 0 or not svc.secrets.verify_setup_token(token):
            return None
        try:
            user = svc.repo.create_user(
                username, role=Role.ADMIN.value, pw_hash=pw_hash, display_name=display_name or None
            )
        except ConflictError:
            return None
        svc.secrets.consume_setup_token()
        return user


@router("/setup", methods=["post"], name="setup_post")
async def setup_submit(req: Request) -> Any:
    svc = services(req)
    if not await anyio.to_thread.run_sync(setup_available, svc):  # before looking at the form
        raise HTTPException(status_code=404)
    form = await read_small_form(req)
    if form is None:
        return too_large()
    ip = client_ip(req)
    key = _throttle_key(req)
    username = normalize_username(form_text(form, "username", 256))
    display_name = form_text(form, "display_name", 256).strip()
    charge = svc.auth.login_throttle.attempt(key)
    if not charge.allowed:
        return _view(
            req,
            svc,
            error=f"Too many attempts. Try again in {wait_text(charge.wait)}.",
            username=username,
            display_name=display_name,
            status_code=429,
            headers={"Retry-After": retry_after_header(charge.wait)},
        )
    token = form_text(form, "token", MAX_TOKEN_FIELD)
    if not svc.secrets.verify_setup_token(token):
        svc.audit.record("setup_fail", actor_type=ActorType.SYSTEM, detail={"reason": "bad_token"}, ip=ip)
        return _view(
            req,
            svc,
            errors={"token": "This setup token is not valid."},
            username=username,
            display_name=display_name,
            status_code=403,
        )
    svc.auth.login_throttle.ok(key)
    password = form_text(form, "password")
    confirm = form_text(form, "confirm")
    errors = _validate(svc, username, display_name, password, confirm)
    if errors:
        return _view(
            req,
            svc,
            errors=errors,
            username=username,
            display_name=display_name,
            status_code=400,
        )
    pw_hash = await svc.auth.passwords.hash_async(password)
    user = await anyio.to_thread.run_sync(_create_admin, svc, token, username, display_name, pw_hash)
    if user is None:  # someone else completed setup meanwhile
        raise HTTPException(status_code=404)
    svc.audit.record(
        "setup_completed",
        actor_type=ActorType.USER,
        actor_id=user.username,
        detail={"user_id": user.id, "role": user.role},
        ip=ip,
    )
    user_agent = (req.headers.get("user-agent") or "")[:256] or None
    sid = await anyio.to_thread.run_sync(
        lambda: svc.auth.sessions.rotate(session_sid_of(req), user.id, ip=ip, user_agent=user_agent)
    )
    start_session(req.session, sid)
    response = RedirectResponse("/admin", status_code=303)
    remembered = svc.auth.sessions.remember_device(device_cookie(req), user)  # like a sign-in
    set_device_cookie(response, remembered, https=svc.settings.server.https)
    return response
