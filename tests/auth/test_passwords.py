"""Password hashing and the NIST SP 800-63B-4 policy (architecture §9.1)."""

from __future__ import annotations

import asyncio
import threading

import pytest
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from automation_server.auth.passwords import (
    MAX_PASSWORD_LENGTH,
    PasswordPolicyError,
    Passwords,
    common_passwords,
    make_hasher,
    policy_violation,
)

GOOD = "the river runs deep at midnight"


# --------------------------------------------------------------------------- policy
def test_minimum_length_is_fifteen_and_counts_code_points() -> None:
    assert "at least 15" in (policy_violation("a7#kQ9!mx2Lp0z") or "")  # 14
    assert policy_violation("a7#kQ9!mx2Lp0zW") is None  # 15
    assert policy_violation("ünïcödé wörds ♥ x9") is None
    assert "at least 20" in (policy_violation(GOOD[:19], min_length=20) or "")


def test_long_passwords_are_allowed_and_bounded() -> None:
    assert policy_violation("plum kettle orbit " * 3 + "and one more line to make it long") is None
    assert "at most" in (policy_violation("x7" * (MAX_PASSWORD_LENGTH // 2) + "y") or "")
    assert policy_violation(("a1b2c3d4e5" * 7)[:64]) is not None  # 64 chars allowed, but periodic
    assert policy_violation("passwordpasswordpass") is not None


def test_no_composition_rules() -> None:
    assert policy_violation("lowercase letters only here") is None
    assert policy_violation("839201749302847") is None  # digits only, random
    assert policy_violation("ALLCAPSLETTERSHERE") is None


def test_no_trimming_or_case_folding_of_the_password(fast_passwords: Passwords) -> None:
    pw_hash = fast_passwords.hash(" " + GOOD)
    assert fast_passwords.verify(" " + GOOD, pw_hash)[0]
    assert not fast_passwords.verify(GOOD, pw_hash)[0]
    assert not fast_passwords.verify(" " + GOOD.upper(), pw_hash)[0]


@pytest.mark.parametrize(
    "password",
    [
        "passwordpassword",
        "Password123456789",
        "P@ssw0rd123456789",
        "iloveyouiloveyou",
        "aaaaaaaaaaaaaaaa",
        "abcabcabcabcabcabc",
        "123456789012345",
        "1q2w3e4r5t6y7u8i",
        "qwertyuiopasdfgh",
        "zxcvbnmasdfghjkl",
        "monkeyfootball2024",
        "Summer2024Summer2025",
        "dragon!!!!!!!!!!!",
        "thequickbrownfox",
        "administrator123",
        "letmein-letmein-letmein",
        # gate findings: shifted walks, repeated blocks, joined/padded/symbol-split variants
        "1qaz!QAZ2wsx@WSX",
        "11112222333344445555",
        "aabbccddeeffgghh",
        "football2023football",
        "football2024football",
        "Passw0rd!Passw0rd",
        "Wintertime12345!",
        "ihateyouiloveyou",
        "manchesterunited",
        "mypasswordis1234",
        "welcometomyhouse",
    ],
)
def test_common_and_predictable_passwords_are_refused(password: str) -> None:
    assert policy_violation(password) is not None


def test_context_words_and_username_are_refused() -> None:
    assert "username" in (policy_violation("zorgon1234567890", username="zorgon") or "")
    assert policy_violation("Zorgon Zorgon Zorgon!", username="zorgon") is not None
    assert "username" in (policy_violation("zorgon-qq", min_length=8, username="zorgon") or "")
    assert "must not be the username" in (
        policy_violation("averylongusername", username="AVeryLongUsername") or ""
    )
    assert policy_violation("automation server 2026") is not None
    assert policy_violation("controlpanel2026!!") is not None
    assert "own name" in (policy_violation("myserver123456789") or "")
    assert "own name" in (policy_violation("Acme Lighting 123456", context=["Acme Lighting"]) or "")
    assert policy_violation("badminton tournament") is None  # contains "admin", plenty left


def test_passphrases_pass() -> None:
    for password in (GOOD, "tr0ub4dor&3 xkcd long", "sunshine29471038", "myobserverstation2"):
        assert policy_violation(password) is None, password


def test_check_policy_raises_with_a_message(fast_passwords: Passwords) -> None:
    with pytest.raises(PasswordPolicyError, match="too common"):
        fast_passwords.check_policy("Password123456789")
    fast_passwords.check_policy(GOOD, username="alice")


def test_random_passwords_and_passphrases_are_not_false_positives() -> None:
    import random
    import secrets as pysecrets

    words = [
        "plum",
        "kettle",
        "orbit",
        "marble",
        "lantern",
        "copper",
        "velvet",
        "glacier",
        "meadow",
        "saddle",
    ]
    rng = random.Random(7)
    for _ in range(300):
        assert policy_violation(pysecrets.token_urlsafe(12)) is None
        assert policy_violation(" ".join(rng.sample(words, 4))) is None


def test_blocklist_is_bundled_and_normalized() -> None:
    entries = common_passwords()
    assert len(entries) >= 3000  # architecture §9.1: a top-3000-sized list
    assert {"password", "qwerty", "123456", "iloveyou", "letmein"} <= entries
    assert all(entry == entry.casefold() and " " not in entry for entry in entries)
    assert not any(entry.startswith("#") for entry in entries)


def test_min_length_cannot_go_below_nist() -> None:
    with pytest.raises(ValueError):
        Passwords(min_length=8)


# --------------------------------------------------------------------------- hashing
def test_profiles() -> None:
    owasp = make_hasher("owasp").hash("x")
    assert "$argon2id$" in owasp and "m=19456,t=2,p=1" in owasp
    assert "m=65536,t=3,p=4" in make_hasher("recommended").hash("x")


def test_verify_and_rehash_on_profile_change() -> None:
    old = Passwords("owasp")
    pw_hash = old.hash(GOOD)
    new = Passwords("recommended")
    valid, updated = new.verify(GOOD, pw_hash)
    assert valid and updated is not None and "m=65536" in updated
    assert new.verify(GOOD, updated) == (True, None)


def test_unknown_user_uses_the_dummy_hash(fast_passwords: Passwords) -> None:
    assert fast_passwords.verify(GOOD, None) == (False, None)
    assert fast_passwords.dummy_hash.startswith("$argon2id$")


def test_malformed_hash_and_oversized_password_fail_closed(fast_passwords: Passwords) -> None:
    assert fast_passwords.verify(GOOD, "x") == (False, None)
    assert fast_passwords.verify("y" * (MAX_PASSWORD_LENGTH + 1), fast_passwords.hash(GOOD)) == (False, None)


@pytest.mark.parametrize("stored", ["", " ", "   ", "\n", "\t "])
def test_blank_stored_hash_never_authenticates(fast_passwords: Passwords, stored: str) -> None:
    """Gate finding: ``pw_hash or dummy`` used to verify an empty hash against the dummy hash of a
    public literal, so that literal logged in to an account with ``pw_hash = ''``."""
    for guess in ("dummy-password-for-timing-equalization", "", GOOD):
        assert fast_passwords.verify(guess, stored) == (False, None)


def test_dummy_hash_is_of_a_random_secret_and_made_on_the_first_verify(fast_passwords: Passwords) -> None:
    pw_hash = fast_passwords.hash(GOOD)
    assert "dummy_hash" not in vars(fast_passwords)
    fast_passwords.verify(GOOD, pw_hash)  # a *known* user's verify computes it too (no first-call oracle)
    assert "dummy_hash" in vars(fast_passwords)
    hasher = PasswordHash((Argon2Hasher(memory_cost=1024, time_cost=1, parallelism=1),))
    assert not hasher.verify("dummy-password-for-timing-equalization", fast_passwords.dummy_hash)


def test_sync_hash_and_verify_are_bounded_too() -> None:
    """``attempt_pin`` (sync, threadpool) and friends must not bypass the hashing bound."""
    active = 0
    peak = 0
    lock = threading.Lock()
    both_in = threading.Event()

    class TrackingHasher(Argon2Hasher):
        def verify(self, password: str | bytes, hash: str | bytes) -> bool:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active >= 2:
                    both_in.set()
            try:
                both_in.wait(0.2)  # give a third thread every chance to get in (it must not)
                return super().verify(password, hash)
            finally:
                with lock:
                    active -= 1

    passwords = Passwords(
        hasher=PasswordHash((TrackingHasher(memory_cost=1024, time_cost=1, parallelism=1),)),
        max_concurrency=2,
    )
    pw_hash = passwords.hash(GOOD)
    passwords.verify(GOOD, pw_hash)  # dummy computed
    threads = [threading.Thread(target=passwords.verify, args=(GOOD, pw_hash)) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert 1 <= peak <= 2


async def test_busy_when_too_many_verifies_are_queued() -> None:
    release = threading.Event()

    class BlockingHasher(Argon2Hasher):
        def verify(self, password: str | bytes, hash: str | bytes) -> bool:
            release.wait(5)
            return super().verify(password, hash)

    passwords = Passwords(
        hasher=PasswordHash((BlockingHasher(memory_cost=1024, time_cost=1, parallelism=1),)),
        max_concurrency=1,
        max_waiting=3,
    )
    pw_hash = passwords.hash(GOOD)
    assert not passwords.busy()
    tasks = [asyncio.create_task(passwords.verify_async(GOOD, pw_hash)) for _ in range(4)]
    for _ in range(500):
        if passwords.busy():
            break
        await asyncio.sleep(0.002)
    assert passwords.busy()  # one running, three waiting
    release.set()
    assert all(valid for valid, _ in await asyncio.gather(*tasks))
    assert not passwords.busy()


async def test_verify_async_runs_in_threads_behind_the_limiter() -> None:
    seen: set[int] = set()
    active = 0
    peak = 0
    lock = threading.Lock()

    class SlowHasher(Argon2Hasher):
        def verify(self, password: str | bytes, hash: str | bytes) -> bool:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                seen.add(threading.get_ident())
            try:
                return super().verify(password, hash)
            finally:
                with lock:
                    active -= 1

    hasher = PasswordHash((SlowHasher(memory_cost=1024, time_cost=1, parallelism=1),))
    passwords = Passwords(hasher=hasher, max_concurrency=2)
    pw_hash = passwords.hash(GOOD)
    results = await asyncio.gather(*(passwords.verify_async(GOOD, pw_hash) for _ in range(8)))
    assert all(valid for valid, _ in results)
    assert peak <= 2 and threading.get_ident() not in seen
    assert (await passwords.hash_async(GOOD)).startswith("$argon2id$")
