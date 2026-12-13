"""Password hashing and policy (architecture §9.1).

- ``argon2_profile = "auto"`` → OWASP minimum (m = 19 MiB, t = 2, p = 1) on ARM or < 4 GB RAM,
  otherwise ``PasswordHash.recommended()``. ``verify_and_update`` re-hashes on profile changes: the
  login flow stores the new hash with ``Repo.set_password_hash(..., changed=False)``.
- Hashing is CPU-heavy (20-300 ms) and memory-heavy (19-64 MiB each): async code must use
  :meth:`Passwords.verify_async`, which runs in a worker thread behind a ``CapacityLimiter(2)``
  (shared with PIN verification, see :attr:`Passwords.limiter`). Every path is bounded, not only the
  async one: :meth:`Passwords.hash` and :meth:`Passwords.verify` also take a
  ``threading.BoundedSemaphore`` of the same size, so a sync caller on the threadpool (e.g.
  ``auth.pin.attempt_pin``) cannot run 40 Argon2 instances at once and push a Pi out of memory.
  :meth:`Passwords.busy` lets the login flow shed load (``429``) when too many verifies are queued.
- Unknown users — and stored hashes that are empty or malformed — are verified against
  :attr:`Passwords.dummy_hash` (a hash of a random secret, same profile as real hashes) and always
  fail, so timing does not reveal which usernames exist and a blank ``pw_hash`` is never a bypass.
  The dummy is computed on the first verify of *any* kind, so the first unknown-user login after
  start costs no more than the first known-user one.

**Policy** (:meth:`Passwords.check_policy`), NIST SP 800-63B-4 / ASVS 5.0 V6:

- at least ``min_length`` characters (settings, never below 15), at most :data:`MAX_PASSWORD_LENGTH`
  (NIST asks to allow at least 64); Unicode code points count as one character each;
- **no composition rules**, no rotation, **no trimming** or case folding of the password itself (the
  checks below look at a normalized copy, the hash is always of the exact input);
- a bundled blocklist (``auth/data/common_passwords.txt``) plus derived checks — common passwords with
  predictable padding, two common words joined, repetition, sequences (also with repeated blocks such
  as ``11112222333344445555`` and shifted keyboard walks such as ``1qaz!QAZ2wsx@WSX``), and context
  words (the username, the product's own words). The checks run on several normalized forms: compact,
  leet-normalized, symbols removed, and letters only when the removed part is predictable (so
  ``Passw0rd!Passw0rd`` and ``football2024football`` are caught). See ``auth/data/README.md``.
"""

from __future__ import annotations

import functools
import os
import platform
import re
import secrets
import threading
from collections.abc import Iterable
from functools import cached_property
from importlib import resources
from typing import Any, Final, Literal

import anyio
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

__all__ = [
    "CONTEXT_WORDS",
    "MAX_PASSWORD_LENGTH",
    "PasswordPolicyError",
    "Passwords",
    "brand_words",
    "common_passwords",
    "make_hasher",
    "policy_violation",
]

Profile = Literal["auto", "owasp", "recommended"]

MAX_PASSWORD_LENGTH: Final = 1024
"""Upper bound to keep hashing cost bounded (NIST asks for *at least* 64)."""

CONTEXT_WORDS: Final = (
    "automationserver",
    "automation",
    "controlpanel",
    "control",
    "panel",
    "server",
    "administrator",
    "admin",
    "operator",
)
"""Service-specific words (NIST "context-specific words"); brand words are passed in as ``context``."""

