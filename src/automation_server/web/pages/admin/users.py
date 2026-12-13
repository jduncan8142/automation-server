"""``/admin/users``: admin console accounts (permission ``users.manage``; architecture §9.1-§9.4, §11.5).

The page lists every account (name, role, state, last sign-in, live sessions) and edits them through
htmx dialogs and a per-row menu:

=====================================================  ===========================  ==================
Route                                                  Name                         Does
=====================================================  ===========================  ==================
``GET  /admin/users``                                  ``admin_users``              the page
``GET  /admin/users/new``                              ``admin_users_new``          create dialog
``POST /admin/users``                                  ``admin_users_create``       create
``POST /admin/users/policy``                           ``admin_users_policy``       live policy check
``GET  /admin/users/{id}/edit``                        ``admin_users_edit``         edit dialog
``POST /admin/users/{id}``                             ``admin_users_update``       display name, role
``GET  /admin/users/{id}/password``                    ``admin_users_password_form``  reset dialog
``POST /admin/users/{id}/password``                    ``admin_users_password``     reset password
``POST /admin/users/{id}/disable`` / ``enable``        ``admin_users_disable`` ...  (de)activate
``POST /admin/users/{id}/unlock``                      ``admin_users_unlock``       after hard disable
``POST /admin/users/{id}/sessions``                    ``admin_users_sessions``     sign out everywhere
``POST /admin/users/{id}/delete``                      ``admin_users_delete``       delete
=====================================================  ===========================  ==================

**Guard rails.** Nobody can disable, demote or delete their own account, and the last *active* admin
can never be disabled, demoted or deleted (checked and applied under one lock, in a worker thread).

**Credentials end at once.** Disable, password reset, "sign out everywhere" and delete delete the
user's session rows **and** close their sockets (``Hub.close_session`` / ``close_user``; architecture
§4.2 rule 8); a role change closes the user's sockets too, so they re-authorize with the new role.
Resetting your *own* password needs your current password (checked through the sign-in throttle) and
keeps the session you are using; so does signing out your other sessions. Passwords follow the NIST
policy (``Passwords.check_policy``, with the brand's names as context words) and are hashed off the
event loop; they are read with ``await req.form()`` and never echoed back. Every change is audited
(``user_created``, ``user_updated``, ``user_password_reset``, ``user_disabled``, ``user_enabled``,
``user_unlocked``, ``session_revoked``, ``user_deleted``; a wrong current password is a ``login_fail``).

Ids in URLs beyond the SQLite integer range are "no longer exists", like any unknown id. Usernames may
contain ``@``; one ending in ``@<IP address>`` is refused because it would read like the per-client
sign-in throttle key of another account (``common.login_key_owner``). Every action that changes the
table also replaces the page summary ("4 accounts · 2 admins") out of band.
"""

from __future__ import annotations

import threading
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, Final

import anyio
from fasthtml.common import Div, Input, Li, P, Span, Ul
from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request

from automation_server.auth.guards import client_ip, device_cookie
from automation_server.auth.passwords import PasswordPolicyError, brand_words
from automation_server.auth.permissions import Permission
from automation_server.auth.sessions import UserSession, normalize_username, validate_username
from automation_server.auth.throttle import login_keys
from automation_server.db.repo import ConflictError, UserRecord
from automation_server.services import Services, services
from automation_server.web.components.forms import PasswordInput, Select, TextInput
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Badge, Btn, Card, StatusPill
from automation_server.web.components.tables import Column, DataTable
from automation_server.web.pages.admin._system.common import (
    DIALOG_BODY,
    When,
    audit,
    guard,
    guard_async,
    hx_done,
    hx_refuse,
    login_key_owner,
    shell,
    span_text,
    valid_id,
)
from automation_server.web.pages.admin._system.ui import (
    Avatar,
    Callout,
    DialogForm,
    MenuItem,
    RowMenu,
    confirm,
)

__all__ = ["router"]

router = UIRouter()

PAGE: Final = "/admin/users"
CARD_ID: Final = "users-card"
MAX_DISPLAY_NAME: Final = 100
ROLES: Final = (
    ("operator", "Operator: dashboard, live controls, audit log"),
    ("admin", "Admin: everything, including users, security and configuration"),
)
_LOCK: Final = threading.Lock()
"""Serializes "check the guard rails, then change the account" (worker threads)."""


