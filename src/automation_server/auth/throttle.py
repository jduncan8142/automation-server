"""In-memory backoff throttles (architecture §9.1, §9.5, §9.6).

- Login: keys ``u:<username>`` (``u:<username>@device:<id>`` from a remembered device, ``auth.devices``)
  and ``ip:<addr>``; 4 free failures, then 1 s × 2ⁿ capped at 15 min.
- PIN: key ``pin:<panel_id>:<holder>``; 4 free, then 30 s doubling to a 15 min cap, never permanent,
  backed by a site-wide :class:`WindowCounter` (alert at 10/h, 30 s floor above 30/h).
- Pairing: keys ``pair:ip:<addr>`` and ``pair:global``; 10 failures while a code is outstanding burn
  every code (``auth.panels``). ``pair:global`` is capped at :data:`PAIR_GLOBAL_CAP_S` (60 s) whatever
  the throttle's own cap (:data:`DEFAULT_KEY_CAPS`): the burn rule already bounds guessing, so a long
  global wait would only hand one LAN client a lever to keep pairing locked for everyone.

The key helpers below (:func:`login_keys`, :func:`pin_key`, :func:`pair_keys`) are the only place keys
are spelled, so every surface throttles the same way.

**Math.** After the ``n``-th consecutive failure the key must wait
``0`` while ``n <= free``, else ``min(cap_s, base_s × 2^(n - free - 1))``. So with the login defaults the
5th failure costs 1 s, the 6th 2 s, … and from the 15th on 15 min; with the PIN defaults the 5th costs
30 s, the 6th 60 s, … up to 15 min. **Never permanent:** a wait always ends, and a key that has not
failed for ``forget_after_s`` (default 24 h) starts again from zero. A success resets the key.

**Race-free attempts.** Flows start an attempt with :meth:`Throttle.attempt` (or :meth:`Throttle.charge`
for just the wait), which atomically either refuses (the wait still owed) or records the failure *in
advance*; a success then calls :meth:`Throttle.ok`. Checking :meth:`Throttle.wait` and calling
:meth:`Throttle.fail` after a slow Argon2 verify would let a burst of concurrent requests all pass the
check. A :class:`SiteBudget` passed to :meth:`Throttle.attempt` makes a site-wide floor atomic the same
way: the attempt is counted in the site window *before* the verify and, above the threshold, arms the
floor under the same lock, so only one attempt per floor period passes however many holders an
attacker rotates through (credit the window back with :meth:`WindowCounter.credit` on success).

**Coalesced refusals.** A refused attempt costs an attacker nothing (no Argon2), so auditing every one
would let a flood fill the disk and push real events out of the audit buffer. :meth:`Throttle.attempt`
therefore says whether to write a row for a refusal (:attr:`Charge.audit`): at most one per
:attr:`Throttle.audit_interval_s` (60 s) per blocking key, carrying the number of refusals suppressed
since the previous row (:attr:`Charge.suppressed`); the next allowed attempt on those keys reports any
remainder, so every attempt is still accounted for.

Answer throttled requests with ``429`` + ``Retry-After`` (:func:`retry_after_header`). One worker
process, so in-memory is fine; a restart clears every throttle (the DB-backed hard disable at 100
consecutive login failures, ``users.consecutive_failures``, does not reset).

**Thread-safe.** Every method may be called from any thread: sync login/PIN/pairing handlers run in the
threadpool while WebSocket code runs on the loop. All state is guarded by ``self._lock`` (a
``threading.Lock``, never held across I/O) so concurrent failures are never lost.

**Bounded.** At most ``max_keys`` keys are kept: an unauthenticated flood of random usernames cannot
exhaust memory. When full, forgotten keys go first, then keys that are not currently locked out (oldest
failure first), and only then the oldest locked keys. Refusal-coalescing records are bounded the same
way (oldest dropped first), and ``u:`` keys never hold more than 64 characters of username
(:func:`login_keys`).

Limits are live: whoever saves the PIN settings calls :meth:`Throttle.configure` (through
``Services.auth.apply_settings``); a restart is not needed.
"""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Protocol

