"""PIN storage and the PIN-entry flow (architecture §9.5): pepper, right/wrong/lockout, per-holder
throttle, the site-wide alert and floor, and audit rows."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

import pytest

from automation_server.auth.passwords import Passwords
from automation_server.auth.pin import (
    SITE_ALERT_PER_HOUR,
    SITE_FLOOR_PER_HOUR,
    PinService,
    attempt_pin,
    attempt_pin_async,
    pepper_pin,
    site_alert_active,
)
from automation_server.auth.throttle import Throttle, WindowCounter, pin_key
from automation_server.clock import FakeClock
from automation_server.db.repo import PanelRecord, Repo

Tick = Callable[[float], None]
PEPPER = b"test-pepper-not-secret"
PIN = "246810"


@pytest.fixture
def pins(repo: Repo, fast_passwords: Passwords) -> PinService:
    service = PinService(repo, fast_passwords, PEPPER)
    service.set_pin(PIN, length=6)
    return service


@pytest.fixture
def pin_throttle(fake_clock: FakeClock) -> Throttle:
    return Throttle(fake_clock, free=4, base_s=30.0, cap_s=900.0)  # as the lifespan builds it


@pytest.fixture
def site(fake_clock: FakeClock) -> WindowCounter:
    return WindowCounter(fake_clock, window_s=3600.0)


def _attempt(pins: PinService, throttle: Throttle, site: WindowCounter, pin: str, **kwargs: Any) -> Any:
    kwargs.setdefault("panel_id", 1)
    kwargs.setdefault("holder", "token:kiosk-a")
    return attempt_pin(pins, throttle, site, pin=pin, **kwargs)


# --------------------------------------------------------------------------- storage
def test_pin_hash_is_peppered(pins: PinService, repo: Repo, fast_passwords: Passwords) -> None:
    record = repo.get_site_pin()
    assert record is not None and PIN not in record.pin_hash
    assert not fast_passwords.verify(PIN, record.pin_hash)[0]  # the DB alone is not enough
    assert fast_passwords.verify(pepper_pin(PEPPER, PIN), record.pin_hash)[0]
    other = PinService(repo, fast_passwords, b"another-pepper")
    assert not other.verify(PIN)  # a different pepper cannot verify


def test_set_rotate_and_formats(pins: PinService, repo: Repo, main_panel: PanelRecord) -> None:
    assert pins.configured_length() == 6
    with pytest.raises(ValueError, match="exactly 6"):
        pins.set_pin("1234", length=6)
    with pytest.raises(ValueError):
        pins.set_pin("12ab56")
    pins.set_pin("135790", length=6)  # rotate in place
    record = repo.get_site_pin()
    assert record is not None and record.rotated_at is not None
    assert pins.verify("135790") and not pins.verify(PIN)
    pins.set_pin("8642", panel_id=main_panel.id)  # per-panel override (4-8 digits)
    assert pins.verify("8642", panel_id=main_panel.id) and not pins.verify("135790", panel_id=main_panel.id)
    assert pins.verify("135790", panel_id=999)  # no override → site PIN
    assert pins.is_configured() and pins.is_configured(main_panel.id)


def test_length_setting_change_does_not_lock_out_the_stored_pin(pins: PinService, repo: Repo) -> None:
    repo.set_setting("pin.length", 4)
    assert pins.configured_length() == 4
    assert pins.verify(PIN)


def test_no_pin_configured_never_verifies(repo: Repo, fast_passwords: Passwords) -> None:
    empty = PinService(repo, fast_passwords, PEPPER)
    assert not empty.is_configured() and not empty.verify("000000") and not empty.verify("x")


async def test_verify_async_shares_the_hash_limiter(pins: PinService) -> None:
    assert await pins.verify_async(PIN) and not await pins.verify_async("000000")


# --------------------------------------------------------------------------- attempt flow
def test_right_pin(pins: PinService, pin_throttle: Throttle, site: WindowCounter, audit: Any) -> None:
    result = _attempt(pins, pin_throttle, site, PIN, panel_slug="main", ip="10.0.0.20", audit=audit)
    assert result.ok and result.retry_after == 0 and not result.throttled
    [row] = audit.rows
    assert row["action"] == "pin_ok" and row["actor_id"] == "token:kiosk-a" and row["target"] == "panel:main"
    assert row["ip"] == "10.0.0.20"


def test_wrong_pin_then_lockout_then_429(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter, audit: Any, tick: Tick
) -> None:
    waits = [_attempt(pins, pin_throttle, site, "000000", audit=audit).retry_after for _ in range(5)]
    assert waits == [0, 0, 0, 0, 30.0]  # four free, then 30 s
    refused = _attempt(pins, pin_throttle, site, PIN, audit=audit)
    assert refused.throttled and not refused.ok and refused.retry_after == pytest.approx(30.0)  # → 429
    tick(30)
    assert _attempt(pins, pin_throttle, site, "000000").retry_after == 60.0  # doubling
    tick(60)
    assert _attempt(pins, pin_throttle, site, PIN).ok  # never permanent; success resets
    assert pin_throttle.failures(pin_key(1, "token:kiosk-a")) == 0
    actions = audit.actions()
    assert (
        actions.count("pin_fail") == 6 and actions.count("pin_lockout") == 1
    )  # throttled attempt audited too
    assert audit.rows[-1]["detail"]["reason"] == "throttled"


def test_lockout_is_per_panel_and_holder(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter
) -> None:
    for _ in range(5):
        _attempt(pins, pin_throttle, site, "000000", holder="ip:10.0.0.66")
    assert _attempt(pins, pin_throttle, site, PIN, holder="ip:10.0.0.66").throttled
    assert _attempt(pins, pin_throttle, site, PIN, holder="token:wall").ok  # the real wall panel still works
    assert _attempt(pins, pin_throttle, site, PIN, holder="ip:10.0.0.66", panel_id=2).ok


def test_site_wide_alert_and_floor(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter, tick: Tick
) -> None:
    """An attacker rotating holders: every holder stays inside its free attempts, yet the site counts."""
    results = [
        _attempt(pins, pin_throttle, site, "000000", holder=f"ip:10.1.0.{i}")
        for i in range(SITE_FLOOR_PER_HOUR)
    ]
    assert [r.alert for r in results].index(True) == SITE_ALERT_PER_HOUR - 1  # alert at the 10th failure
    assert site_alert_active(site)
    assert all(r.retry_after == 0 for r in results)  # at 30/h, no floor yet
    over = _attempt(pins, pin_throttle, site, "000000", holder="ip:10.1.1.1")
    assert over.site_failures == SITE_FLOOR_PER_HOUR + 1 and over.retry_after == pytest.approx(30.0)
    fresh_holder = _attempt(pins, pin_throttle, site, PIN, holder="token:wall")
    assert fresh_holder.throttled and fresh_holder.retry_after == pytest.approx(30.0)  # floor on everyone
    tick(30)
    assert _attempt(pins, pin_throttle, site, PIN, holder="token:wall").ok
    tick(3600)
    assert not site_alert_active(site)


def test_free_attempts_follow_the_setting(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter
) -> None:
    pin_throttle.configure(free=2)  # what Services.auth.apply_settings does for pin.free_attempts
    waits = [_attempt(pins, pin_throttle, site, "111111").retry_after for _ in range(3)]
    assert waits == [0, 0, 30.0]


def test_malformed_pin_counts_as_a_failure(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter
) -> None:
    for bad in ("", "abc", "1" * 64):
        result = _attempt(pins, pin_throttle, site, bad)
        assert not result.ok and not result.throttled
    assert pin_throttle.failures(pin_key(1, "token:kiosk-a")) == 3


async def test_a_burst_of_parallel_guesses_is_throttled_too(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter
) -> None:
    """The slow verify must not let concurrent requests all pass the throttle check first."""
    results = await asyncio.gather(
        *(
            attempt_pin_async(pins, pin_throttle, site, pin=f"{n:06d}", panel_id=1, holder="ip:10.0.0.66")
            for n in range(30)
        )
    )
    assert sum(not r.throttled for r in results) == 5  # 4 free + the attempt that starts the wait
    assert site.count() == 5


async def test_async_flow(pins: PinService, pin_throttle: Throttle, site: WindowCounter, audit: Any) -> None:
    wrong = await attempt_pin_async(
        pins, pin_throttle, site, pin="000000", panel_id=1, holder="ip:x", audit=audit
    )
    assert not wrong.ok and wrong.site_failures == 1
    right = await attempt_pin_async(pins, pin_throttle, site, pin=PIN, panel_id=1, holder="ip:x", audit=audit)
    assert right.ok and audit.actions() == ["pin_fail", "pin_ok"]


async def test_concurrent_holders_get_one_verify_per_floor_period(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter, fake_clock: FakeClock
) -> None:
    """Gate finding (high): the floor was armed only after the slow verify, so 200 concurrent guesses
    from 200 holders charged the instant it expired were all verified. Now exactly one is."""
    for i in range(SITE_FLOOR_PER_HOUR + 1):  # warm-up failures from distinct holders arm the floor
        _attempt(pins, pin_throttle, site, "000000", holder=f"ip:10.1.0.{i}")
    await fake_clock.advance(30)  # the floor expires
    results = await asyncio.gather(
        *(
            attempt_pin_async(
                pins, pin_throttle, site, pin=f"{n:06d}", panel_id=1, holder=f"ip:10.2.{n // 250}.{n % 250}"
            )
            for n in range(200)
        )
    )
    assert sum(not r.throttled for r in results) == 1
    assert all(r.retry_after > 0 for r in results)


def test_concurrent_sync_attempts_from_many_holders_are_floored_too(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter, tick: Tick
) -> None:
    for i in range(SITE_FLOOR_PER_HOUR + 1):
        _attempt(pins, pin_throttle, site, "000000", holder=f"ip:10.1.0.{i}")
    tick(30)
    verified: list[bool] = []
    lock = threading.Lock()
    start = threading.Barrier(40)

    def one(n: int) -> None:
        start.wait()
        result = _attempt(pins, pin_throttle, site, f"{n:06d}", holder=f"ip:10.3.0.{n}")
        with lock:
            verified.append(not result.throttled)

    threads = [threading.Thread(target=one, args=(n,)) for n in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert verified.count(True) == 1


def test_a_success_does_not_count_toward_the_site_window(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter
) -> None:
    for _ in range(3):
        assert _attempt(pins, pin_throttle, site, PIN).ok
    assert site.count() == 0
    wrong = _attempt(pins, pin_throttle, site, "000000")
    assert wrong.site_failures == 1 and site.count() == 1


def test_throttled_refusals_are_audited_coalesced(
    pins: PinService, pin_throttle: Throttle, site: WindowCounter, audit: Any, tick: Tick
) -> None:
    """Gate finding: every free refusal wrote a row, so a flood could fill the disk and the buffer."""
    for _ in range(5):
        _attempt(pins, pin_throttle, site, "000000", holder="ip:10.0.0.66", audit=audit)
    before = len(audit.rows)
    for _ in range(200):
        assert _attempt(pins, pin_throttle, site, PIN, holder="ip:10.0.0.66", audit=audit).throttled
    throttled = audit.rows[before:]
    assert len(throttled) == 1 and throttled[0]["detail"]["reason"] == "throttled"
    tick(30)  # the holder's wait ends: the next real attempt reports what was suppressed
    assert _attempt(pins, pin_throttle, site, PIN, holder="ip:10.0.0.66", audit=audit).ok
    assert audit.rows[-1]["action"] == "pin_ok" and audit.rows[-1]["detail"]["refused_unlogged"] == 199