# --------------------------------------------------------------------------- model
@dataclass(frozen=True, slots=True)
class UserView:
    record: UserRecord
    sessions: int
    locked: bool
    """Disabled by the hard cap on consecutive failed sign-ins (needs Unlock)."""
    backoff_s: float
    """Sign-in throttle wait still running for this username (seconds)."""


@dataclass(frozen=True, slots=True)
class UsersModel:
    users: tuple[UserView, ...]
    active_admins: int
    hard_disable_after: int
    min_length: int


def _active_admins(users: list[UserRecord]) -> list[UserRecord]:
    return [u for u in users if u.role == "admin" and u.active]


def _throttled(svc: Services, usernames: Collection[str]) -> dict[str, list[tuple[str, float]]]:
    """Sign-in throttle keys still waiting, by (case-folded) username: ``{name: [(key, seconds)]}``."""
    names = {u.casefold() for u in usernames}
    out: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for key, left in svc.auth.login_throttle.lockouts().items():
        owner = login_key_owner(key, names)
        if owner is not None:
            out[owner[0]].append((key, left))
    return out


def _get_user(svc: Services, user_id: int) -> UserRecord | None:
    """The account, or None (also for an id no database row can have)."""
    return svc.repo.get_user(user_id) if valid_id(user_id) else None


def load_model(svc: Services) -> UsersModel:
    """Everything the page shows (sync: DB)."""
    users = svc.repo.list_users()
    now = svc.clock.now()
    idle = svc.auth.sessions.idle
    live = Counter(
        s.user_id for s in svc.repo.list_sessions() if s.expires_at > now and now - s.last_seen_at < idle
    )
    hard = svc.settings.security.hard_disable_after
    throttled = _throttled(svc, [u.username for u in users])
    views = tuple(
        UserView(
            record=u,
            sessions=live.get(u.id, 0),
            locked=not u.active and u.consecutive_failures >= hard,
            backoff_s=max((left for _, left in throttled.get(u.username.casefold(), [])), default=0.0),
        )
        for u in users
    )
    return UsersModel(views, len(_active_admins(users)), hard, svc.auth.passwords.min_length)


def _brand_words(svc: Services) -> tuple[str, ...]:
    return brand_words(svc.settings.brand)


# --------------------------------------------------------------------------- guard rails
def _self_or_last_admin(target: UserRecord, me: UserSession, active_admins: int, verb: str) -> str | None:
    if target.id == me.user_id:
        return f"You can't {verb} your own account."
    if target.role == "admin" and target.active and active_admins <= 1:
        return f"{target.username} is the last active admin; make another admin first."
    return None


# --------------------------------------------------------------------------- rendering
def _status(view: UserView) -> Any:
    user = view.record
    if view.locked:
        return StatusPill(
            "Locked",
            tone="danger",
            icon="lock",
            title=f"Disabled after {user.consecutive_failures} failed sign-ins",
        )
    if not user.active:
        return StatusPill("Disabled", tone="off", icon="x-circle")
    if view.backoff_s > 0:
        return StatusPill(
            f"Wait {span_text(view.backoff_s)}",
            tone="warn",
            icon="timer",
            title="Sign-in is slowed down after failed attempts",
        )
    return StatusPill("Active", tone="ok", dot=True)


def _role(role: str) -> Any:
    if role == "admin":
        return StatusPill("Admin", tone="accent", icon="shield")
    return StatusPill("Operator", tone="off", icon="user")