from automation_server.clock import Clock
from automation_server.core.model import ActorType

__all__ = [
    "DEFAULT_KEY_CAPS",
    "FLOOR_KEY",
    "MAX_KEY_NAME_LENGTH",
    "OVERLONG_NAME",
    "PAIR_GLOBAL_CAP_S",
    "PAIR_GLOBAL_KEY",
    "AuditSink",
    "Charge",
    "SiteBudget",
    "Throttle",
    "WindowCounter",
    "backoff_delay",
    "login_keys",
    "pair_keys",
    "pin_key",
    "retry_after_header",
]

PAIR_GLOBAL_KEY: Final = "pair:global"
PAIR_GLOBAL_CAP_S: Final = 60.0
DEFAULT_KEY_CAPS: Final[Mapping[str, float]] = MappingProxyType({PAIR_GLOBAL_KEY: PAIR_GLOBAL_CAP_S})
"""Per-key caps that apply on top of a throttle's ``cap_s`` (the lower one wins)."""
FLOOR_KEY: Final = "floor"
"""Pseudo-key naming the site-wide floor in :attr:`Charge.blocking_key`."""
MAX_KEY_NAME_LENGTH: Final = 64
"""Longest username kept in a ``u:`` key (= the longest username ``Repo.create_user`` accepts)."""
OVERLONG_NAME: Final = "#overlong"
"""Stands in for any longer (hence unknown) username, so attacker-sized names never become keys."""
DEFAULT_FORGET_AFTER_S: Final = 24 * 3600.0
DEFAULT_MAX_KEYS: Final = 50_000
DEFAULT_AUDIT_INTERVAL_S: Final = 60.0
_MAX_EXPONENT: Final = 62  # 2**62 seconds is far beyond any cap; avoids huge floats


class AuditSink(Protocol):
    """The part of :class:`automation_server.audit.AuditLog` the attempt helpers use (structural)."""

    def record(
        self,
        action: str,
        *,
        actor_type: ActorType,
        actor_id: str | None = None,
        target: str | None = None,
        detail: Mapping[str, Any] | None = None,
        ip: str | None = None,
    ) -> None: ...


# --------------------------------------------------------------------------- keys
def login_keys(username: str, ip: str | None, *, device: str | None = None) -> tuple[str, str]:
    """``("u:<username>", "ip:<addr>")``; the username is case-folded (usernames are case-insensitive).

    A username longer than :data:`MAX_KEY_NAME_LENGTH` becomes :data:`OVERLONG_NAME` (no such user can
    exist), so a multi-megabyte form field never becomes a long-lived key. ``device`` (the id of a
    remembered device whose cookie holds a valid tag for this account, ``auth.devices``) uses
    ``u:<username>@device:<id>`` instead of the global ``u:`` key: NIST SP 800-63B lets a verifier treat
    devices the subscriber has authenticated from apart, so an attacker elsewhere cannot lock the real
    user out by holding ``u:`` locked. The id is authenticated by the tag (an attacker cannot pick it).
    """
    name = username.strip().casefold()
    if len(name) > MAX_KEY_NAME_LENGTH:
        name = OVERLONG_NAME
    addr = ip or "unknown"
    user_key = f"u:{name}@device:{device}" if device else f"u:{name}"
    return user_key, f"ip:{addr}"


def pin_key(panel_id: int, holder: str) -> str:
    """``pin:<panel_id>:<holder>`` where ``holder`` is ``token:<id>`` or ``ip:<addr>``."""
    return f"pin:{panel_id}:{holder}"


def pair_keys(ip: str | None) -> tuple[str, str]:
    """``("pair:ip:<addr>", "pair:global")``."""
    return f"pair:ip:{ip or 'unknown'}", PAIR_GLOBAL_KEY


