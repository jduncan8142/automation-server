"""Advanced-page PIN storage and verification (architecture §9.5).

``pin_hash = argon2id(HMAC-SHA256(pin_pepper, pin))`` with the pepper in ``secrets/``, so a leaked DB
alone cannot be brute-forced offline. Digits only, 4-8 long (6 by default, setting ``pin.length``).
One site-wide PIN, optionally overridden per panel (schema only in v1, no UI). Setting a PIN again
rotates it in place (``pins.rotated_at``); whoever rotates it should also end that scope's elevations
(``ElevationStore.end_panel``) and audit ``pin_changed``.

:func:`attempt_pin` / :func:`attempt_pin_async` are the one PIN-entry flow every surface uses:

- per-``(panel, holder)`` throttle (key ``pin:<panel_id>:<holder>``): ``pin.free_attempts`` (4) free,
  then 30 s doubling to a 15 min cap, never permanent — answer ``429`` with the seconds remaining;
- a **site-wide** :class:`~automation_server.auth.throttle.WindowCounter` of failures, because the PIN
  is shared by every panel and an ``open``-mode attacker can rotate holders: at
  :data:`SITE_ALERT_PER_HOUR` (10) failures in an hour the result carries ``alert`` for the dashboard,
  and above :data:`SITE_FLOOR_PER_HOUR` (30) every holder's next attempt waits at least
  :data:`SITE_FLOOR_S` (30 s). The floor is **atomic**: each attempt is counted in the window when it
  is charged (a success takes its count back), and the attempt that pushes the window over the
  threshold arms the floor under the throttle's lock, so concurrent guesses from any number of holders
  get one verify per floor period (:class:`~automation_server.auth.throttle.SiteBudget`);
- every attempt is audited: ``pin_ok``, ``pin_fail`` and ``pin_lockout`` (a failure that starts a wait)
  for every verified attempt; refused (throttled) attempts as ``pin_fail`` with reason ``throttled`` at
  most once a minute per blocking key, each row carrying the number of refusals suppressed since the
  previous one (``auth.throttle`` "Coalesced refusals").

Both entry points are bounded by the shared hashing limit (``Passwords`` guards every verify with a
semaphore the size of its ``CapacityLimiter``), so the sync :func:`attempt_pin` cannot run more Argon2
instances at once than the async path.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import anyio

from automation_server.audit import target_panel
from automation_server.auth.passwords import Passwords
from automation_server.auth.throttle import AuditSink, Charge, SiteBudget, Throttle, WindowCounter, pin_key
from automation_server.core.model import ActorType

if TYPE_CHECKING:
    from automation_server.db.repo import Repo

__all__ = [
    "PIN_MAX_LENGTH",
    "PIN_MIN_LENGTH",
    "SITE_ALERT_PER_HOUR",
    "SITE_FLOOR_PER_HOUR",
    "SITE_FLOOR_S",
    "PinAttempt",
    "PinService",
    "attempt_pin",
    "attempt_pin_async",
    "guessable_pin",
    "pepper_pin",
    "pin_problem",
    "site_alert_active",
    "valid_pin_format",
]

PIN_MIN_LENGTH = 4
PIN_MAX_LENGTH = 8

SITE_ALERT_PER_HOUR: Final = 10
SITE_FLOOR_PER_HOUR: Final = 30
SITE_FLOOR_S: Final = 30.0


def guessable_pin(pin: str) -> bool:
    """Every digit the same, or a straight run up or down (``123456``, ``9876``, ``8901``)."""
    if len(set(pin)) <= 1:
        return True
    steps = {(int(b) - int(a)) % 10 for a, b in itertools.pairwise(pin)}
    return steps in ({1}, {9})


def pin_problem(pin: str, length: int | None = None) -> str | None:
    """None when ``pin`` may be stored as a new PIN (``length`` digits, or 4-8), else why not.

    The one rule for every surface that sets a PIN (Admin → Security, ``automation-server pin set``):
    digits only, the right length, and not trivially guessable."""
    if not (pin.isascii() and pin.isdigit()):
        return "Use digits only."
    if not valid_pin_format(pin, length):
        want = f"exactly {length}" if length else f"{PIN_MIN_LENGTH}-{PIN_MAX_LENGTH}"
        return f"Use {want} digits."
    if guessable_pin(pin):
        return "Too easy to guess: avoid repeated digits and straight runs like 123456."
    return None


def valid_pin_format(pin: str, length: int | None = None) -> bool:
    """Digits only, 4-8 long — always, even when ``length`` is given; then exactly ``length`` digits."""
    if not (pin.isascii() and pin.isdigit()):
        return False
    if not PIN_MIN_LENGTH <= len(pin) <= PIN_MAX_LENGTH:
        return False
    return length is None or len(pin) == length


def pepper_pin(pepper: bytes, pin: str) -> str:
    """``HMAC-SHA256(pepper, pin)`` as hex — the string that is Argon2id-hashed."""
    return hmac.new(pepper, pin.encode("ascii"), hashlib.sha256).hexdigest()


class PinService:
    """Set and verify the site PIN and per-panel overrides."""

    def __init__(self, repo: Repo, passwords: Passwords, pepper: bytes) -> None:
        self.repo = repo
        self.passwords = passwords
        self._pepper = pepper

    def configured_length(self) -> int:
        """The site setting ``pin.length`` (what new PINs must have; verification accepts 4-8)."""
        return int(self.repo.get_setting("pin.length"))

    def is_configured(self, panel_id: int | None = None) -> bool:
        """True when a PIN applies (the panel override, else the site PIN)."""
        if panel_id is not None and self.repo.get_panel_pin(panel_id) is not None:
            return True
        return self.repo.get_site_pin() is not None

    def set_pin(self, pin: str, *, panel_id: int | None = None, length: int | None = None) -> None:
        """Store (or rotate) the site PIN (``panel_id=None``) or a panel override.

        Raises ``ValueError`` (:func:`pin_problem`: format, length, guessable). Pass
        ``length=configured_length()`` from interactive surfaces."""
        problem = pin_problem(pin, length)
        if problem is not None:
            raise ValueError(problem)
        pin_hash = self.passwords.hash(pepper_pin(self._pepper, pin))
        self.repo.set_pin(pin_hash=pin_hash, panel_id=panel_id)

    def verify(self, pin: str, *, panel_id: int | None = None) -> bool:
        """Check a PIN against the panel override if one exists, else the site PIN (sync, slow).

        The stored PIN's length wins over the current ``pin.length`` setting, so changing the setting
        never locks out an existing PIN."""
        record = self.repo.get_panel_pin(panel_id) if panel_id is not None else None
        record = record or self.repo.get_site_pin()
        if not valid_pin_format(pin) or record is None:
            self.passwords.verify("0" * 64, None)  # equalize timing
            return False
        valid, _ = self.passwords.verify(pepper_pin(self._pepper, pin), record.pin_hash)
        return valid

    async def verify_async(self, pin: str, *, panel_id: int | None = None) -> bool:
        """:meth:`verify` in a worker thread, sharing the password hashing ``CapacityLimiter``."""
        return await anyio.to_thread.run_sync(
            partial(self.verify, pin, panel_id=panel_id), limiter=self.passwords.limiter
        )


# --------------------------------------------------------------------------- attempt flow
@dataclass(frozen=True, slots=True)
class PinAttempt:
    """Outcome of one PIN entry.

    - ``ok``: start the elevation (``ElevationStore.start``) and set the ``as_elev`` cookie.
    - not ``ok`` and ``throttled``: answer ``429`` with ``Retry-After: retry_after``; the PIN was not
      checked.
    - not ``ok`` otherwise: wrong PIN (``401``); ``retry_after`` > 0 tells the keypad how long it is
      now locked."""

    ok: bool
    retry_after: float = 0.0
    throttled: bool = False
    locked: bool = False
    """This failure started (or extended) a wait for the holder."""
    site_failures: int = 0
    """Site-wide PIN attempts counted in the last hour, this failure included (0 on success/throttled);
    attempts still being verified count until they succeed."""
    alert: bool = False
    """The site-wide failure count is at or above :data:`SITE_ALERT_PER_HOUR`."""


def site_alert_active(counter: WindowCounter) -> bool:
    """Dashboard alarm: at least :data:`SITE_ALERT_PER_HOUR` PIN failures in the window."""
    return counter.count() >= SITE_ALERT_PER_HOUR


def attempt_pin(
    pins: PinService,
    throttle: Throttle,
    site_failures: WindowCounter,
    *,
    pin: str,
    panel_id: int,
    holder: str,
    panel_slug: str | None = None,
    ip: str | None = None,
    audit: AuditSink | None = None,
) -> PinAttempt:
    """One PIN entry from a sync handler (threadpool). See the module docstring."""
    charge = _begin(throttle, site_failures, panel_id, holder, panel_slug, ip, audit)
    if isinstance(charge, PinAttempt):
        return charge
    valid = pins.verify(pin, panel_id=panel_id)
    return _settle(valid, charge, throttle, site_failures, panel_id, holder, panel_slug, ip, audit)


async def attempt_pin_async(
    pins: PinService,
    throttle: Throttle,
    site_failures: WindowCounter,
    *,
    pin: str,
    panel_id: int,
    holder: str,
    panel_slug: str | None = None,
    ip: str | None = None,
    audit: AuditSink | None = None,
) -> PinAttempt:
    """:func:`attempt_pin` for async handlers: the slow verify runs off the event loop."""
    charge = _begin(throttle, site_failures, panel_id, holder, panel_slug, ip, audit)
    if isinstance(charge, PinAttempt):
        return charge
    valid = await pins.verify_async(pin, panel_id=panel_id)
    return _settle(valid, charge, throttle, site_failures, panel_id, holder, panel_slug, ip, audit)


def _begin(
    throttle: Throttle,
    site_failures: WindowCounter,
    panel_id: int,
    holder: str,
    panel_slug: str | None,
    ip: str | None,
    audit: AuditSink | None,
) -> Charge | PinAttempt:
    """Charge the attempt (holder key + site window, atomically); a refusal becomes a PinAttempt."""
    budget = SiteBudget(site_failures, floor_above=SITE_FLOOR_PER_HOUR, floor_s=SITE_FLOOR_S)
    charge = throttle.attempt(pin_key(panel_id, holder), site=budget)
    if charge.allowed:
        return charge
    if charge.audit:  # coalesced: at most one row a minute per blocking key
        _audit(audit, "pin_fail", holder, panel_id, panel_slug, ip, charge.refusal_detail())
    return PinAttempt(ok=False, retry_after=charge.wait, throttled=True)


def _settle(
    valid: bool,
    charge: Charge,
    throttle: Throttle,
    site_failures: WindowCounter,
    panel_id: int,
    holder: str,
    panel_slug: str | None,
    ip: str | None,
    audit: AuditSink | None,
) -> PinAttempt:
    key = pin_key(panel_id, holder)
    extra = charge.allowed_detail()
    if valid:
        throttle.ok(key)
        site_failures.credit(charge.site_stamp)  # the attempt was counted up front; it was no failure
        _audit(audit, "pin_ok", holder, panel_id, panel_slug, ip, extra)
        return PinAttempt(ok=True)
    count = charge.site_count  # this failure was counted (and the floor armed) when it was charged
    wait = throttle.wait(key)
    alert = count >= SITE_ALERT_PER_HOUR
    detail = {
        "failures": throttle.failures(key),
        "site_failures_1h": count,
        "retry_after": round(wait, 1),
        **extra,
    }
    _audit(audit, "pin_fail", holder, panel_id, panel_slug, ip, detail)
    if wait > 0:
        _audit(audit, "pin_lockout", holder, panel_id, panel_slug, ip, detail)
    return PinAttempt(ok=False, retry_after=wait, locked=wait > 0, site_failures=count, alert=alert)


def _audit(
    audit: AuditSink | None,
    action: str,
    holder: str,
    panel_id: int,
    panel_slug: str | None,
    ip: str | None,
    detail: Mapping[str, Any],
) -> None:
    if audit is not None:
        audit.record(
            action,
            actor_type=ActorType.PANEL,
            actor_id=holder,
            target=target_panel(panel_slug) if panel_slug else f"panel#{panel_id}",
            detail=detail,
            ip=ip,
        )