def _menu(view: UserView, me: UserSession, model: UsersModel) -> tuple[Any, Any]:
    user = view.record
    uid = user.id
    mine = uid == me.user_id
    swap = {"hx_target": f"#{CARD_ID}", "hx_swap": "outerHTML"}
    items: list[Any] = [
        MenuItem("Edit…", "pencil", hx_get=f"{PAGE}/{uid}/edit", hx_target=DIALOG_BODY),
        MenuItem(
            "Change password…" if mine else "Reset password…",
            "key-round",
            hx_get=f"{PAGE}/{uid}/password",
            hx_target=DIALOG_BODY,
        ),
    ]
    others = view.sessions - (1 if mine else 0)
    items.append(
        MenuItem(
            "Sign out other sessions" if mine else "Sign out everywhere",
            "log-out",
            disabled=others <= 0,
            note=None if others > 0 else "No other sessions" if mine else "No active sessions",
            hx_post=f"{PAGE}/{uid}/sessions",
            **swap,
            **confirm(
                f"End {others} session{'s' if others != 1 else ''} of {user.username} and close their "
                "open admin pages?",
                ok="Sign out",
            ),
        )
    )
    rail = _self_or_last_admin(user, me, model.active_admins, "disable")
    if view.locked:
        items.append(MenuItem("Unlock", "lock-open", hx_post=f"{PAGE}/{uid}/unlock", **swap))
    elif not user.active:
        items.append(MenuItem("Enable", "check-circle", hx_post=f"{PAGE}/{uid}/enable", **swap))
    else:
        items.append(
            MenuItem(
                "Disable",
                "power",
                danger=True,
                disabled=rail is not None,
                note=rail,
                hx_post=f"{PAGE}/{uid}/disable",
                **swap,
                **confirm(
                    f"Disable {user.username}? They are signed out at once and cannot sign in until "
                    "enabled again.",
                    ok="Disable",
                ),
            )
        )
    delete_rail = _self_or_last_admin(user, me, model.active_admins, "delete")
    items.append(
        MenuItem(
            "Delete user…",
            "trash-2",
            danger=True,
            disabled=delete_rail is not None,
            note=delete_rail,
            hx_post=f"{PAGE}/{uid}/delete",
            **swap,
            **confirm(
                f"Delete {user.username} permanently? Their sessions end now; audit entries keep the name.",
                ok="Delete",
            ),
        )
    )
    return RowMenu(f"user-menu-{uid}", *items, label=f"More actions for {user.username}")


def _row(view: UserView, me: UserSession, model: UsersModel, now: Any) -> list[Any]:
    user = view.record
    name = user.display_name or user.username
    mine = user.id == me.user_id
    who = Div(
        Avatar(name),
        Div(
            Span(Span(name), Badge("You", tone="accent") if mine else "", cls="cell-main"),
            Span(
                f"@{user.username}",
                Span(f" · {user.role.capitalize()}", cls="sys-role-sub"),  # phones hide the Role column
                cls="cell-sub",
            ),
            cls="sys-user-text",
        ),
        cls="sys-user",
    )
    sessions = (
        Span(Icon("monitor"), str(view.sessions), cls="sys-count", title=f"{view.sessions} active session(s)")
        if view.sessions
        else Span("—", cls="faint")
    )
    actions = Div(
        Btn(
            "Edit",
            size="xs",
            icon="pencil",
            hx_get=f"{PAGE}/{user.id}/edit",
            hx_target=DIALOG_BODY,
            aria_label=f"Edit {user.username}",
            cls="sys-edit-btn",  # phones: the row menu's "Edit…" instead
        ),
        *_menu(view, me, model),
        cls="sys-row-actions",
    )
    return [
        who,
        _role(user.role),
        _status(view),
        When(user.last_login_at, now, empty="Never"),
        sessions,
        actions,
    ]


def UsersCard(model: UsersModel, me: UserSession, now: Any) -> Any:
    """The accounts table (the htmx swap target of every row action)."""
    columns = [
        "User",
        "Role",
        "Status",
        "Last sign-in",
        Column("Sessions", numeric=True),
        "",
    ]
    table = DataTable(
        columns,
        [_row(v, me, model, now) for v in model.users],
        caption="Admin console accounts",
        caption_hidden=True,
        empty="No accounts yet",
        cls="sys-users-table",
    )
    return Card(
        table,
        title="Accounts",
        flush=True,
        id=CARD_ID,
        cls="sys-users-card",
    )


def _help(model: UsersModel) -> Any:
    def item(icon: str, title: str, text: str) -> Any:
        return Li(Icon(icon), Div(P(title, cls="sys-help-title"), P(text, cls="sys-help-text")))

    return Card(
        Ul(
            item("shield", "Admins", "Everything: configuration, users, security, backups and seed imports."),
            item(
                "user", "Operators", "The dashboard, live controls, the audit log and advanced panel pages."
            ),
            item(
                "key-round",
                "Passwords",
                f"At least {model.min_length} characters, no forced rotation. A few unrelated words "
                "make a strong one; common and predictable passwords are refused.",
            ),
            item(
                "lock",
                "Failed sign-ins",
                "After 4 failures each attempt waits longer (up to 15 min). After "
                f"{model.hard_disable_after} in a row the account is locked until someone unlocks it here.",
            ),
            cls="sys-help",
            role="list",
        ),
        title="Roles and sign-in",
        cls="sys-help-card",
    )