def retry_after_header(seconds: float) -> str:
    """A ``Retry-After`` value: whole seconds, rounded up, at least 1."""
    return str(max(1, math.ceil(seconds)))


def backoff_delay(failures: int, *, free: int, base_s: float, cap_s: float) -> float:
    """The wait after ``failures`` consecutive failures (see the module docstring)."""
    if failures <= free:
        return 0.0
    exponent = min(failures - free - 1, _MAX_EXPONENT)
    return float(min(cap_s, base_s * (2**exponent)))


# --------------------------------------------------------------------------- attempt results
@dataclass(frozen=True, slots=True)
class SiteBudget:
    """A site-wide attempt window that arms a throttle's floor atomically (architecture §9.5)."""

    counter: WindowCounter
    floor_above: int
    """Arm the floor while the window holds more than this many attempts."""
    floor_s: float
    """Every key's next attempt then waits at least this long."""


@dataclass(frozen=True, slots=True)
class Charge:
    """Outcome of :meth:`Throttle.attempt`."""

    wait: float = 0.0
    """0 → the attempt may proceed (its failure is already recorded); else the seconds still owed."""
    blocking_key: str | None = None
    """Refused: the key owing the longest wait (:data:`FLOOR_KEY` for the site floor)."""
    audit: bool = False
    """Refused: write a throttled audit row for this refusal (else it is only counted)."""
    suppressed: int = 0
    """Refusals not audited since the previous row: put it in the row you write (refused or allowed)."""
    site_count: int = 0
    """Allowed with a :class:`SiteBudget`: attempts in the site window, this one included."""
    site_stamp: float | None = None
    """Allowed with a :class:`SiteBudget`: pass to :meth:`WindowCounter.credit` on success."""
    stamp: float | None = None
    """Allowed: the monotonic time the failures were recorded in advance (for :meth:`Throttle.refund`)."""

    @property
    def allowed(self) -> bool:
        return self.wait <= 0

    def refusal_detail(self, reason: str = "throttled") -> dict[str, Any]:
        """Audit ``detail`` for a refused attempt's (coalesced) row."""
        return {"reason": reason, "retry_after": round(self.wait, 1), "suppressed": self.suppressed}

    def allowed_detail(self) -> dict[str, Any]:
        """Extra audit ``detail`` for an allowed attempt's row: refusals not yet audited, if any."""
        return {"refused_unlogged": self.suppressed} if self.suppressed else {}


# --------------------------------------------------------------------------- throttle
MIXED_SUBJECTS: Final = "\x00mixed"


@dataclass(slots=True)
class _Entry:
    failures: int
    until: float
    """Monotonic deadline of the current wait (<= now when not locked out)."""
    last: float
    """Monotonic time of the last failure."""
    subject: str | None = None
    """Who the failures were for (e.g. the username on an ``ip:`` key); :data:`MIXED_SUBJECTS` once
    they were for more than one (see :meth:`Throttle.ok`)."""
    previous: float = 0.0
    """``last`` before the most recent failure (restored by :meth:`Throttle.refund`)."""


@dataclass(slots=True)
class _Refusals:
    last_row: float
    """Monotonic time of the last audited refusal for the key."""
    pending: int = 0
    """Refusals counted since then but not audited."""


