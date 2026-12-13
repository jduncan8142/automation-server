"""Panel (kiosk) authorization: pairing, allowlist, open (architecture §9.6).

- **pairing** (default): the admin issues a 6-digit code (10 min, only its hash stored, single use;
  issuing a new code for a panel burns that panel's older ones). The stored hash is
  ``HMAC-SHA256(code_key, "pair:" + code)`` when :class:`PanelAuth` gets a ``code_key`` (a server
  secret from ``secrets/``), so a copy of the DB or a backup does not give away an outstanding code by
  brute-forcing the 10⁶ code space; codes stored by a keyless instance (plain SHA-256) still redeem.
  The kiosk types it at ``/pair``; the
  server creates a ``panel_tokens`` row and sets ``as_panel=<token_id>.<secret>`` (HttpOnly,
  SameSite=Strict, Path=/, Max-Age=34560000; only ``sha256(secret)`` is stored), re-issued on every panel
  page load (:func:`set_panel_cookie`). Revoking calls the registered revoke listeners so the hub can
  close that token's sockets with 4401.
- **allowlist**: the request IP must match the panel's ``allowed_cidrs``; ``/kiosk`` maps IP → panel.
- **open**: no credential for the main page (the advanced page still needs the PIN); the holder is the
  client IP.

The mode is the site setting ``panel.auth_mode`` unless the panel overrides it. Only the mode in force
counts: a pairing cookie means nothing for an ``allowlist`` panel and vice versa.

``POST /pair`` uses :func:`attempt_pairing` (or :func:`attempt_pairing_async`): throttled per IP **and**
globally (keys ``pair:ip:<addr>`` / ``pair:global``; the global wait is capped at 60 s, see
``auth.throttle``), and 10 failures from any source while a code is outstanding burn every outstanding
code (the admin issues a new one). The failure budget is shared by all outstanding codes and only
starts again from zero once no code is outstanding: issuing or redeeming another panel's code does not
refresh it. Throttled refusals are audited coalesced (at most one row a minute per blocking key).

The burn rule bounds guessing but lets anyone who can reach ``/pair`` cancel the outstanding codes with
ten wrong guesses (and hold ``pair:global`` locked). ``security.pair_cidrs`` closes that lever: when set,
an attempt from outside those networks is refused (``PairingAttempt.forbidden``) before anything is
charged or counted, so only the kiosks' own network can burn codes.

Client IPs come from ``auth.guards.client_ip`` — uvicorn's peer address, never ``X-Forwarded-For``
unless ``server.proxy_headers`` is configured (then uvicorn itself rewrites the peer). Methods are sync
(DB); async callers use ``anyio.to_thread``.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import anyio
from starlette.responses import Response

from automation_server.audit import target_panel
from automation_server.auth import PANEL_COOKIE, cookie_name
from automation_server.auth.throttle import AuditSink, Throttle, pair_keys
from automation_server.clock import Clock
from automation_server.core.model import ActorType, PanelAuthMode
from automation_server.db.repo import ConflictError

if TYPE_CHECKING:
    from automation_server.db.repo import PanelRecord, Repo

__all__ = [
    "PAIRING_BURN_AFTER",
    "PAIRING_CODE_TTL_S",
    "PANEL_COOKIE_MAX_AGE",
    "PairingAttempt",
    "PairingResult",
    "PanelAuth",
    "PanelCredential",
    "attempt_pairing",
    "attempt_pairing_async",
    "hash_pairing_code",
    "ip_in_networks",
    "normalize_ip",
    "panel_cookie_name",
    "set_panel_cookie",
]

log = logging.getLogger(__name__)

PANEL_COOKIE_MAX_AGE: Final = 34_560_000  # 400 days, the browser cap
PAIRING_CODE_TTL_S: Final = 600
PAIRING_BURN_AFTER: Final = 10
PAIRING_CODE_DIGITS: Final = 6
TOKEN_TOUCH_INTERVAL_S: Final = 60.0
_TOKEN_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SECRET_RE: Final = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_CODE_RE: Final = re.compile(rf"^\d{{{PAIRING_CODE_DIGITS}}}$")

RevokeListener = Callable[[str], None]
"""Called with each revoked token id (possibly from a worker thread: hand off to the loop yourself)."""


# --------------------------------------------------------------------------- networks
def normalize_ip(value: str | None) -> str | None:
    """A canonical IP string (IPv4-mapped IPv6 → IPv4), or None when ``value`` is not an IP."""
    if not value:
        return None
    try:
        ip = ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


def ip_in_networks(
    value: str | None, networks: Iterable[str | ipaddress.IPv4Network | ipaddress.IPv6Network]
) -> bool:
    """True when ``value`` is an IP inside any of ``networks`` (CIDR strings or network objects)."""
    ip_text = normalize_ip(value)
    if ip_text is None:
        return False
    ip = ipaddress.ip_address(ip_text)
    for net in networks:
        try:
            network = net if not isinstance(net, str) else ipaddress.ip_network(net.strip(), strict=False)
        except ValueError:
            continue
        if ip.version == network.version and ip in network:
            return True
    return False


# --------------------------------------------------------------------------- hashing / cookies
def hash_pairing_code(code: str, key: bytes | None = None) -> str:
    """``HMAC-SHA256(key, "pair:" + code)``, or ``sha256("pair:" + code)`` without a key.

    The code space is small (10⁶), so only the keyed form keeps a DB copy from revealing a live code."""
    message = f"pair:{code}".encode()
    if key:
        return hmac.new(key, message, hashlib.sha256).hexdigest()
    return hashlib.sha256(message).hexdigest()


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def panel_cookie_name(*, https: bool) -> str:
    """``as_panel`` on plain HTTP, ``__Host-as_panel`` over HTTPS."""
    return cookie_name(PANEL_COOKIE, https=https)


def set_panel_cookie(response: Response, value: str, *, https: bool) -> None:
    """Set (or re-issue, sliding the 400-day lifetime) the ``as_panel`` cookie."""
    response.set_cookie(
        panel_cookie_name(https=https),
        value,
        max_age=PANEL_COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="strict",
        secure=https,
    )


def _parse_cookie(cookie: str | None) -> tuple[str, str] | None:
    if not cookie:
        return None
    token_id, sep, secret = cookie.strip().partition(".")
    if not sep or not _TOKEN_ID_RE.fullmatch(token_id) or not _SECRET_RE.fullmatch(secret):
        return None
    return token_id, secret


# --------------------------------------------------------------------------- records
@dataclass(frozen=True, slots=True)
class PanelCredential:
    """Who is asking, as far as panel authorization is concerned."""

    panel_id: int
    slug: str
    mode: PanelAuthMode
    holder: str
    """Stable holder id for throttles and elevation binding: ``token:<id>`` or ``ip:<addr>``."""
    token_id: str | None = None


@dataclass(frozen=True, slots=True)
class PairingResult:
    credential: PanelCredential
    cookie_value: str
    """``<token_id>.<secret>`` for the ``as_panel`` cookie (only the secret's hash is stored)."""


class PanelAuth:
    """Resolve panel credentials and run the pairing flow. Methods are sync (DB)."""

    def __init__(
        self,
        repo: Repo,
        clock: Clock,
        *,
        code_ttl_s: int = PAIRING_CODE_TTL_S,
        burn_after_failures: int = PAIRING_BURN_AFTER,
        code_key: bytes | None = None,
    ) -> None:
        """``code_key`` keys the stored code hashes (pass the same server secret wherever codes are
        issued or redeemed — the server and the CLI)."""
        self.repo = repo
        self.clock = clock
        self.code_ttl_s = code_ttl_s
        self.burn_after_failures = burn_after_failures
        self._code_key = code_key or None
        self._lock = threading.Lock()
        self._failures = 0
        self._revoke_listeners: list[RevokeListener] = []

    # ------------------------------------------------------------------ modes
    def mode_for(self, slug: str) -> PanelAuthMode | None:
        """The effective auth mode of a panel (its override, else the site setting); None if unknown."""
        record = self.repo.get_panel_record(slug)
        if record is None:
            return None
        return self._mode(record)

    def _mode(self, record: PanelRecord) -> PanelAuthMode:
        if record.auth_mode is not None:
            return record.auth_mode
        return PanelAuthMode(self.repo.get_setting("panel.auth_mode"))

    # ------------------------------------------------------------------ resolution
    def resolve(self, slug: str, *, cookie: str | None, client_ip: str | None) -> PanelCredential | None:
        """The credential this request holds for panel ``slug``, or None."""
        record = self.repo.get_panel_record(slug)
        if record is None:
            return None
        return self._resolve_record(record, cookie=cookie, client_ip=client_ip)

    def resolve_any(self, *, cookie: str | None, client_ip: str | None) -> PanelCredential | None:
        """For ``/kiosk``: the panel this device is paired/allowlisted for, or None.

        A valid pairing cookie wins; otherwise the first ``allowlist`` panel (by id) whose CIDRs contain
        the client IP. ``open`` panels have no credential to find (see :meth:`resolve_kiosk`)."""
        parsed = _parse_cookie(cookie)
        if parsed is not None:
            token = self.repo.get_panel_token(parsed[0])
            if token is not None and not token.revoked:
                record = self.repo.get_panel_record_by_id(token.panel_id)
                if record is not None:
                    found = self._resolve_record(record, cookie=cookie, client_ip=client_ip)
                    if found is not None and found.mode is PanelAuthMode.PAIRING:
                        return found
        ip = normalize_ip(client_ip)
        if ip is None:
            return None
        for record in self.repo.list_panel_records():
            if self._mode(record) is PanelAuthMode.ALLOWLIST and ip_in_networks(ip, record.allowed_cidrs):
                return PanelCredential(record.id, record.slug, PanelAuthMode.ALLOWLIST, f"ip:{ip}")
        return None

    def resolve_kiosk(
        self, *, cookie: str | None, client_ip: str | None, requested_slug: str | None = None
    ) -> PanelCredential | None:
        """Everything ``/kiosk`` needs: :meth:`resolve_any`, then ``open`` mode — the requested panel
        (``/kiosk?panel=<slug>``) if it is open, else the only panel when exactly one exists and it is
        open."""
        found = self.resolve_any(cookie=cookie, client_ip=client_ip)
        if found is not None:
            return found
        if requested_slug:
            record = self.repo.get_panel_record(requested_slug)
            candidates = [record] if record is not None else []
        else:
            candidates = self.repo.list_panel_records()
            candidates = candidates if len(candidates) == 1 else []
        for record in candidates:
            if self._mode(record) is PanelAuthMode.OPEN:
                return self._resolve_record(record, cookie=cookie, client_ip=client_ip)
        return None

    def _resolve_record(
        self, record: PanelRecord, *, cookie: str | None, client_ip: str | None
    ) -> PanelCredential | None:
        mode = self._mode(record)
        if mode is PanelAuthMode.OPEN:
            return PanelCredential(record.id, record.slug, mode, f"ip:{normalize_ip(client_ip) or 'unknown'}")
        if mode is PanelAuthMode.ALLOWLIST:
            ip = normalize_ip(client_ip)
            if ip is None or not ip_in_networks(ip, record.allowed_cidrs):
                return None
            return PanelCredential(record.id, record.slug, mode, f"ip:{ip}")
        parsed = _parse_cookie(cookie)
        if parsed is None:
            return None
        token_id, secret = parsed
        token = self.repo.get_panel_token(token_id)
        if token is None or token.revoked or token.panel_id != record.id:
            return None
        if not hmac.compare_digest(_hash_secret(secret), token.secret_hash):
            return None
        self._touch_token(token_id, token.last_seen_at, token.last_ip, client_ip)
        return PanelCredential(record.id, record.slug, mode, f"token:{token_id}", token_id)

    def _touch_token(
        self, token_id: str, last_seen: datetime | None, last_ip: str | None, client_ip: str | None
    ) -> None:
        now = self.clock.now()
        ip = normalize_ip(client_ip)
        stale = last_seen is None or (now - last_seen).total_seconds() >= TOKEN_TOUCH_INTERVAL_S
        if stale or (ip is not None and ip != last_ip):
            self.repo.touch_panel_token(token_id, ip=ip)

    # ------------------------------------------------------------------ pairing
    def issue_pairing_code(self, slug: str, *, created_by: int | None = None) -> tuple[str, datetime]:
        """Create a single-use 6-digit code for a panel; returns ``(code, expires_at)``.

        Burns the panel's older outstanding codes. The failure budget starts again from zero only when
        no other panel's code is outstanding (it is shared by every outstanding code).
        Raises ``LookupError`` for an unknown panel."""
        record = self.repo.get_panel_record(slug)
        if record is None:
            raise LookupError(f"no panel with slug {slug!r}")
        self.repo.burn_pairing_codes(record.id)
        others_outstanding = bool(self.repo.list_pairing_codes(outstanding_only=True))
        expires_at = self.clock.now() + timedelta(seconds=self.code_ttl_s)
        for _ in range(20):
            code = f"{secrets.randbelow(10**PAIRING_CODE_DIGITS):0{PAIRING_CODE_DIGITS}d}"
            try:
                self.repo.create_pairing_code(
                    code_hash=hash_pairing_code(code, self._code_key),
                    panel_id=record.id,
                    expires_at=expires_at,
                    created_by=created_by,
                )
            except ConflictError:  # the same code is still on file (used or outstanding): pick another
                continue
            if not others_outstanding:
                with self._lock:
                    self._failures = 0
            return code, expires_at
        raise RuntimeError("could not allocate a unique pairing code")

    def redeem_pairing_code(
        self, code: str, *, client_ip: str | None, user_agent: str | None
    ) -> PairingResult | None:
        """Consume a code and mint a panel token; None when the code is wrong/expired/used."""
        code = code.strip()
        if not _CODE_RE.fullmatch(code):
            return None
        used = self.repo.use_pairing_code(hash_pairing_code(code, self._code_key))
        if used is None and self._code_key is not None:  # issued by a keyless instance
            used = self.repo.use_pairing_code(hash_pairing_code(code))
        if used is None:
            return None
        record = self.repo.get_panel_record_by_id(used.panel_id)
        if record is None:
            return None
        token_id = secrets.token_urlsafe(12)
        secret = secrets.token_urlsafe(32)
        self.repo.create_panel_token(
            token_id=token_id,
            panel_id=record.id,
            secret_hash=_hash_secret(secret),
            ip=normalize_ip(client_ip),
            user_agent=user_agent,
        )
        if not self.repo.list_pairing_codes(outstanding_only=True):
            with self._lock:
                self._failures = 0
        credential = PanelCredential(
            record.id, record.slug, PanelAuthMode.PAIRING, f"token:{token_id}", token_id
        )
        return PairingResult(credential=credential, cookie_value=f"{token_id}.{secret}")

    def record_pairing_failure(self) -> bool:
        """Count a failed ``/pair`` attempt; returns True when outstanding codes were just burned.

        Only failures while a code is outstanding count; at ``burn_after_failures`` every outstanding
        code is burned. Thread-safe (the counter is lock-guarded; DB work happens outside the lock)."""
        if not self.repo.list_pairing_codes(outstanding_only=True):
            with self._lock:
                self._failures = 0
            return False
        with self._lock:
            self._failures += 1
            if self._failures < self.burn_after_failures:
                return False
            self._failures = 0
        burned = self.repo.burn_pairing_codes()
        if burned:
            log.warning("pairing: %d outstanding code(s) burned after repeated failures", burned)
        return burned > 0

    @property
    def pairing_failures(self) -> int:
        """Failed attempts counted against the outstanding codes so far."""
        with self._lock:
            return self._failures

    # ------------------------------------------------------------------ revocation
    def add_revoke_listener(self, listener: RevokeListener) -> None:
        """Register a callback for revoked token ids (e.g. the hub closing sockets with 4401)."""
        self._revoke_listeners.append(listener)

    def revoke_token(self, token_id: str) -> bool:
        """Revoke one kiosk's token and notify the revoke listeners (they close its sockets with 4401)."""
        revoked = self.repo.revoke_panel_token(token_id)
        if revoked:
            self._notify_revoked([token_id])
        return revoked

    def revoke_panel(self, slug: str) -> list[str]:
        """Revoke every live token of a panel; returns the revoked ids (listeners are notified)."""
        record = self.repo.get_panel_record(slug)
        if record is None:
            return []
        ids = self.repo.revoke_panel_tokens(record.id)
        self._notify_revoked(ids)
        return ids

    def _notify_revoked(self, token_ids: Iterable[str]) -> None:
        for token_id in token_ids:
            for listener in list(self._revoke_listeners):
                try:
                    listener(token_id)
                except Exception:
                    log.exception("panel token revoke listener failed")


# --------------------------------------------------------------------------- pairing attempt flow
@dataclass(frozen=True, slots=True)
class PairingAttempt:
    """Outcome of one ``POST /pair``.

    - ``result``: success — set the cookie with :func:`set_panel_cookie` and redirect to the panel.
    - ``forbidden``: answer ``403``; the address is outside ``security.pair_cidrs`` (nothing was
      charged, counted or checked).
    - ``throttled``: answer ``429`` with ``Retry-After: retry_after``; the code was not checked.
    - otherwise a wrong/expired code; ``burned`` tells the UI that every outstanding code was just
      invalidated (the admin must issue a new one)."""

    result: PairingResult | None
    retry_after: float = 0.0
    throttled: bool = False
    burned: bool = False
    forbidden: bool = False

    @property
    def ok(self) -> bool:
        return self.result is not None


def attempt_pairing(
    panels: PanelAuth,
    throttle: Throttle,
    *,
    code: str,
    client_ip: str | None,
    user_agent: str | None = None,
    audit: AuditSink | None = None,
    networks: Iterable[str] = (),
) -> PairingAttempt:
    """One ``POST /pair`` from a sync handler (threadpool). See the module docstring.

    ``networks`` (``security.pair_cidrs``): when non-empty, only addresses inside them may try a code."""
    ip = normalize_ip(client_ip) or client_ip
    allowed = tuple(networks)
    if allowed and not ip_in_networks(ip, allowed):  # before any charge: an outsider burns nothing
        log.info("pairing: refused an attempt from %r outside security.pair_cidrs", ip)
        return PairingAttempt(result=None, forbidden=True)
    keys = pair_keys(ip)
    charge = throttle.attempt(*keys)  # counts the attempt up front (race-free)
    if not charge.allowed:
        if charge.audit:  # coalesced: at most one row a minute per blocking key
            _audit(audit, "pair_fail", ip, None, charge.refusal_detail())
        return PairingAttempt(result=None, retry_after=charge.wait, throttled=True)
    extra = charge.allowed_detail()
    result = panels.redeem_pairing_code(code, client_ip=ip, user_agent=user_agent)
    if result is not None:
        for key in keys:
            throttle.ok(key)
        cred = result.credential
        detail = {"token_id": cred.token_id, **extra}
        _audit(audit, "panel_paired", ip, target_panel(cred.slug), detail, actor_id=cred.holder)
        return PairingAttempt(result=result)
    retry = max(throttle.wait(key) for key in keys)  # the failure was charged above
    burned = panels.record_pairing_failure()
    _audit(audit, "pair_fail", ip, None, {"reason": "bad_code", "retry_after": round(retry, 1), **extra})
    if burned:
        _audit(audit, "pairing_codes_burned", ip, None, {"after_failures": panels.burn_after_failures})
    return PairingAttempt(result=None, retry_after=retry, burned=burned)


async def attempt_pairing_async(
    panels: PanelAuth,
    throttle: Throttle,
    *,
    code: str,
    client_ip: str | None,
    user_agent: str | None = None,
    audit: AuditSink | None = None,
    networks: Iterable[str] = (),
) -> PairingAttempt:
    """:func:`attempt_pairing` for async handlers (the DB work runs in a worker thread)."""
    return await anyio.to_thread.run_sync(
        partial(
            attempt_pairing,
            panels,
            throttle,
            code=code,
            client_ip=client_ip,
            user_agent=user_agent,
            audit=audit,
            networks=tuple(networks),
        )
    )


def _audit(
    audit: AuditSink | None,
    action: str,
    ip: str | None,
    target: str | None,
    detail: Mapping[str, Any],
    *,
    actor_id: str | None = None,
) -> None:
    if audit is not None:
        audit.record(
            action,
            actor_type=ActorType.PANEL,
            actor_id=actor_id or (f"ip:{ip}" if ip else None),
            target=target,
            detail=detail,
            ip=ip,
        )