def _summary(model: UsersModel) -> str:
    users = [v.record for v in model.users]
    admins = sum(1 for u in users if u.role == "admin")
    parts = [
        f"{len(users)} account{'s' if len(users) != 1 else ''}",
        f"{admins} admin{'s' if admins != 1 else ''}",
    ]
    inactive = sum(1 for u in users if not u.active)
    if inactive:
        parts.append(f"{inactive} disabled")
    return " · ".join(parts)


def Summary(model: UsersModel, *, oob: bool = False) -> Any:
    """The page summary line (replaced out of band after every change)."""
    return Span(_summary(model), id="users-summary", hx_swap_oob="true" if oob else None)


async def _card(svc: Services, me: UserSession) -> tuple[Any, Any]:
    """The accounts card plus the summary line (out of band) for an htmx answer."""
    model = await anyio.to_thread.run_sync(load_model, svc)
    return UsersCard(model, me, svc.clock.now()), Summary(model, oob=True)


# --------------------------------------------------------------------------- dialogs
def PolicyFeedback(message: str | None = None, *, ok: bool = False) -> Any:
    """The live password check under the password field (``POST /admin/users/policy``)."""
    if message is None:
        return P(id="pw-feedback", cls="sys-pw", aria_live="polite")
    return P(
        Icon("check-circle" if ok else "alert-circle"),
        Span(message),
        id="pw-feedback",
        cls="sys-pw is-ok" if ok else "sys-pw is-bad",
        aria_live="polite",
    )


def _password_fields(
    min_length: int, errors: Mapping[str, str], *, label: str = "Password"
) -> tuple[Any, ...]:
    live = {
        "hx_post": f"{PAGE}/policy",
        "hx_trigger": "input changed delay:400ms",
        "hx_target": "#pw-feedback",
        "hx_swap": "outerHTML",
        "hx_sync": "this:replace",
        "hx_disabled_elt": "unset",  # the form's own setting would grey out Save on every keystroke
    }
    return (
        PasswordInput(
            "password",
            label=label,
            autocomplete="new-password",
            required=True,
            hint=f"At least {min_length} characters. A few unrelated words work well.",
            error=errors.get("password"),
            **live,
        ),
        PolicyFeedback(),
        PasswordInput(
            "confirm",
            label="Confirm password",
            autocomplete="new-password",
            required=True,
            error=errors.get("confirm"),
        ),
    )


def CreateForm(
    min_length: int, values: Mapping[str, str] | None = None, errors: Mapping[str, str] | None = None
) -> Any:
    values = values or {}
    errors = errors or {}
    return DialogForm(
        "Add a user",
        Div(
            TextInput(
                "username",
                label="Username",
                value=values.get("username"),
                required=True,
                autocomplete="off",
                autocapitalize="none",
                spellcheck="false",
                maxlength="64",
                autofocus=True,
                hint="Used to sign in: lower-case letters, digits and . _ - @",
                error=errors.get("username"),
            ),
            TextInput(
                "display_name",
                label="Display name",
                value=values.get("display_name"),
                maxlength=str(MAX_DISPLAY_NAME),
                hint="Optional, shown in the console.",
                error=errors.get("display_name"),
            ),
            cls="form-grid sys-form-pair",
        ),
        Select(
            "role",
            label="Role",
            options=ROLES,
            value=values.get("role") or "operator",
            error=errors.get("role"),
        ),
        *_password_fields(min_length, errors),
        action=PAGE,
        submit="Create user",
        icon="user",
        sub="They sign in with this username and password.",
    )