_BLOCKLIST_RESOURCE: Final = "data/common_passwords.txt"
_SEPARATORS: Final = re.compile(r"[\s._\-]+")
_AFFIX: Final = re.compile(r"^(?P<prefix>[\d\W_]*)(?P<core>.*?)(?P<suffix>[\d\W_]*)$", re.DOTALL)
_YEAR: Final = re.compile(r"^(19|20)\d\d$")
_NON_ALNUM: Final = re.compile(r"[\W_]+")
_NON_ALPHA: Final = re.compile(r"[^a-z]+")
_SHIFTED_DIGITS: Final = str.maketrans("!@#$%^&*()", "1234567890")
# Two leet readings, because '1' and '|' stand for both 'i' and 'l'.
_LEET: Final = (
    str.maketrans("@431!0$57+|", "aaeiiosstti"),
    str.maketrans("@431!0$57+|", "aaellossttl"),
)
_KEYBOARD_RUNS: Final = (
    "qwertyuiopasdfghjklzxcvbnm",
    "qwertzuiopasdfghjklyxcvbnm",
    "azertyuiopqsdfghjklmwxcvbn",
    "1qaz2wsx3edc4rfv5tgb6yhn7ujm8ik9ol0p",
    "zaq12wsxcde34rfvbgt56yhnmju78ik90olp",
    "1q2w3e4r5t6y7u8i9o0p",
    "q1w2e3r4t5y6u7i8o9p0",
    "qazwsxedcrfvtgbyhnujmikolp",
    "!qaz@wsx#edc$rfv%tgb^yhn&ujm*ik(ol)p",
    "!@#$%^&*()_+",
    "1a2b3c4d5e6f7g8h9i",
    "a1b2c3d4e5f6g7h8i9",
)
_SEQUENCES: Final = (
    "0123456789" * 4,
    "abcdefghijklmnopqrstuvwxyz" * 2,
    *(_run * 3 for _run in _KEYBOARD_RUNS),
)


class PasswordPolicyError(ValueError):
    """A new password violates the policy; the message is safe to show the user."""


# --------------------------------------------------------------------------- hashing
def _low_resource_host() -> bool:
    if platform.machine().lower().startswith(("arm", "aarch")):
        return True
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        return False
    return total < 4 * 1024**3


def make_hasher(profile: Profile = "auto") -> PasswordHash:
    """A pwdlib ``PasswordHash`` for the configured Argon2id profile."""
    if profile == "owasp" or (profile == "auto" and _low_resource_host()):
        return PasswordHash((Argon2Hasher(memory_cost=19456, time_cost=2, parallelism=1),))
    return PasswordHash.recommended()


class Passwords:
    """Hash, verify and police passwords."""

    def __init__(
        self,
        profile: Profile = "auto",
        *,
        min_length: int = 15,
        max_concurrency: int = 2,
        max_waiting: int = 16,
        hasher: PasswordHash | None = None,
    ) -> None:
        """``hasher`` overrides the profile (tests use a cheap Argon2 hasher); ``max_waiting`` is the
        queue length at which :meth:`busy` reports True."""
        if min_length < 15:
            raise ValueError("min_length must be at least 15 (NIST SP 800-63B-4)")
        if max_concurrency < 1 or max_waiting < 1:
            raise ValueError("max_concurrency and max_waiting must be positive")
        self.profile = profile
        self.min_length = min_length
        self.max_waiting = max_waiting
        self._hasher = hasher or make_hasher(profile)
        self._limiter = anyio.CapacityLimiter(max_concurrency)
        self._gate = threading.BoundedSemaphore(max_concurrency)

    @property
    def limiter(self) -> anyio.CapacityLimiter:
        """Bounds concurrent async hash/verify work (passwords and PINs share it)."""
        return self._limiter

    def busy(self) -> bool:
        """True when at least ``max_waiting`` async verifies are queued behind :attr:`limiter`."""
        return self._limiter.statistics().tasks_waiting >= self.max_waiting

    @cached_property
    def dummy_hash(self) -> str:
        """Hash of a random, never-revealed secret, used for unknown usernames (timing equalization)."""
        return self._hasher.hash(secrets.token_urlsafe(32))

    def hash(self, password: str) -> str:
        with self._gate:
            return self._hasher.hash(password)

    def verify(self, password: str, pw_hash: str | None) -> tuple[bool, str | None]:
        """``(valid, new_hash_or_None)``. A missing (None), empty, blank or malformed ``pw_hash``
        verifies against :attr:`dummy_hash` and always fails (after the same amount of work)."""
        with self._gate:
            dummy = self.dummy_hash  # made on the first verify of any kind, not only for unknown users
            if len(password) > MAX_PASSWORD_LENGTH:
                self._hasher.verify_and_update("x", dummy)
                return False, None
            if not pw_hash or not pw_hash.strip():
                self._hasher.verify_and_update(password, dummy)
                return False, None
            try:
                return self._hasher.verify_and_update(password, pw_hash)
            except Exception:  # unknown/corrupt hash format: never an authentication
                self._hasher.verify_and_update(password, dummy)
                return False, None

    async def verify_async(self, password: str, pw_hash: str | None) -> tuple[bool, str | None]:
        """:meth:`verify` in a worker thread, at most ``max_concurrency`` at once."""
        return await anyio.to_thread.run_sync(self.verify, password, pw_hash, limiter=self._limiter)

    async def hash_async(self, password: str) -> str:
        return await anyio.to_thread.run_sync(self.hash, password, limiter=self._limiter)

    def check_policy(
        self, password: str, *, username: str | None = None, context: Iterable[str] = ()
    ) -> None:
        """Raise :class:`PasswordPolicyError` if ``password`` is not acceptable (NIST 800-63B-4).

        ``context`` adds instance words (brand/org/product names) to :data:`CONTEXT_WORDS`.
        """
        problem = policy_violation(password, min_length=self.min_length, username=username, context=context)
        if problem is not None:
            raise PasswordPolicyError(problem)