class Throttle:
    """Per-key exponential backoff after ``free`` failures."""

    def __init__(
        self,
        clock: Clock,
        *,
        free: int = 4,
        base_s: float = 1.0,
        cap_s: float = 900.0,
        forget_after_s: float = DEFAULT_FORGET_AFTER_S,
        max_keys: int = DEFAULT_MAX_KEYS,
        key_caps: Mapping[str, float] = DEFAULT_KEY_CAPS,
        audit_interval_s: float = DEFAULT_AUDIT_INTERVAL_S,
    ) -> None:
        """``key_caps`` lowers the cap for individual keys (default: ``pair:global`` → 60 s);
        ``audit_interval_s`` is the minimum spacing of audited refusals per key."""
        if free < 0 or base_s <= 0 or cap_s <= 0 or forget_after_s <= 0 or max_keys < 1:
            raise ValueError("throttle limits must be positive")
        if audit_interval_s < 0 or any(cap <= 0 for cap in key_caps.values()):
            raise ValueError("throttle limits must be positive")
        self.clock = clock
        self.free = free
        self.base_s = base_s
        self.cap_s = cap_s
        self.forget_after_s = forget_after_s
        self.max_keys = max_keys
        self.key_caps = dict(key_caps)
        self.audit_interval_s = audit_interval_s
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        self._refusals: dict[str, _Refusals] = {}
        self._floor_until = 0.0

    def configure(
        self, *, free: int | None = None, base_s: float | None = None, cap_s: float | None = None
    ) -> None:
        """Apply changed limits (Admin → Security); existing counters are kept."""
        with self._lock:
            if free is not None:
                if free < 0:
                    raise ValueError("free must not be negative")
                self.free = free
            if base_s is not None:
                if base_s <= 0:
                    raise ValueError("base_s must be positive")
                self.base_s = base_s
            if cap_s is not None:
                if cap_s <= 0:
                    raise ValueError("cap_s must be positive")
                self.cap_s = cap_s

    # ------------------------------------------------------------------ queries
    def wait(self, key: str) -> float:
        """Seconds the caller must still wait before another attempt for ``key`` (0 = allowed)."""
        with self._lock:
            now = self.clock.monotonic()
            entry = self._live_entry(key, now)
            own = max(0.0, entry.until - now) if entry is not None else 0.0
            return max(own, self._floor_until - now, 0.0)

    def failures(self, key: str) -> int:
        """Consecutive failures counted for ``key`` (0 once forgotten or after a success)."""
        with self._lock:
            entry = self._live_entry(key, self.clock.monotonic())
            return entry.failures if entry is not None else 0

    def lockouts(self) -> dict[str, float]:
        """Keys currently locked out → seconds remaining (admin dashboard). Ignores the site floor."""
        with self._lock:
            now = self.clock.monotonic()
            return {key: e.until - now for key, e in self._entries.items() if e.until > now}

    def floor_remaining(self) -> float:
        """Seconds left on the site-wide floor imposed by :meth:`floor` (0 when none)."""
        with self._lock:
            return max(0.0, self._floor_until - self.clock.monotonic())

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    # ------------------------------------------------------------------ updates
    def charge(self, *keys: str) -> float:
        """Atomically start an attempt: the wait still owed for any of ``keys`` (nothing recorded),
        or ``0.0`` after recording a failure on every key **in advance**.

        The verification that follows is slow (Argon2), so checking :meth:`wait` and recording the
        failure afterwards would let concurrent requests all pass the check first. Charging up front
        closes that race; call :meth:`ok` on success (which resets the keys) and nothing on failure.
        :meth:`attempt` is the same with audit coalescing and an optional site budget."""
        return self.attempt(*keys).wait

    def attempt(self, *keys: str, site: SiteBudget | None = None, subject: str | None = None) -> Charge:
        """:meth:`charge` returning a :class:`Charge` (see the module docstring).

        With ``site``, an allowed attempt is also counted in ``site.counter`` and, when that window
        then holds more than ``site.floor_above`` attempts, arms the floor for ``site.floor_s`` — all
        under the lock, so concurrent attempts cannot slip through before the floor exists.
        ``subject`` records whom the failures are for (see :meth:`ok`)."""
        with self._lock:
            now = self.clock.monotonic()
            blocking: str | None = None
            owed = 0.0
            if self._floor_until - now > 0:
                blocking, owed = FLOOR_KEY, self._floor_until - now
            for key in keys:
                entry = self._live_entry(key, now)
                if entry is not None and entry.until - now > owed:
                    blocking, owed = key, entry.until - now
            if blocking is not None:
                audit, suppressed = self._note_refusal(blocking, now)
                return Charge(wait=owed, blocking_key=blocking, audit=audit, suppressed=suppressed)
            for key in keys:
                self._record_failure(key, now, subject)
            suppressed = self._take_refusals((*keys, FLOOR_KEY))
            if site is None:
                return Charge(suppressed=suppressed, stamp=now)
            count = site.counter.hit(at=now)
            if count > site.floor_above:
                self._floor_until = max(self._floor_until, now + site.floor_s)
            return Charge(suppressed=suppressed, site_count=count, site_stamp=now, stamp=now)

    def refusal(self, key: str, wait: float) -> Charge:
        """Count a refusal decided outside the throttle (e.g. load shedding) for audit coalescing."""
        with self._lock:
            audit, suppressed = self._note_refusal(key, self.clock.monotonic())
            return Charge(wait=wait, blocking_key=key, audit=audit, suppressed=suppressed)

    def fail(self, key: str) -> float:
        """Record a failure; returns the new wait for ``key`` (including any site-wide floor)."""
        with self._lock:
            now = self.clock.monotonic()
            delay = self._record_failure(key, now)
            return max(delay, self._floor_until - now, 0.0)

    def ok(self, key: str, *, subject: str | None = None) -> None:
        """Record a success (resets ``key``).

        With ``subject``, reset only when every failure counted on ``key`` was for that subject: a
        login success resets the ``ip:`` key only if that address tried no other username, so an
        insider cannot spray usernames and then clear the address's backoff with their own login."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return
            if subject is None or entry.subject == subject:
                del self._entries[key]

    def refund(self, key: str, *, at: float | None) -> None:
        """Take back the one failure :meth:`attempt` recorded in advance on ``key`` at monotonic ``at``
        (:attr:`Charge.stamp`) for an attempt that then **succeeded**, whatever the key's subject.

        :meth:`ok` with a subject leaves a key whose failures were for several subjects alone (so a
        login cannot clear an address's backoff earned by spraying usernames); without a refund every
        later success from that address would add one more failure to it and soon lock out correct
        passwords. The refund restores the key as if the attempt had never been made: the count drops
        by one, the wait it armed is undone and the time of the last real failure is restored (so a
        key with no real failure for ``forget_after_s`` is still forgotten). When another attempt
        failed on the key meanwhile, its wait is recomputed for the reduced count instead."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return
            entry.failures -= 1
            if entry.failures <= 0:
                del self._entries[key]
                return
            if at is not None and entry.last == at:  # nothing failed on the key since this attempt
                entry.until = min(entry.until, at)
                entry.last = entry.previous
                return
            cap = min(self.cap_s, self.key_caps.get(key, self.cap_s))
            delay = backoff_delay(entry.failures, free=self.free, base_s=self.base_s, cap_s=cap)
            entry.until = min(entry.until, entry.last + delay)

    def reset(self, key: str | None = None) -> None:
        """Forget one key, or every key and the floor (admin "clear lockouts")."""
        with self._lock:
            if key is None:
                self._entries.clear()
                self._refusals.clear()
                self._floor_until = 0.0
            else:
                self._entries.pop(key, None)

    def floor(self, seconds: float) -> None:
        """Impose a minimum wait on every key's next attempt (site-wide PIN backstop).

        Every key — including ones that never failed — must wait until ``now + seconds``; a later,
        shorter floor never shortens an earlier one."""
        with self._lock:
            self._floor_until = max(self._floor_until, self.clock.monotonic() + max(0.0, seconds))

    # ------------------------------------------------------------------ internals
    def _record_failure(self, key: str, now: float, subject: str | None = None) -> float:
        """Count one failure for ``key`` (lock held); returns the key's own new delay."""
        entry = self._live_entry(key, now)
        if entry is None:
            entry = _Entry(failures=0, until=now, last=now, subject=subject)
            self._entries[key] = entry
            if len(self._entries) > self.max_keys:
                self._prune(now, keep=key)
        elif entry.subject != subject:
            entry.subject = MIXED_SUBJECTS
        entry.failures += 1
        entry.previous = entry.last
        entry.last = now
        cap = min(self.cap_s, self.key_caps.get(key, self.cap_s))
        delay = backoff_delay(entry.failures, free=self.free, base_s=self.base_s, cap_s=cap)
        entry.until = now + delay
        return delay

    def _note_refusal(self, key: str, now: float) -> tuple[bool, int]:
        """Count a refusal for ``key`` (lock held): ``(write_a_row, suppressed_since_last_row)``."""
        record = self._refusals.get(key)
        if record is None or now - record.last_row >= self.audit_interval_s:
            suppressed = record.pending if record is not None else 0
            self._refusals[key] = _Refusals(last_row=now)
            if len(self._refusals) > self.max_keys:
                self._prune_refusals(keep=key)
            return True, suppressed
        record.pending += 1
        return False, 0

    def _take_refusals(self, keys: tuple[str, ...]) -> int:
        """Collect the unaudited refusal counts of ``keys`` (lock held) for an allowed attempt's row."""
        total = 0
        for key in keys:
            record = self._refusals.get(key)
            if record is not None:
                total += record.pending
                record.pending = 0
        return total

    def _prune_refusals(self, *, keep: str) -> None:
        target = max(1, int(self.max_keys * 0.9))
        order = sorted((k for k in self._refusals if k != keep), key=lambda k: self._refusals[k].last_row)
        for k in order[: len(self._refusals) - target]:
            del self._refusals[k]

    def _live_entry(self, key: str, now: float) -> _Entry | None:
        """The key's entry, dropping it first when it has been quiet for ``forget_after_s``."""
        entry = self._entries.get(key)
        if entry is not None and entry.until <= now and now - entry.last >= self.forget_after_s:
            del self._entries[key]
            return None
        return entry

    def _prune(self, now: float, *, keep: str) -> None:
        target = max(1, int(self.max_keys * 0.9))
        forgotten = [
            k
            for k, e in self._entries.items()
            if k != keep and e.until <= now and now - e.last >= self.forget_after_s
        ]
        for k in forgotten:
            del self._entries[k]
        if len(self._entries) <= target:
            return
        # Unlocked keys first (oldest failure first), then locked ones.
        order = sorted(
            (k for k in self._entries if k != keep),
            key=lambda k: (self._entries[k].until > now, self._entries[k].last),
        )
        for k in order[: len(self._entries) - target]:
            del self._entries[k]


# --------------------------------------------------------------------------- window counter
class WindowCounter:
    """Counts events in a sliding time window (site-wide PIN failure alarm). Thread-safe, bounded."""

    def __init__(self, clock: Clock, *, window_s: float = 3600.0, max_events: int = 100_000) -> None:
        if window_s <= 0 or max_events < 1:
            raise ValueError("window_s and max_events must be positive")
        self.clock = clock
        self.window_s = window_s
        self._lock = threading.Lock()
        self._events: deque[float] = deque(maxlen=max_events)

    def hit(self, *, at: float | None = None) -> int:
        """Record one event (at monotonic ``at``, default now); returns the count inside the window
        (this event included)."""
        with self._lock:
            now = self.clock.monotonic() if at is None else at
            self._events.append(now)
            self._prune(now)
            return len(self._events)

    def credit(self, at: float | None) -> None:
        """Take back one event recorded at monotonic ``at`` (a counted attempt that succeeded).

        A no-op when ``at`` is None or the event already left the window."""
        if at is None:
            return
        with self._lock:
            for index in range(len(self._events) - 1, -1, -1):
                if self._events[index] == at:
                    del self._events[index]
                    return

    def count(self) -> int:
        """Events inside the window."""
        with self._lock:
            self._prune(self.clock.monotonic())
            return len(self._events)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        while self._events and self._events[0] <= cutoff:
            self._events.popleft()