def EditForm(
    target: UserRecord,
    me: UserSession,
    active_admins: int,
    values: Mapping[str, str] | None = None,
    errors: Mapping[str, str] | None = None,
) -> Any:
    values = values or {}
    errors = errors or {}
    rail = _self_or_last_admin(target, me, active_admins, "change the role of")
    role_attrs: dict[str, Any] = {"disabled": True} if rail and target.role == "admin" else {}
    return DialogForm(
        f"Edit {target.username}",
        TextInput(
            "display_name",
            label="Display name",
            value=values.get("display_name", target.display_name or ""),
            maxlength=str(MAX_DISPLAY_NAME),
            autofocus=True,
            hint="Leave empty to show the username.",
            error=errors.get("display_name"),
        ),
        Select(
            "role",
            label="Role",
            options=ROLES,
            value=values.get("role", target.role),
            hint=rail if role_attrs else "A new role applies to their next page load.",
            error=errors.get("role"),
            **role_attrs,
        ),
        action=f"{PAGE}/{target.id}",
        submit="Save changes",
        icon="pencil",
        sub=f"@{target.username}",
    )


def PasswordForm(
    target: UserRecord, me: UserSession, min_length: int, errors: Mapping[str, str] | None = None
) -> Any:
    errors = errors or {}
    mine = target.id == me.user_id
    note = (
        "Your other sessions are signed out; this one stays signed in."
        if mine
        else f"{target.username} is signed out everywhere and must use the new password."
    )
    current = (
        PasswordInput(
            "current",
            label="Current password",
            autocomplete="current-password",
            required=True,
            autofocus=True,
            error=errors.get("current"),
        )
        if mine
        else ""
    )
    return DialogForm(
        "Change your password" if mine else f"Reset password for {target.username}",
        Callout(note, tone="info"),
        Input(type="hidden", name="username", value=target.username),
        current,
        *_password_fields(min_length, errors, label="New password"),
        action=f"{PAGE}/{target.id}/password",
        submit="Set password",
        icon="key-round",
        sub="Confirm it is you with your current password."
        if mine
        else "Tell them the new password in person.",
    )


# --------------------------------------------------------------------------- pages
@router(PAGE, methods=["get"], name="admin_users")
def users_page(req: Request) -> Any:
    user = guard(req, Permission.USERS_MANAGE)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    model = load_model(svc)
    return shell(
        req,
        user,
        "Users",
        Div(UsersCard(model, user, svc.clock.now()), _help(model), cls="sys-split"),
        active="users",
        summary=Summary(model),
        actions=Btn("Add user", variant="primary", icon="plus", hx_get=f"{PAGE}/new", hx_target=DIALOG_BODY),
    )


@router(f"{PAGE}/new", methods=["get"], name="admin_users_new")
def users_new(req: Request) -> Any:
    user = guard(req, Permission.USERS_MANAGE)
    if not isinstance(user, UserSession):
        return user
    return CreateForm(services(req).auth.passwords.min_length)


@router(f"{PAGE}/policy", methods=["post"], name="admin_users_policy")
async def users_policy(req: Request) -> Any:
    user = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(user, UserSession):
        return user
    svc = services(req)
    form = await req.form()
    password = str(form.get("password", ""))
    if not password:
        return PolicyFeedback()
    try:
        svc.auth.passwords.check_policy(
            password, username=normalize_username(str(form.get("username", ""))), context=_brand_words(svc)
        )
    except PasswordPolicyError as exc:
        return PolicyFeedback(str(exc))
    return PolicyFeedback("Meets the password policy.", ok=True)


def _check_password(svc: Services, password: str, confirm_value: str, username: str) -> dict[str, str]:
    errors: dict[str, str] = {}
    try:
        svc.auth.passwords.check_policy(password, username=username, context=_brand_words(svc))
    except PasswordPolicyError as exc:
        errors["password"] = str(exc)
    if password != confirm_value:
        errors["confirm"] = "The two passwords don't match."
    return errors


