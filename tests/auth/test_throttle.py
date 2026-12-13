"""Backoff throttle and sliding-window counter (architecture §9.1, §9.5, §9.6)."""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest

from automation_server.auth.throttle import (
    FLOOR_KEY,
    OVERLONG_NAME,
    PAIR_GLOBAL_CAP_S,
    PAIR_GLOBAL_KEY,
    SiteBudget,
    Throttle,
    WindowCounter,
    backoff_delay,
    login_keys,
    pair_keys,
    pin_key,
    retry_after_header,
)
from automation_server.clock import FakeClock

Tick = Callable[[float], None]


def test_backoff_math_login_and_pin_profiles() -> None:
    login = [backoff_delay(n, free=4, base_s=1.0, cap_s=900.0) for n in range(1, 17)]
    assert login[:4] == [0.0] * 4  # four free failures
    assert login[4:10] == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0]
    assert login[13] == 512.0 and login[14] == 900.0 and login[15] == 900.0  # capped at 15 min
    pin = [backoff_delay(n, free=4, base_s=30.0, cap_s=900.0) for n in range(1, 12)]
    assert pin[4:] == [30.0, 60.0, 120.0, 240.0, 480.0, 900.0, 900.0]
    assert backoff_delay(10_000, free=4, base_s=1.0, cap_s=900.0) == 900.0  # no overflow


def test_free_attempts_then_doubling_wait(fake_clock: FakeClock, tick: Tick) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)
    for _ in range(4):
        assert throttle.fail("k") == 0.0
        assert throttle.wait("k") == 0.0
    assert throttle.fail("k") == 1.0
    assert throttle.wait("k") == pytest.approx(1.0)
    tick(0.5)
    assert throttle.wait("k") == pytest.approx(0.5)
    tick(0.5)
    assert throttle.wait("k") == 0.0
    assert throttle.fail("k") == 2.0
    assert throttle.failures("k") == 6
    assert throttle.wait("other") == 0.0  # keys are independent


def test_never_permanent_cap_and_wait_ends(fake_clock: FakeClock, tick: Tick) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=30.0, cap_s=900.0)
    for _ in range(40):
        throttle.fail("pin:1:ip:10.0.0.9")
    assert throttle.wait("pin:1:ip:10.0.0.9") == 900.0
    tick(900)
    assert throttle.wait("pin:1:ip:10.0.0.9") == 0.0  # an attempt is allowed again


def test_charge_is_check_and_record_in_one_step(fake_clock: FakeClock, tick: Tick) -> None:
    throttle = Throttle(fake_clock, free=2, base_s=10.0)
    assert throttle.charge("u:a", "ip:x") == 0.0  # allowed, and already counted
    assert throttle.failures("u:a") == 1 and throttle.failures("ip:x") == 1
    assert throttle.charge("u:a", "ip:x") == 0.0
    assert throttle.charge("u:a", "ip:x") == 0.0  # the 3rd attempt proceeds but now owes 10 s
    assert throttle.wait("u:a") == pytest.approx(10.0)
    assert throttle.charge("u:a", "ip:y") == pytest.approx(10.0)  # refused: nothing recorded
    assert throttle.failures("ip:y") == 0 and throttle.failures("u:a") == 3
    throttle.ok("u:a")  # a success refunds
    assert throttle.charge("u:a") == 0.0 and throttle.failures("u:a") == 1
    throttle.floor(5)
    assert throttle.charge("fresh") == pytest.approx(5.0) and throttle.failures("fresh") == 0
    tick(5)
    assert throttle.charge("fresh") == 0.0