# --------------------------------------------------------------------------- policy
def brand_words(brand: Any) -> tuple[str, ...]:
    """The instance's own words (``settings.brand``: org, product and short name) that passwords must
    not be built from — the ``context`` every surface passes to :meth:`Passwords.check_policy`."""
    names = (
        getattr(brand, "org_name", ""),
        getattr(brand, "product_name", ""),
        getattr(brand, "short_name", ""),
    )
    return tuple(w for w in names if w)


@functools.cache
def common_passwords() -> frozenset[str]:
    """The bundled blocklist, normalized (case-folded, separators removed). Loaded once."""
    text = resources.files("automation_server.auth").joinpath(_BLOCKLIST_RESOURCE).read_text("utf-8")
    entries = (_compact(line) for line in text.splitlines() if not line.lstrip().startswith("#"))
    return frozenset(e for e in entries if e)


def policy_violation(
    password: str,
    *,
    min_length: int = 15,
    max_length: int = MAX_PASSWORD_LENGTH,
    username: str | None = None,
    context: Iterable[str] = (),
) -> str | None:
    """Why ``password`` is not acceptable (a message for the user), or None when it is."""
    if len(password) < min_length:
        return f"Use at least {min_length} characters."
    if len(password) > max_length:
        return f"Use at most {max_length} characters."
    if username and password.casefold() == username.casefold():
        return "The password must not be the username."
    blocklist = common_passwords()
    compact = _compact(password)
    forms = _forms(compact, blocklist)
    if any(_is_repetitive(form) for form in forms):
        return "The password repeats a character or a pattern; choose something less predictable."
    if any(_is_sequence(form) or _is_walk(form) for form in forms):
        return "The password is a keyboard, letter or number sequence; choose something less predictable."
    if any(_is_common(form, blocklist) for form in forms):
        return "The password is too common (it is on a list of passwords attackers try first)."
    words = [_compact(w) for w in (username or "", *CONTEXT_WORDS, *context)]
    for word in sorted({w for w in words if len(w) >= 3}, key=len, reverse=True):
        if word in compact and _is_weak_remainder(compact.replace(word, ""), blocklist):
            if username and word == _compact(username):
                return "The password is too close to the username."
            return "The password is too close to this system's own name; choose something else."
    return None


def _compact(value: str) -> str:
    return _SEPARATORS.sub("", value.strip().casefold())


def _leet_variants(value: str) -> set[str]:
    return {value, *(value.translate(table) for table in _LEET)}