@router(PAGE, methods=["post"], name="admin_users_create")
async def users_create(req: Request) -> Any:
    me = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    form = await req.form()
    username = normalize_username(str(form.get("username", "")))
    display = str(form.get("display_name", "")).strip()
    role = str(form.get("role", ""))
    values = {"username": username, "display_name": display, "role": role}
    errors: dict[str, str] = {}
    if (problem := validate_username(username)) is not None:
        errors["username"] = problem
    if len(display) > MAX_DISPLAY_NAME:
        errors["display_name"] = f"Use at most {MAX_DISPLAY_NAME} characters."
    if role not in dict(ROLES):
        errors["role"] = "Choose a role."
    errors |= _check_password(svc, str(form.get("password", "")), str(form.get("confirm", "")), username)
    min_length = svc.auth.passwords.min_length
    if errors:
        return CreateForm(min_length, values, errors)
    pw_hash = await svc.auth.passwords.hash_async(str(form.get("password", "")))
    try:
        record = await anyio.to_thread.run_sync(
            partial(svc.repo.create_user, username, role=role, pw_hash=pw_hash, display_name=display or None)
        )
    except ConflictError:
        return CreateForm(min_length, values, {"username": "That username is already taken."})
    audit(svc, req, me, "user_created", target=username, detail={"user_id": record.id, "role": role})
    return hx_done(
        req,
        *await _card(svc, me),
        redirect=PAGE,
        toast=f"Created {role} {username}.",
        close_dialog=True,
        retarget=f"#{CARD_ID}",
        reswap="outerHTML",
    )


