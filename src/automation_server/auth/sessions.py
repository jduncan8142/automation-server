"""Server-side login sessions and the login flow (architecture §9.1-9.2, §4.2 rule 8).

The session cookie (``as_session`` / ``__Host-as_session``) is Starlette-signed and holds only
``{"sid": <token_urlsafe(32)>}``. The ``sessions`` table stores ``sha256(sid)``; the raw sid never
touches the DB. Idle timeout 30 min, absolute 12 h (``security.session_idle_minutes`` /
``session_absolute_hours``); ``last_seen_at`` is written at most once a minute. Logout, password change
and user disable delete the rows; admins list and kill sessions; sockets opened with a session are
re-checked every 60 s (:func:`session_watchdog`).

Login (:func:`authenticate`) follows architecture §9.1: throttle ``u:``/``ip:`` (429 + Retry-After),
verify off the event loop against a dummy hash for unknown users, count the failure on the account and
**disable it at** ``security.hard_disable_after`` (100) consecutive failures (deleting the user's
sessions at once), transparently re-hash on a profile change, and **rotate** the session (the old sid's
row is deleted, a fresh sid is created). Details that keep it robust:

- *No enumeration by timing.* For a known username the failure counter is bumped **while** the
  password is verified (a speculative ``record_login_failure`` that a success resets), so the DB write
  overlaps the Argon2 work instead of following it; unknown and known usernames answer after the
  same verify.
- *Usernames longer than 64 characters* are unknown without a lookup and share one throttle key.
- *Remembered devices* (``auth.devices``). A browser whose ``as_device`` cookie holds a valid tag for
  the account is throttled on its own ``u:<name>@device:<id>`` key, so an attacker elsewhere holding
  ``u:<name>`` locked cannot lock the real user out (NIST SP 800-63B), and that user's next sign-in
  resets the failure counter before the hard disable is reached. The cookie is stateless and keyed by
  ``secrets/session_key``, so it survives restarts and address changes; every sign-in re-issues it
  (:attr:`LoginResult.device_cookie`). Its failures still count towards the hard disable.
- A success resets ``u:`` but resets ``ip:`` only when every failure on it was for this username;
  otherwise it only takes back the failure this attempt charged in advance (``Throttle.refund``), so
  correct logins from a shared address never build up a backoff.
- *Alerts.* Crossing :data:`FAILURE_ALERT_THRESHOLDS` consecutive failures logs a warning and audits
  ``login_failures_alert``, so the hard disable is never silent.
- *Coalesced refusals.* A throttled refusal is audited at most once a minute per key (with the count of
  the ones suppressed); when more than ``Passwords.max_waiting`` verifies are queued the attempt is
  shed with ``429`` before anything is charged.
- *Typed names stay private.* What someone typed into the username field may be a password, so a
  ``login_fail`` row names the account only when it exists; otherwise its actor is
  ``unknown user #<8 hex>`` (a keyed hash, :meth:`SessionService.masked_username`), so repeated attempts
  still correlate but operators reading the audit log or its export never see the text.

The handler then calls :func:`start_session` on ``req.session``::

    form = await req.form()                      # read secrets explicitly (architecture §4.2 rule 5)
    result = await authenticate(svc.repo, svc.auth.passwords, svc.auth.login_throttle,
                                svc.auth.sessions, username=str(form.get("username", "")),
                                password=str(form.get("password", "")), ip=client_ip(req),
                                user_agent=req.headers.get("user-agent"), old_sid=session_sid(req.session),
                                device=device_cookie(req),
                                disable_after=svc.settings.security.hard_disable_after, audit=svc.audit)
    if result.throttled:   ... 429 with Retry-After: retry_after_header(result.retry_after)
    if result.disabled:    svc.hub.close_user(result.user.id)   # sockets close at once (§4.2 rule 8)
    if not result.ok:      ... 401 "Invalid username or password." (one generic message)
    start_session(req.session, result.sid); response = Redirect("/admin")
    set_device_cookie(response, result.device_cookie, https=svc.settings.server.https)

All :class:`SessionService` methods are synchronous (DB); async callers use ``anyio.to_thread``.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import anyio

from automation_server.auth.devices import RememberedDevices
from automation_server.auth.permissions import Role
from automation_server.auth.throttle import MAX_KEY_NAME_LENGTH, AuditSink, Throttle, login_keys
from automation_server.clock import Clock
from automation_server.core.model import ActorType
from automation_server.db.repo import NotFoundError

if TYPE_CHECKING:
    from automation_server.auth.passwords import Passwords
    from automation_server.db.repo import Repo, SessionRecord, UserRecord

__all__ = [
    "BUSY_KEY",
    "FAILURE_ALERT_THRESHOLDS",
    "MAX_USERNAME_LENGTH",
    "SESSION_SID_KEY",
    "TOUCH_INTERVAL_S",
    "UNKNOWN_USER",
    "USERNAME_RE",
    "LoginResult",
    "SessionService",
    "UserSession",
    "authenticate",
    "end_session",
    "hash_sid",
    "normalize_username",
    "session_sid",
    "session_watchdog",
    "start_session",
    "validate_username",
]

log = logging.getLogger(__name__)

SESSION_SID_KEY: Final = "sid"
"""Key inside the signed cookie payload."""

TOUCH_INTERVAL_S: Final = 60.0
"""``last_seen_at`` is written at most this often per session."""

RECHECK_INTERVAL_S: Final = 60.0
"""Sockets opened with a session re-check it this often (architecture §4.2 rule 8)."""

MAX_USERNAME_LENGTH: Final = MAX_KEY_NAME_LENGTH
"""Longer names cannot exist (``Repo.create_user``): they are unknown users without a lookup."""

FAILURE_ALERT_THRESHOLDS: Final = (10, 50)
"""Consecutive login failures at which a warning is logged and ``login_failures_alert`` audited."""

BUSY_KEY: Final = "login:busy"
"""Coalescing key for logins shed because too many verifies are queued."""

UNKNOWN_USER: Final = "unknown user"
"""Start of the audit actor of a sign-in under a name no account has (``masked_username``)."""


def hash_sid(sid: str) -> str:
    """``sha256(sid)`` hex — the ``sessions.sid_hash`` primary key."""
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()


def normalize_username(raw: str) -> str:
    """Usernames are stored stripped and lower-case (``user create``); passwords are never touched."""
    return raw.strip().lower()


USERNAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9._@-]{0,63}$")
"""What a (normalized) username may look like, wherever an account is created."""


def validate_username(name: str) -> str | None:
    """None when the normalized ``name`` may be used for a new account, else why not.

    One rule for ``/setup``, Admin → Users and ``automation-server user create``: 1-64 of
    ``a-z 0-9 . _ - @``, starting with a letter or digit, and never ending in ``@<IP address>`` — that
    would read like the per-client sign-in throttle key of another account (``u:<name>@<addr>``)."""
    if not USERNAME_RE.fullmatch(name):
        return "Use 1-64 lower-case letters, digits or . _ - @, starting with a letter or digit."
    head, sep, tail = name.rpartition("@")
    if sep and head:
        try:
            ipaddress.ip_address(tail)
        except ValueError:
            return None
        return "Don't end a username with @ and an IP address."
    return None


def session_sid(session: Mapping[str, Any] | None) -> str | None:
    """The raw sid in a Starlette session mapping (``conn.session``), or None."""
    sid = (session or {}).get(SESSION_SID_KEY)
    return sid if isinstance(sid, str) and sid else None


def start_session(session: MutableMapping[str, Any], sid: str) -> None:
    """Put a fresh sid into the cookie session, dropping anything that was there (rotation)."""
    session.clear()
    session[SESSION_SID_KEY] = sid


def end_session(session: MutableMapping[str, Any]) -> None:
    """Empty the cookie session (Starlette then expires the cookie)."""
    session.clear()


@dataclass(frozen=True, slots=True)
class UserSession:
    """A validated, live login session."""

    sid_hash: str
    user_id: int
    username: str
    role: str
    display_name: str | None
    created_at: datetime
    expires_at: datetime


class SessionService:
    """Create, validate and revoke login sessions."""

    def __init__(
        self,
        repo: Repo,
        clock: Clock,
        *,
        idle_minutes: int = 30,
        absolute_hours: int = 12,
        key: bytes | None = None,
    ) -> None:
        """``key`` (``SecretStore.login_key``) keys remembered-device tags and masked usernames; without
        one a random per-process key is used (tests), so remembered devices then last until a restart."""
        self.repo = repo
        self.clock = clock
        self.idle_minutes = idle_minutes
        self.absolute_hours = absolute_hours
        root = key if key is not None else secrets.token_bytes(32)
        self.devices = RememberedDevices(hmac.new(root, b"remembered-device", hashlib.sha256).digest())
        self._name_key = hmac.new(root, b"unknown-username", hashlib.sha256).digest()

    # ------------------------------------------------------------------ remembered devices
    def remembered_device(self, cookie: str | None, user: UserRecord) -> str | None:
        """The device id when the raw ``as_device`` value remembers ``user`` (see ``auth.devices``)."""
        return self.devices.device_for(self.devices.parse(cookie), user)

    def remember_device(self, cookie: str | None, user: UserRecord) -> str:
        """The ``as_device`` value to set after ``user`` signed in from the browser holding ``cookie``."""
        return self.devices.remember(self.devices.parse(cookie), user)

    def masked_username(self, name: str) -> str:
        """``unknown user #<8 hex>``: the audit actor for a sign-in under a name no account has. A keyed
        hash, so repeats correlate without revealing what was typed (it may be a password)."""
        digest = hmac.new(self._name_key, name[:256].encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{UNKNOWN_USER} #{digest[:8]}"

    @property
    def idle(self) -> timedelta:
        return timedelta(minutes=self.idle_minutes)

    @property
    def absolute(self) -> timedelta:
        return timedelta(hours=self.absolute_hours)

    # ------------------------------------------------------------------ lifecycle
    def create(self, user_id: int, *, ip: str | None = None, user_agent: str | None = None) -> str:
        """Create a session row and return the **raw** sid for the cookie (rotation on login)."""
        sid = secrets.token_urlsafe(32)
        self.repo.create_session(
            sid_hash=hash_sid(sid),
            user_id=user_id,
            expires_at=self.clock.now() + self.absolute,
            ip=ip,
            user_agent=user_agent,
        )
        return sid

    def rotate(
        self, old_sid: str | None, user_id: int, *, ip: str | None = None, user_agent: str | None = None
    ) -> str:
        """Delete the session of ``old_sid`` (if any) and create a fresh one (ASVS 7.2.4)."""
        if old_sid:
            self.repo.delete_session(hash_sid(old_sid))
        return self.create(user_id, ip=ip, user_agent=user_agent)

    def resolve(self, sid: str | None) -> UserSession | None:
        """The live session for a raw sid, or None (unknown, expired, idle, or user disabled).

        Touches ``last_seen_at`` at most once a minute."""
        if not sid:
            return None
        return self.resolve_hash(hash_sid(sid), touch=True)

    def resolve_hash(self, sid_hash: str, *, touch: bool = False) -> UserSession | None:
        """Like :meth:`resolve` for a stored hash (used by the 60 s socket re-check).

        ``touch`` defaults to False here: an open socket alone does not keep a session from idling out.
        Expired, idle and orphaned rows (deleted or disabled user) are deleted when seen."""
        record = self.repo.get_session(sid_hash)
        if record is None:
            return None
        now = self.clock.now()
        if now >= record.expires_at or now - record.last_seen_at >= self.idle:
            self.repo.delete_session(sid_hash)
            return None
        user = self.repo.get_user(record.user_id)
        if user is None or not user.active or user.role not in {r.value for r in Role}:
            self.repo.delete_session(sid_hash)
            return None
        if touch and (
            (now - record.last_seen_at).total_seconds() >= TOUCH_INTERVAL_S
            or record.last_seen_at > now + timedelta(seconds=TOUCH_INTERVAL_S)  # wall clock stepped back
        ):
            self.repo.touch_session(sid_hash, at=now)
        return UserSession(
            sid_hash=sid_hash,
            user_id=user.id,
            username=user.username,
            role=user.role,
            display_name=user.display_name,
            created_at=record.created_at,
            expires_at=record.expires_at,
        )

    # ------------------------------------------------------------------ revocation
    def revoke(self, sid: str) -> bool:
        """Logout: delete the session of a raw sid."""
        return bool(sid) and self.repo.delete_session(hash_sid(sid))

    def revoke_hash(self, sid_hash: str) -> bool:
        """Admin "kill session"."""
        return self.repo.delete_session(sid_hash)

    def revoke_user(self, user_id: int, *, except_sid_hash: str | None = None) -> int:
        """Delete every session of a user (password change, disable, delete)."""
        return self.repo.delete_user_sessions(user_id, except_sid_hash=except_sid_hash)

    def list_sessions(self, user_id: int | None = None) -> list[SessionRecord]:
        """Admin session list (newest first); records carry ``sid_hash`` for :meth:`revoke_hash`."""
        return self.repo.list_sessions(user_id)

    def purge_expired(self) -> int:
        """Housekeeping: delete expired and idle sessions; returns the count."""
        return self.repo.delete_expired_sessions(idle=self.idle, now=self.clock.now())


# --------------------------------------------------------------------------- socket re-check
async def session_watchdog(
    sessions: SessionService, sid_hash: str, clock: Clock, *, interval_s: float = RECHECK_INTERVAL_S
) -> None:
    """Return once the session ``sid_hash`` is no longer valid, checking every ``interval_s``.

    A socket handler runs this as a task next to its receive loop and closes with 4401 when it
    finishes (architecture §4.2 rule 8). Immediate closes on logout/kill/disable come from the hub
    (``Hub.close_session`` / ``close_user``); this loop is the backstop for everything else (idle and
    absolute expiry, a CLI ``user disable`` in another process)."""
    while True:
        await clock.sleep(interval_s)
        live = await anyio.to_thread.run_sync(partial(sessions.resolve_hash, sid_hash, touch=False))
        if live is None:
            return


# --------------------------------------------------------------------------- login flow
@dataclass(frozen=True, slots=True)
class LoginResult:
    """Outcome of :func:`authenticate`: ``ok`` → start the session; ``throttled`` → ``429`` with
    ``Retry-After``; otherwise ``401`` with one generic message."""

    ok: bool
    sid: str | None = None
    """The new raw sid (put it into the cookie with :func:`start_session`)."""
    user: UserRecord | None = None
    """The user on success, and on the failure that disabled the account (close its sockets)."""
    retry_after: float = 0.0
    """Seconds before the next attempt is allowed (also set on a plain failure that started a wait)."""
    throttled: bool = False
    """True when the attempt was refused without checking the password."""
    disabled: bool = False
    """True when this failure disabled the account (hard cap reached); its sessions are already gone,
    the handler closes its sockets with ``hub.close_user(result.user.id)``."""
    device_cookie: str | None = None
    """On success: the ``as_device`` value to set (``auth.devices.set_device_cookie``), remembering this
    browser for the account."""


async def authenticate(
    repo: Repo,
    passwords: Passwords,
    throttle: Throttle,
    sessions: SessionService,
    *,
    username: str,
    password: str,
    ip: str | None,
    user_agent: str | None = None,
    old_sid: str | None = None,
    device: str | None = None,
    disable_after: int = 100,
    audit: AuditSink | None = None,
) -> LoginResult:
    """Run one login attempt (see the module docstring). Never raises for bad credentials.

    ``device`` is the raw ``as_device`` cookie of the request (``auth.devices``), if any."""
    name = normalize_username(username)
    lookup = bool(name) and len(name) <= MAX_USERNAME_LENGTH
    find = partial(repo.get_user_by_username, name)
    user: UserRecord | None = None
    if passwords.busy():  # shed load before charging anything: the verify queue is full
        refused = throttle.refusal(BUSY_KEY, 1.0)
        if refused.audit:  # coalesced: the lookup only names the row (masked for unknown names)
            user = await anyio.to_thread.run_sync(find) if lookup else None
            _audit(audit, "login_fail", _actor(sessions, name, user), ip, refused.refusal_detail("busy"))
        return LoginResult(ok=False, retry_after=1.0, throttled=True)
    remembered = sessions.devices.parse(device) if lookup else None
    if remembered is not None:  # which throttle key applies depends on the account the cookie names
        user = await anyio.to_thread.run_sync(find)
    device_id = sessions.devices.device_for(remembered, user) if user is not None else None
    keys = login_keys(name, ip, device=device_id)
    charge = throttle.attempt(*keys, subject=name if lookup else None)  # counts the failure up front
    if not charge.allowed:
        if charge.audit:  # coalesced, see ``auth.throttle``
            if remembered is None and lookup:
                user = await anyio.to_thread.run_sync(find)
            _audit(audit, "login_fail", _actor(sessions, name, user), ip, charge.refusal_detail("throttled"))
        return LoginResult(ok=False, retry_after=charge.wait, throttled=True)
    extra = charge.allowed_detail()

    if lookup and remembered is None:
        user = await anyio.to_thread.run_sync(find)
    count = 0

    async def bump_failures(user_id: int) -> None:
        nonlocal count
        try:  # speculative: a success resets it; overlapping the verify hides the write's cost
            count = await anyio.to_thread.run_sync(repo.record_login_failure, user_id)
        except NotFoundError:  # deleted meanwhile
            count = 0

    async with anyio.create_task_group() as tg:
        if user is not None:
            tg.start_soon(bump_failures, user.id)
        valid, new_hash = await passwords.verify_async(password, user.pw_hash if user else None)

    if user is None or not valid or not user.active:
        retry = max(throttle.wait(key) for key in keys)  # the failure was charged above
        disabled = False
        if user is not None and not valid:
            previous = user.consecutive_failures
            for threshold in FAILURE_ALERT_THRESHOLDS:
                if previous < threshold <= count < disable_after:
                    log.warning("user %r has %d consecutive failed logins", user.username, count)
                    _audit(audit, "login_failures_alert", user.username, ip, {"failures": count})
            if user.active and count >= disable_after:
                disabled = await anyio.to_thread.run_sync(partial(_disable, repo, sessions, user.id))
                if disabled:
                    log.warning("user %r disabled after %d consecutive failed logins", user.username, count)
                    detail = {"reason": "failed_logins", "failures": count}
                    _audit(audit, "user_disabled", user.username, ip, detail)
        reason = "unknown_user" if user is None else ("bad_password" if not valid else "inactive")
        _audit(audit, "login_fail", _actor(sessions, name, user), ip, {"reason": reason, **extra})
        return LoginResult(ok=False, retry_after=retry, disabled=disabled, user=user if disabled else None)

    throttle.ok(keys[0])
    throttle.ok(keys[1], subject=name)  # only if this address tried no other username
    throttle.refund(keys[1], at=charge.stamp)  # else take back this attempt's own advance failure

    def _finish() -> str:
        if new_hash:  # profile changed: transparent upgrade, not a password change
            repo.set_password_hash(user.id, new_hash, changed=False)
        repo.record_login_success(user.id)
        return sessions.rotate(old_sid, user.id, ip=ip, user_agent=user_agent)

    sid = await anyio.to_thread.run_sync(_finish)
    remember = sessions.remember_device(device, user)
    _audit(audit, "login_ok", user.username, ip, {"user_id": user.id, **extra})
    return LoginResult(ok=True, sid=sid, user=user, device_cookie=remember)


def _disable(repo: Repo, sessions: SessionService, user_id: int) -> bool:
    """Hard disable: deactivate the account and delete its sessions (worker thread)."""
    if repo.update_user(user_id, active=False) is None:
        return False
    sessions.revoke_user(user_id)
    return True


def _actor(sessions: SessionService, name: str, user: UserRecord | None) -> str:
    """The audit actor of a sign-in attempt: the account's name, or a masked stand-in for a name no
    account has (what was typed may be a password)."""
    return user.username if user is not None else sessions.masked_username(name)


def _audit(
    audit: AuditSink | None, action: str, actor: str, ip: str | None, detail: Mapping[str, Any]
) -> None:
    if audit is not None:
        audit.record(action, actor_type=ActorType.USER, actor_id=actor[:64] or None, detail=detail, ip=ip)