def test_concurrent_charges_cannot_bypass_the_free_attempts(fake_clock: FakeClock) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=30.0)
    allowed: list[bool] = []
    lock = threading.Lock()

    def attempt() -> None:
        ok = throttle.charge("pin:1:ip:10.0.0.66") == 0.0
        with lock:
            allowed.append(ok)

    threads = [threading.Thread(target=attempt) for _ in range(64)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed.count(True) == 5  # four free attempts plus the one that starts the 30 s wait


def test_success_resets_the_key(fake_clock: FakeClock) -> None:
    throttle = Throttle(fake_clock)
    for _ in range(6):
        throttle.fail("u:alice")
    assert throttle.wait("u:alice") > 0
    throttle.ok("u:alice")
    assert throttle.wait("u:alice") == 0.0 and throttle.failures("u:alice") == 0


def test_quiet_keys_are_forgotten(fake_clock: FakeClock, tick: Tick) -> None:
    throttle = Throttle(fake_clock, forget_after_s=3600)
    for _ in range(5):
        throttle.fail("k")
    tick(3599)
    assert throttle.failures("k") == 5
    tick(1)
    assert throttle.failures("k") == 0
    assert throttle.fail("k") == 0.0  # starts again from zero


def test_floor_applies_to_every_key(fake_clock: FakeClock, tick: Tick) -> None:
    throttle = Throttle(fake_clock, base_s=30.0)
    throttle.floor(30)
    assert throttle.wait("pin:1:token:a") == pytest.approx(30.0)
    assert throttle.wait("never-failed") == pytest.approx(30.0)
    throttle.floor(5)  # a shorter floor never shortens the current one
    assert throttle.floor_remaining() == pytest.approx(30.0)
    assert throttle.lockouts() == {}  # floors are not per-key lockouts
    tick(30)
    assert throttle.wait("never-failed") == 0.0


def test_lockouts_and_reset(fake_clock: FakeClock) -> None:
    throttle = Throttle(fake_clock, free=1)
    throttle.fail("a")
    throttle.fail("a")
    throttle.fail("b")
    assert set(throttle.lockouts()) == {"a"}
    throttle.reset("a")
    assert throttle.lockouts() == {}
    throttle.floor(10)
    throttle.reset()
    assert len(throttle) == 0 and throttle.floor_remaining() == 0.0


def test_configure_is_live(fake_clock: FakeClock) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=30.0)
    for _ in range(3):
        throttle.fail("k")
    throttle.configure(free=2)
    assert throttle.fail("k") == 60.0  # 4th failure, 2 free → 30 s × 2^(4-2-1)
    throttle.configure(cap_s=45.0, base_s=10.0)
    assert throttle.fail("k") == 40.0
    assert throttle.fail("k") == 45.0
    with pytest.raises(ValueError):
        throttle.configure(base_s=0)