@router(f"{PAGE}/{{user_id:int}}/edit", methods=["get"], name="admin_users_edit")
def users_edit(req: Request, user_id: int) -> Any:
    me = guard(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    target = _get_user(svc, user_id)
    if target is None:
        return hx_refuse(req, "That user no longer exists.", redirect=PAGE)
    return EditForm(target, me, len(_active_admins(svc.repo.list_users())))


@router(f"{PAGE}/{{user_id:int}}", methods=["post"], name="admin_users_update")
async def users_update(req: Request, user_id: int) -> Any:
    me = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    form = await req.form()
    display = str(form.get("display_name", "")).strip()
    role_raw = form.get("role")
    role = str(role_raw) if role_raw is not None else None
    values = {"display_name": display, **({"role": role} if role else {})}

    def work() -> tuple[UserRecord | None, dict[str, str], dict[str, Any], int]:
        with _LOCK:
            target = _get_user(svc, user_id)
            admins = len(_active_admins(svc.repo.list_users()))
            if target is None:
                return None, {}, {}, admins
            errors: dict[str, str] = {}
            new_role = target.role if role is None else role
            if len(display) > MAX_DISPLAY_NAME:
                errors["display_name"] = f"Use at most {MAX_DISPLAY_NAME} characters."
            if new_role not in dict(ROLES):
                errors["role"] = "Choose a role."
            elif new_role != target.role and target.role == "admin":
                rail = _self_or_last_admin(target, me, admins, "change the role of")
                if rail:
                    errors["role"] = rail
            if errors:
                return target, errors, {}, admins
            changes: dict[str, Any] = {}
            if (target.display_name or "") != display:
                changes["display_name"] = {"from": target.display_name, "to": display or None}
            if new_role != target.role:
                changes["role"] = {"from": target.role, "to": new_role}
            if changes:
                svc.repo.update_user(user_id, display_name=display or None, role=new_role)
            return target, {}, changes, admins

    target, errors, changes, admins = await anyio.to_thread.run_sync(work)
    if target is None:
        return hx_refuse(req, "That user no longer exists.", redirect=PAGE)
    if errors:
        return EditForm(target, me, admins, values, errors)
    if changes:
        audit(
            svc,
            req,
            me,
            "user_updated",
            target=target.username,
            detail={"user_id": user_id, "changes": changes},
        )
    if "role" in changes:  # sockets authorized under the old role re-authorize (architecture §4.2 rule 8)
        await svc.hub.close_user(user_id)
    return hx_done(
        req,
        *await _card(svc, me),
        redirect=PAGE,
        toast=f"Saved {target.username}." if changes else "Nothing changed.",
        kind="success" if changes else "info",
        close_dialog=True,
        retarget=f"#{CARD_ID}",
        reswap="outerHTML",
    )


@router(f"{PAGE}/{{user_id:int}}/password", methods=["get"], name="admin_users_password_form")
def users_password_form(req: Request, user_id: int) -> Any:
    me = guard(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    target = _get_user(svc, user_id)
    if target is None:
        return hx_refuse(req, "That user no longer exists.", redirect=PAGE)
    return PasswordForm(target, me, svc.auth.passwords.min_length)


async def _verify_current(
    svc: Services, req: Request, me: UserSession, target: UserRecord, current: str
) -> str | None:
    """Check your own current password like a sign-in (throttled; a failure is a ``login_fail``).
    Returns the field error, or None when it is right."""
    name = target.username.casefold()
    ip = client_ip(req)
    keys = login_keys(name, ip, device=svc.auth.sessions.remembered_device(device_cookie(req), target))
    throttle = svc.auth.login_throttle
    charge = throttle.attempt(*keys, subject=name)  # counts the failure up front, like a sign-in
    if not charge.allowed:
        return f"Too many wrong passwords. Try again in {span_text(max(1.0, charge.wait))}."
    valid, _ = await svc.auth.passwords.verify_async(current, target.pw_hash)
    if not valid:
        audit(
            svc,
            req,
            me,
            "login_fail",
            target=target.username,
            detail={"reason": "bad_password", "context": "password_change"},
        )
        return "That is not your current password."
    throttle.ok(keys[0])
    throttle.ok(keys[1], subject=name)
    return None


async def _close_sessions(svc: Services, hashes: list[str]) -> None:
    for sid_hash in hashes:
        await svc.hub.close_session(sid_hash)


def _end_sessions(svc: Services, user_id: int, *, keep: str | None) -> list[str]:
    """Delete a user's session rows (but ``keep``); returns the deleted hashes (worker thread)."""
    hashes = [s.sid_hash for s in svc.repo.list_sessions(user_id) if s.sid_hash != keep]
    for sid_hash in hashes:
        svc.auth.sessions.revoke_hash(sid_hash)
    return hashes


@router(f"{PAGE}/{{user_id:int}}/password", methods=["post"], name="admin_users_password")
async def users_password(req: Request, user_id: int) -> Any:
    me = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    form = await req.form()
    target = await anyio.to_thread.run_sync(_get_user, svc, user_id)
    if target is None:
        return hx_refuse(req, "That user no longer exists.", redirect=PAGE)
    password = str(form.get("password", ""))
    errors = _check_password(svc, password, str(form.get("confirm", "")), target.username)
    mine = target.id == me.user_id
    if mine and not errors:
        problem = await _verify_current(svc, req, me, target, str(form.get("current", "")))
        if problem:
            errors["current"] = problem
    if errors:
        return PasswordForm(target, me, svc.auth.passwords.min_length, errors)
    pw_hash = await svc.auth.passwords.hash_async(password)
    keep = me.sid_hash if mine else None

    def work() -> list[str]:
        svc.repo.set_password_hash(user_id, pw_hash)
        return _end_sessions(svc, user_id, keep=keep)

    ended = await anyio.to_thread.run_sync(work)
    await _close_sessions(svc, ended)
    if keep is None:
        await svc.hub.close_user(user_id)
    audit(
        svc,
        req,
        me,
        "user_password_reset",
        target=target.username,
        detail={"user_id": user_id, "sessions_ended": len(ended)},
    )
    return hx_done(
        req,
        *await _card(svc, me),
        redirect=PAGE,
        toast="Your password was changed." if mine else f"New password set for {target.username}.",
        close_dialog=True,
        retarget=f"#{CARD_ID}",
        reswap="outerHTML",
    )


@router(f"{PAGE}/{{user_id:int}}/disable", methods=["post"], name="admin_users_disable")
async def users_disable(req: Request, user_id: int) -> Any:
    me = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)

    def work() -> tuple[UserRecord | None, str | None, list[str]]:
        with _LOCK:
            target = _get_user(svc, user_id)
            if target is None:
                return None, "That user no longer exists.", []
            if not target.active:
                return target, f"{target.username} is already disabled.", []
            rail = _self_or_last_admin(target, me, len(_active_admins(svc.repo.list_users())), "disable")
            if rail:
                return target, rail, []
            svc.repo.update_user(user_id, active=False)
            return target, None, _end_sessions(svc, user_id, keep=None)

    target, refusal, ended = await anyio.to_thread.run_sync(work)
    if refusal or target is None:
        return hx_refuse(req, refusal or "That user no longer exists.", redirect=PAGE)
    await _close_sessions(svc, ended)
    await svc.hub.close_user(user_id)
    audit(
        svc,
        req,
        me,
        "user_disabled",
        target=target.username,
        detail={"user_id": user_id, "reason": "admin", "sessions_ended": len(ended)},
    )
    return hx_done(req, *await _card(svc, me), redirect=PAGE, toast=f"Disabled {target.username}.")


async def _reactivate(req: Request, user_id: int, *, unlock: bool) -> Any:
    me = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)

    def work() -> tuple[UserRecord | None, list[str]]:
        target = _get_user(svc, user_id)
        if target is None:
            return None, []
        if unlock:
            svc.repo.unlock_user(user_id)
        else:
            svc.repo.update_user(user_id, active=True)
        return target, [u.username for u in svc.repo.list_users()]

    target, usernames = await anyio.to_thread.run_sync(work)
    if target is None:
        return hx_refuse(req, "That user no longer exists.", redirect=PAGE)
    detail: dict[str, Any] = {"user_id": user_id, "failures": target.consecutive_failures}
    if unlock:  # also lift the sign-in backoff, or the first attempt after unlocking still waits
        name = target.username.casefold()
        keys = {f"u:{name}", *(k for k, _ in _throttled(svc, usernames).get(name, []))}
        for key in keys:
            svc.auth.login_throttle.reset(key)
        detail["throttle_keys_cleared"] = len(keys)
    action = "user_unlocked" if unlock else "user_enabled"
    audit(svc, req, me, action, target=target.username, detail=detail)
    verb = "Unlocked" if unlock else "Enabled"
    return hx_done(req, *await _card(svc, me), redirect=PAGE, toast=f"{verb} {target.username}.")