def _forms(compact: str, blocklist: frozenset[str]) -> set[str]:
    """Normalized readings of a compact password that the checks look at.

    The compact form and its leet readings; each of those with symbols removed (``p@ss!p@ss`` →
    ``psspss``); and letters only, when what that removes is predictable padding (a year, a run, short)
    — ``football2024football`` → ``footballfootball``. Short reductions (< 8 characters) are skipped:
    they would say more about the reduction than about the password."""
    forms = {compact}
    for variant in (*_leet_variants(compact), compact.translate(_SHIFTED_DIGITS)):
        forms.add(variant)
        stripped = _NON_ALNUM.sub("", variant)
        if len(stripped) >= 8:
            forms.add(stripped)
    stripped = _NON_ALNUM.sub("", compact)
    if len(stripped) >= 8:
        forms |= _leet_variants(stripped)
    letters = _NON_ALPHA.sub("", compact)
    removed = "".join(ch for ch in compact if not ("a" <= ch <= "z"))
    if len(letters) >= 8 and removed and _predictable_affix(removed, blocklist):
        forms.add(letters)
    return forms


def _skeleton(value: str) -> str:
    """The distinct characters of ``value`` in order of first appearance (``1qaz1qaz2wsx`` → ``1qaz2wsx``)."""
    return "".join(dict.fromkeys(value))


def _is_walk(value: str) -> bool:
    """A sequence walked with repeats: ``11112222333344445555``, ``1qaz1qaz2wsx2wsx``, ``aabbccdd...``."""
    skeleton = _skeleton(value)
    return len(skeleton) < len(value) and len(skeleton) >= 3 and _is_sequence(skeleton)


def _is_repetitive(value: str) -> bool:
    """Three or fewer distinct characters, or periodic: a unit repeated, possibly cut short
    (``abcabcab``, ``passwordpasswordpass``)."""
    if len(set(value)) <= 3:
        return True
    return len(value) >= 4 and _smallest_period(value) <= len(value) // 2


def _smallest_period(value: str) -> int:
    """The smallest ``p`` with ``value[i] == value[i + p]`` for every ``i`` (KMP prefix function)."""
    prefix = [0] * len(value)
    for i in range(1, len(value)):
        k = prefix[i - 1]
        while k and value[i] != value[k]:
            k = prefix[k - 1]
        if value[i] == value[k]:
            k += 1
        prefix[i] = k
    return len(value) - prefix[-1] if value else 0


def _is_sequence(value: str) -> bool:
    if len(value) < 3:
        return False
    return any(value in seq or value in seq[::-1] for seq in _SEQUENCES)


def _predictable_affix(affix: str, blocklist: frozenset[str]) -> bool:
    """Padding people add to a common word: short, a year, a run, repetition, or itself common."""
    plain = re.sub(r"\W|_", "", affix)
    if len(affix) <= 4 or len(plain) <= 2:
        return True
    return (
        bool(_YEAR.fullmatch(plain))
        or _is_repetitive(affix)
        or _is_sequence(plain)
        or plain in blocklist
        or (len(plain) % 4 == 0 and all(_YEAR.fullmatch(plain[i : i + 4]) for i in range(0, len(plain), 4)))
    )


def _is_common(compact: str, blocklist: frozenset[str]) -> bool:
    """On the list, or a listed entry (or two joined) with predictable padding."""
    if any(v in blocklist for v in _leet_variants(compact)):
        return True
    match = _AFFIX.fullmatch(compact)
    if match is None:  # pragma: no cover - the pattern matches every string
        return False
    core, affix = match["core"], match["prefix"] + match["suffix"]
    if not core:  # digits and symbols only
        return affix in blocklist
    if not _predictable_affix(affix, blocklist):
        return False
    for variant in _leet_variants(core):
        if variant in blocklist or _is_repetitive(variant) or _is_sequence(variant):
            return True
        if any(variant[:i] in blocklist and variant[i:] in blocklist for i in range(3, len(variant) - 2)):
            return True
    return False


def _is_weak_remainder(remainder: str, blocklist: frozenset[str]) -> bool:
    """What is left after removing a context word adds too little (empty, short, or itself weak)."""
    if len(remainder) < 6:
        return True
    return (
        _is_repetitive(remainder)
        or _is_sequence(remainder)
        or _is_common(remainder, blocklist)
        or _predictable_affix(remainder, blocklist)
    )