def test_concurrent_failures_are_never_lost(fake_clock: FakeClock) -> None:
    throttle = Throttle(fake_clock, free=1_000_000)
    threads = [threading.Thread(target=lambda: [throttle.fail("k") for _ in range(500)]) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert throttle.failures("k") == 4000


def test_key_count_is_bounded_and_locked_keys_survive(fake_clock: FakeClock) -> None:
    """A flood of random usernames cannot grow memory or evict a key that is locked out."""
    throttle = Throttle(fake_clock, free=1, max_keys=100)
    throttle.fail("u:victim")
    assert throttle.fail("u:victim") > 0  # locked out
    for i in range(1000):
        throttle.fail(f"u:random{i}")  # each one free, so not locked
    assert len(throttle) <= 100
    assert throttle.wait("u:victim") > 0 and throttle.failures("u:victim") == 2


def test_key_helpers() -> None:
    assert login_keys("  Alice ", "10.0.0.5") == ("u:alice", "ip:10.0.0.5")
    assert login_keys("bob", None) == ("u:bob", "ip:unknown")
    assert login_keys("x" * 64, "10.0.0.5")[0] == "u:" + "x" * 64
    assert login_keys("x" * 5_000_000, "10.0.0.5") == (f"u:{OVERLONG_NAME}", "ip:10.0.0.5")  # bounded keys
    device = "d" * 22
    assert login_keys("Alice", "10.0.0.5", device=device) == (f"u:alice@device:{device}", "ip:10.0.0.5")
    assert login_keys("alice", None, device=device) == (f"u:alice@device:{device}", "ip:unknown")
    assert login_keys("alice", "10.0.0.5", device=None) == ("u:alice", "ip:10.0.0.5")
    assert pin_key(3, "token:abc") == "pin:3:token:abc"
    assert pair_keys("10.0.0.7") == ("pair:ip:10.0.0.7", PAIR_GLOBAL_KEY)
    assert retry_after_header(0.2) == "1" and retry_after_header(29.01) == "30"


def test_window_counter_slides(fake_clock: FakeClock, tick: Tick) -> None:
    counter = WindowCounter(fake_clock, window_s=3600)
    assert counter.hit() == 1
    tick(1800)
    assert counter.hit() == 2
    tick(1800)  # the first hit is now exactly one hour old → out of the window
    assert counter.count() == 1
    tick(1800)
    assert counter.count() == 0
    counter.hit()
    counter.reset()
    assert counter.count() == 0


def test_window_counter_is_bounded(fake_clock: FakeClock) -> None:
    counter = WindowCounter(fake_clock, max_events=10)
    for _ in range(50):
        counter.hit()
    assert counter.count() == 10


def test_invalid_limits_are_refused(fake_clock: FakeClock) -> None:
    with pytest.raises(ValueError):
        Throttle(fake_clock, cap_s=0)
    with pytest.raises(ValueError):
        WindowCounter(fake_clock, window_s=0)


# --------------------------------------------------------------------------- site budget (atomic floor)
def test_site_budget_arms_the_floor_at_charge_time(fake_clock: FakeClock, tick: Tick) -> None:
    site = WindowCounter(fake_clock, window_s=3600)
    budget = SiteBudget(site, floor_above=3, floor_s=30.0)
    throttle = Throttle(fake_clock, free=100, base_s=30.0)
    charges = [throttle.attempt(f"pin:1:ip:10.0.0.{i}", site=budget) for i in range(4)]
    assert all(c.allowed for c in charges) and [c.site_count for c in charges] == [1, 2, 3, 4]
    # The 4th attempt pushed the window over 3: the floor exists before any verify finished.
    refused = throttle.attempt("pin:1:ip:10.0.0.99", site=budget)
    assert not refused.allowed and refused.blocking_key == FLOOR_KEY
    assert refused.wait == pytest.approx(30.0) and site.count() == 4  # refusals are not counted
    tick(30)
    passed = throttle.attempt("pin:1:token:wall", site=budget)
    assert passed.allowed and passed.site_count == 5
    site.credit(passed.site_stamp)  # it succeeded
    assert site.count() == 4
    assert not throttle.attempt("pin:1:ip:10.0.0.100", site=budget).allowed  # re-armed by that attempt


def test_concurrent_holders_get_one_attempt_per_floor_period(fake_clock: FakeClock, tick: Tick) -> None:
    """Gate finding: the floor used to be armed only after the slow verify, so every attempt charged
    the instant it expired got through (200 of 200 in the reviewer's run)."""
    site = WindowCounter(fake_clock, window_s=3600)
    budget = SiteBudget(site, floor_above=30, floor_s=30.0)
    throttle = Throttle(fake_clock, free=4, base_s=30.0, cap_s=900.0)
    for i in range(31):  # warm-up failures from distinct holders arm the floor
        assert throttle.attempt(f"pin:1:ip:10.1.0.{i}", site=budget).allowed
    assert throttle.floor_remaining() == pytest.approx(30.0)
    tick(30)  # the floor expires
    allowed: list[bool] = []
    lock = threading.Lock()
    start = threading.Barrier(50)

    def attempt(n: int) -> None:
        start.wait()
        ok = throttle.attempt(f"pin:1:ip:10.2.{n // 250}.{n % 250}", site=budget).allowed
        with lock:
            allowed.append(ok)

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed.count(True) == 1


def test_window_counter_credit(fake_clock: FakeClock, tick: Tick) -> None:
    counter = WindowCounter(fake_clock, window_s=60)
    first = fake_clock.monotonic()
    counter.hit(at=first)
    tick(1)
    counter.hit()
    counter.credit(first)
    assert counter.count() == 1
    counter.credit(first)  # already taken back: no-op
    counter.credit(None)
    assert counter.count() == 1


# --------------------------------------------------------------------------- coalesced refusals
def test_refusals_are_audited_once_a_minute_per_key(fake_clock: FakeClock, tick: Tick) -> None:
    throttle = Throttle(fake_clock, free=0, base_s=900.0, cap_s=900.0)
    assert throttle.attempt("u:victim").allowed  # locks u:victim for 15 min
    refusals = [throttle.attempt("u:victim", f"ip:10.9.{i}.1") for i in range(500)]
    assert all(not r.allowed and r.blocking_key == "u:victim" for r in refusals)
    assert [r.audit for r in refusals].count(True) == 1 and refusals[0].suppressed == 0
    tick(60)
    later = throttle.attempt("u:victim", "ip:10.9.0.2")
    assert later.audit and later.suppressed == 499  # the summary row carries the suppressed count
    for _ in range(3):
        throttle.attempt("u:victim")
    tick(840)
    allowed = throttle.attempt("u:victim")  # the wait ended: the remainder is reported on this attempt
    assert allowed.allowed and allowed.suppressed == 3
    assert allowed.allowed_detail() == {"refused_unlogged": 3}
    assert later.refusal_detail() == {"reason": "throttled", "retry_after": 840.0, "suppressed": 499}


def test_refusal_records_are_bounded(fake_clock: FakeClock) -> None:
    throttle = Throttle(fake_clock, max_keys=50)
    for i in range(500):
        throttle.refusal(f"busy:{i}", 1.0)
    assert len(throttle._refusals) <= 50


# --------------------------------------------------------------------------- per-key caps, subjects
def test_pair_global_is_capped_low(fake_clock: FakeClock, tick: Tick) -> None:
    """Gate finding: one LAN client could keep ``pair:global`` at the 15 min cap for everyone."""
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)  # as the lifespan builds it
    for _ in range(30):
        throttle.fail(PAIR_GLOBAL_KEY)
        throttle.fail("pair:ip:10.9.9.9")
    assert throttle.wait(PAIR_GLOBAL_KEY) == pytest.approx(PAIR_GLOBAL_CAP_S) == 60.0
    assert throttle.wait("pair:ip:10.9.9.9") == pytest.approx(900.0)  # the attacker's own key is not
    assert Throttle(fake_clock, key_caps={}).key_caps == {}


def test_ok_with_a_subject_resets_only_single_subject_keys(fake_clock: FakeClock) -> None:
    throttle = Throttle(fake_clock, free=10)
    throttle.attempt("u:bob", "ip:10.0.0.66", subject="bob")
    throttle.attempt("u:bob", "ip:10.0.0.66", subject="bob")
    throttle.ok("ip:10.0.0.66", subject="bob")
    assert throttle.failures("ip:10.0.0.66") == 0  # all of them were bob's own typos
    for victim in ("victim0", "victim1", "victim2", "victim3"):
        throttle.attempt(f"u:{victim}", "ip:10.0.0.66", subject=victim)
    throttle.attempt("u:bob", "ip:10.0.0.66", subject="bob")
    throttle.ok("ip:10.0.0.66", subject="bob")
    assert throttle.failures("ip:10.0.0.66") == 5  # sprayed usernames: bob's login does not clear it
    throttle.ok("ip:10.0.0.66")
    assert throttle.failures("ip:10.0.0.66") == 0