@router(f"{PAGE}/{{user_id:int}}/enable", methods=["post"], name="admin_users_enable")
async def users_enable(req: Request, user_id: int) -> Any:
    return await _reactivate(req, user_id, unlock=False)


@router(f"{PAGE}/{{user_id:int}}/unlock", methods=["post"], name="admin_users_unlock")
async def users_unlock(req: Request, user_id: int) -> Any:
    return await _reactivate(req, user_id, unlock=True)


@router(f"{PAGE}/{{user_id:int}}/sessions", methods=["post"], name="admin_users_sessions")
async def users_sessions(req: Request, user_id: int) -> Any:
    me = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)
    target = await anyio.to_thread.run_sync(_get_user, svc, user_id)
    if target is None:
        return hx_refuse(req, "That user no longer exists.", redirect=PAGE)
    keep = me.sid_hash if target.id == me.user_id else None
    ended = await anyio.to_thread.run_sync(partial(_end_sessions, svc, user_id, keep=keep))
    await _close_sessions(svc, ended)
    if ended:
        audit(
            svc,
            req,
            me,
            "session_revoked",
            target=target.username,
            detail={"user_id": user_id, "count": len(ended), "scope": "user"},
        )
    count = len(ended)
    message = f"Ended {count} session{'s' if count != 1 else ''} of {target.username}."
    return hx_done(
        req, *await _card(svc, me), redirect=PAGE, toast=message if count else "No sessions to end."
    )


@router(f"{PAGE}/{{user_id:int}}/delete", methods=["post"], name="admin_users_delete")
async def users_delete(req: Request, user_id: int) -> Any:
    me = await guard_async(req, Permission.USERS_MANAGE)
    if not isinstance(me, UserSession):
        return me
    svc = services(req)

    def work() -> tuple[UserRecord | None, str | None, list[str]]:
        with _LOCK:
            target = _get_user(svc, user_id)
            if target is None:
                return None, "That user no longer exists.", []
            rail = _self_or_last_admin(target, me, len(_active_admins(svc.repo.list_users())), "delete")
            if rail:
                return target, rail, []
            ended = [s.sid_hash for s in svc.repo.list_sessions(user_id)]
            svc.repo.delete_user(user_id)  # cascades to the session rows
            return target, None, ended

    target, refusal, ended = await anyio.to_thread.run_sync(work)
    if refusal or target is None:
        return hx_refuse(req, refusal or "That user no longer exists.", redirect=PAGE)
    await _close_sessions(svc, ended)
    await svc.hub.close_user(user_id)
    audit(
        svc,
        req,
        me,
        "user_deleted",
        target=target.username,
        detail={"user_id": user_id, "role": target.role, "sessions_ended": len(ended)},
    )
    return hx_done(req, *await _card(svc, me), redirect=PAGE, toast=f"Deleted {target.username}.")
