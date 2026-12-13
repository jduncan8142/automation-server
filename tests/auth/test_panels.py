"""Panel authorization (architecture §9.6): pairing, allowlist, open mode, revocation, cookies."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

import pytest
from starlette.responses import Response

from automation_server.auth.panels import (
    PANEL_COOKIE_MAX_AGE,
    PanelAuth,
    attempt_pairing,
    attempt_pairing_async,
    hash_pairing_code,
    ip_in_networks,
    normalize_ip,
    set_panel_cookie,
)
from automation_server.auth.throttle import Throttle
from automation_server.clock import FakeClock
from automation_server.core.model import PanelAuthMode
from automation_server.db.repo import PanelRecord, Repo

Tick = Callable[[float], None]
PanelFactory = Callable[..., PanelRecord]


@pytest.fixture
def panel_auth(repo: Repo, fake_clock: FakeClock) -> PanelAuth:
    return PanelAuth(repo, fake_clock)


def _other_code(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


# --------------------------------------------------------------------------- pairing codes
def test_issue_stores_only_the_hash(panel_auth: PanelAuth, repo: Repo, main_panel: PanelRecord) -> None:
    code, expires_at = panel_auth.issue_pairing_code("main", created_by=None)
    assert re.fullmatch(r"\d{6}", code)
    assert (expires_at - panel_auth.clock.now()).total_seconds() == 600
    [stored] = repo.list_pairing_codes(panel_id=main_panel.id)
    assert stored.code_hash == hash_pairing_code(code) and code not in stored.code_hash
    with pytest.raises(LookupError):
        panel_auth.issue_pairing_code("nope")


def test_redeem_creates_a_token_and_cookie(
    panel_auth: PanelAuth, repo: Repo, main_panel: PanelRecord
) -> None:
    code, _ = panel_auth.issue_pairing_code("main")
    result = panel_auth.redeem_pairing_code(f" {code} ", client_ip="10.0.0.20", user_agent="Kiosk/1")
    assert result is not None
    cred = result.credential
    assert cred.panel_id == main_panel.id and cred.slug == "main" and cred.mode is PanelAuthMode.PAIRING
    token_id, secret = result.cookie_value.split(".")
    assert cred.holder == f"token:{token_id}" and cred.token_id == token_id
    token = repo.get_panel_token(token_id)
    assert token is not None and token.last_ip == "10.0.0.20" and token.user_agent == "Kiosk/1"
    assert secret not in token.secret_hash and len(secret) >= 40
    assert panel_auth.resolve("main", cookie=result.cookie_value, client_ip="10.0.0.20") == cred


def test_codes_are_single_use(panel_auth: PanelAuth, main_panel: PanelRecord) -> None:
    code, _ = panel_auth.issue_pairing_code("main")
    assert panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None) is not None
    assert panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None) is None


def test_codes_expire_after_ten_minutes(panel_auth: PanelAuth, main_panel: PanelRecord, tick: Tick) -> None:
    code, _ = panel_auth.issue_pairing_code("main")
    tick(599)
    second, _ = panel_auth.issue_pairing_code("main")  # also burns the first one
    assert panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None) is None
    tick(600)
    assert panel_auth.redeem_pairing_code(second, client_ip=None, user_agent=None) is None


def test_wrong_and_malformed_codes(panel_auth: PanelAuth, main_panel: PanelRecord) -> None:
    code, _ = panel_auth.issue_pairing_code("main")
    for bad in (_other_code(code), "12345", "1234567", "abcdef", "", "12 456"):
        assert panel_auth.redeem_pairing_code(bad, client_ip=None, user_agent=None) is None
    assert panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None) is not None


def test_ten_failures_burn_every_outstanding_code(
    panel_auth: PanelAuth, panel_factory: PanelFactory, main_panel: PanelRecord
) -> None:
    panel_factory("lobby")
    code_main, _ = panel_auth.issue_pairing_code("main")
    code_lobby, _ = panel_auth.issue_pairing_code("lobby")
    wrong = next(c for c in (f"{n:06d}" for n in range(1000)) if c not in (code_main, code_lobby))
    for _ in range(9):
        assert panel_auth.redeem_pairing_code(wrong, client_ip=None, user_agent=None) is None
        assert panel_auth.record_pairing_failure() is False
    assert panel_auth.record_pairing_failure() is True  # the 10th failure burns both panels' codes
    assert panel_auth.redeem_pairing_code(code_main, client_ip=None, user_agent=None) is None
    assert panel_auth.redeem_pairing_code(code_lobby, client_ip=None, user_agent=None) is None
    fresh, _ = panel_auth.issue_pairing_code("main")  # the admin issues a new one: a fresh budget
    assert panel_auth.pairing_failures == 0
    assert panel_auth.redeem_pairing_code(fresh, client_ip=None, user_agent=None) is not None


def test_failures_without_an_outstanding_code_do_not_count(
    panel_auth: PanelAuth, main_panel: PanelRecord
) -> None:
    for _ in range(25):
        assert panel_auth.record_pairing_failure() is False
    assert panel_auth.pairing_failures == 0
    code, _ = panel_auth.issue_pairing_code("main")
    assert panel_auth.record_pairing_failure() is False  # the first typo does not burn the new code
    assert panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None) is not None


def test_attempt_pairing_throttles_per_ip_and_globally(
    panel_auth: PanelAuth, main_panel: PanelRecord, fake_clock: FakeClock, audit: Any, tick: Tick
) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)
    code, _ = panel_auth.issue_pairing_code("main")
    wrong = _other_code(code)
    results = [
        attempt_pairing(panel_auth, throttle, code=wrong, client_ip="10.0.0.9", audit=audit) for _ in range(5)
    ]
    assert [r.retry_after for r in results] == [0, 0, 0, 0, 1.0]
    refused = attempt_pairing(panel_auth, throttle, code=code, client_ip="10.0.0.9")
    assert refused.throttled and not refused.ok  # the right code is not even checked
    # The global key is locked too: another IP must also wait.
    other = attempt_pairing(panel_auth, throttle, code=code, client_ip="10.0.0.10")
    assert other.throttled
    tick(1.0)
    ok = attempt_pairing(
        panel_auth, throttle, code=code, client_ip="10.0.0.10", user_agent="Kiosk", audit=audit
    )
    assert ok.ok and ok.result is not None
    assert throttle.wait("pair:global") == 0 and throttle.wait("pair:ip:10.0.0.10") == 0
    assert audit.actions().count("pair_fail") == 5 and "panel_paired" in audit.actions()


async def test_parallel_pairing_burst_is_throttled(
    panel_auth: PanelAuth, main_panel: PanelRecord, fake_clock: FakeClock
) -> None:
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)
    code, _ = panel_auth.issue_pairing_code("main")
    wrong = _other_code(code)
    results = await asyncio.gather(
        *(attempt_pairing_async(panel_auth, throttle, code=wrong, client_ip="10.0.0.9") for _ in range(20))
    )
    assert sum(not r.throttled for r in results) == 5


def test_attempt_pairing_reports_the_burn(
    panel_auth: PanelAuth, main_panel: PanelRecord, fake_clock: FakeClock
) -> None:
    throttle = Throttle(fake_clock, free=1_000)  # isolate the burn rule from the backoff
    code, _ = panel_auth.issue_pairing_code("main")
    wrong = _other_code(code)
    burned = [
        attempt_pairing(panel_auth, throttle, code=wrong, client_ip=f"10.0.1.{i}").burned for i in range(10)
    ]
    assert burned == [False] * 9 + [True]
    assert not attempt_pairing(panel_auth, throttle, code=code, client_ip="10.0.0.2").ok


def test_pair_networks_keep_outsiders_from_burning_codes(
    panel_auth: PanelAuth, main_panel: PanelRecord, fake_clock: FakeClock, audit: Any
) -> None:
    """Wave 4 F23: any LAN client could burn every outstanding code with ten wrong guesses and then
    hold ``pair:global`` locked against the real kiosk."""
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)
    networks = ("198.51.100.0/24",)
    code, _ = panel_auth.issue_pairing_code("main")
    wrong = _other_code(code)
    for i in range(30):  # rotating addresses outside the kiosk network, never waiting
        attempt = attempt_pairing(
            panel_auth, throttle, code=wrong, client_ip=f"10.0.1.{i}", networks=networks, audit=audit
        )
        assert attempt.forbidden and not attempt.ok and not attempt.throttled and not attempt.burned
    outsider = attempt_pairing(panel_auth, throttle, code=code, client_ip="192.168.1.9", networks=networks)
    assert outsider.forbidden and not outsider.ok  # even the right code: never checked from outside
    assert len(throttle) == 0 and panel_auth.pairing_failures == 0 and audit.rows == []
    kiosk = attempt_pairing(
        panel_auth, throttle, code=code, client_ip="::ffff:198.51.100.5", networks=networks
    )
    assert kiosk.ok and not kiosk.forbidden
    ungated = attempt_pairing(panel_auth, throttle, code=wrong, client_ip="198.51.100.6")
    assert ungated.burned is False  # no gate


# --------------------------------------------------------------------------- resolution by mode
def test_pairing_cookie_is_bound_to_its_panel(
    panel_auth: PanelAuth, panel_factory: PanelFactory, main_panel: PanelRecord
) -> None:
    panel_factory("lobby")
    code, _ = panel_auth.issue_pairing_code("main")
    result = panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None)
    assert result is not None
    assert panel_auth.resolve("lobby", cookie=result.cookie_value, client_ip=None) is None
    token_id, secret = result.cookie_value.split(".")
    assert panel_auth.resolve("main", cookie=f"{token_id}.{secret[:-1]}x", client_ip=None) is None
    for garbage in (None, "", "nodot", ".", f"{token_id}.", "a.b", f"{token_id}.{secret}.extra"):
        assert panel_auth.resolve("main", cookie=garbage, client_ip=None) is None
    assert panel_auth.resolve("nope", cookie=result.cookie_value, client_ip=None) is None


def test_token_last_seen_is_touched_sparingly(
    panel_auth: PanelAuth, repo: Repo, main_panel: PanelRecord, tick: Tick
) -> None:
    code, _ = panel_auth.issue_pairing_code("main")
    result = panel_auth.redeem_pairing_code(code, client_ip="10.0.0.20", user_agent=None)
    assert result is not None and result.credential.token_id
    first = repo.get_panel_token(result.credential.token_id)
    tick(30)
    panel_auth.resolve("main", cookie=result.cookie_value, client_ip="10.0.0.20")
    assert repo.get_panel_token(result.credential.token_id).last_seen_at == first.last_seen_at  # type: ignore[union-attr]
    tick(31)
    panel_auth.resolve("main", cookie=result.cookie_value, client_ip="10.0.0.21")
    token = repo.get_panel_token(result.credential.token_id)
    assert token is not None and token.last_seen_at > first.last_seen_at and token.last_ip == "10.0.0.21"  # type: ignore[operator, union-attr]


def test_allowlist_mode(panel_auth: PanelAuth, panel_factory: PanelFactory) -> None:
    gym = panel_factory("gym", mode=PanelAuthMode.ALLOWLIST, cidrs=("192.0.2.0/24", "203.0.113.5"))
    cred = panel_auth.resolve("gym", cookie=None, client_ip="192.0.2.31")
    assert cred is not None and cred.panel_id == gym.id and cred.holder == "ip:192.0.2.31"
    assert cred.mode is PanelAuthMode.ALLOWLIST and cred.token_id is None
    assert panel_auth.resolve("gym", cookie=None, client_ip="::ffff:203.0.113.5") is not None
    assert panel_auth.resolve("gym", cookie=None, client_ip="203.0.113.6") is None
    assert panel_auth.resolve("gym", cookie=None, client_ip=None) is None
    assert panel_auth.resolve("gym", cookie=None, client_ip="testclient") is None


def test_allowlist_ignores_pairing_cookies_and_vice_versa(
    panel_auth: PanelAuth, panel_factory: PanelFactory, repo: Repo, main_panel: PanelRecord
) -> None:
    code, _ = panel_auth.issue_pairing_code("main")
    result = panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None)
    assert result is not None
    repo.upsert_panel(repo.get_panel("main").model_copy(update={"auth_mode": PanelAuthMode.ALLOWLIST}))  # type: ignore[union-attr]
    assert panel_auth.resolve("main", cookie=result.cookie_value, client_ip="10.9.9.9") is None
    panel_factory("pairing-only", cidrs=("10.0.0.0/8",))  # site default: pairing
    assert panel_auth.resolve("pairing-only", cookie=None, client_ip="10.1.2.3") is None


def test_open_mode(panel_auth: PanelAuth, panel_factory: PanelFactory) -> None:
    demo = panel_factory("demo", mode=PanelAuthMode.OPEN)
    cred = panel_auth.resolve("demo", cookie=None, client_ip="192.168.1.77")
    assert cred is not None and cred.panel_id == demo.id and cred.holder == "ip:192.168.1.77"
    assert panel_auth.resolve("demo", cookie=None, client_ip=None).holder == "ip:unknown"  # type: ignore[union-attr]


def test_site_default_mode_and_override(
    panel_auth: PanelAuth, repo: Repo, panel_factory: PanelFactory
) -> None:
    panel_factory("a")
    panel_factory("b", mode=PanelAuthMode.OPEN)
    assert panel_auth.mode_for("a") is PanelAuthMode.PAIRING
    repo.set_setting("panel.auth_mode", "open")
    assert panel_auth.mode_for("a") is PanelAuthMode.OPEN
    assert panel_auth.resolve("a", cookie=None, client_ip="10.0.0.1") is not None
    assert panel_auth.mode_for("b") is PanelAuthMode.OPEN and panel_auth.mode_for("zzz") is None


def test_kiosk_resolution(panel_auth: PanelAuth, panel_factory: PanelFactory, repo: Repo) -> None:
    gym = panel_factory("gym", mode=PanelAuthMode.ALLOWLIST, cidrs=("192.0.2.0/24",))
    lobby = panel_factory("lobby")
    code, _ = panel_auth.issue_pairing_code("lobby")
    paired = panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None)
    assert paired is not None
    # A pairing cookie wins over the IP; the IP maps to the allowlisted panel.
    assert panel_auth.resolve_any(cookie=paired.cookie_value, client_ip="192.0.2.5").panel_id == lobby.id  # type: ignore[union-attr]
    assert panel_auth.resolve_any(cookie=None, client_ip="192.0.2.5").panel_id == gym.id  # type: ignore[union-attr]
    assert panel_auth.resolve_any(cookie=None, client_ip="198.51.100.5") is None
    # Open panels: only on request (?panel=) or when they are the only panel.
    panel_factory("demo", mode=PanelAuthMode.OPEN)
    assert panel_auth.resolve_kiosk(cookie=None, client_ip="198.51.100.5") is None  # three panels
    requested = panel_auth.resolve_kiosk(cookie=None, client_ip="198.51.100.5", requested_slug="demo")
    assert requested is not None and requested.slug == "demo"
    assert panel_auth.resolve_kiosk(cookie=None, client_ip="198.51.100.5", requested_slug="lobby") is None
    for slug in ("gym", "lobby"):
        repo.delete_panel(slug)
    assert panel_auth.resolve_kiosk(cookie=None, client_ip="198.51.100.5").slug == "demo"  # type: ignore[union-attr]


# --------------------------------------------------------------------------- revocation
def test_revoke_token_notifies_listeners(panel_auth: PanelAuth, main_panel: PanelRecord) -> None:
    closed: list[str] = []
    panel_auth.add_revoke_listener(closed.append)
    panel_auth.add_revoke_listener(lambda token_id: (_ for _ in ()).throw(RuntimeError("listener bug")))
    code, _ = panel_auth.issue_pairing_code("main")
    result = panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None)
    assert result is not None and result.credential.token_id
    assert panel_auth.revoke_token(result.credential.token_id)  # a failing listener does not break revoke
    assert closed == [result.credential.token_id]
    assert panel_auth.resolve("main", cookie=result.cookie_value, client_ip=None) is None
    assert not panel_auth.revoke_token(result.credential.token_id)  # already revoked: no second notice
    assert closed == [result.credential.token_id]


def test_revoke_panel(panel_auth: PanelAuth, main_panel: PanelRecord) -> None:
    closed: list[str] = []
    panel_auth.add_revoke_listener(closed.append)
    cookies = []
    for _ in range(2):
        code, _ = panel_auth.issue_pairing_code("main")
        result = panel_auth.redeem_pairing_code(code, client_ip=None, user_agent=None)
        assert result is not None
        cookies.append(result.cookie_value)
    assert sorted(panel_auth.revoke_panel("main")) == sorted(closed) and len(closed) == 2
    assert all(panel_auth.resolve("main", cookie=c, client_ip=None) is None for c in cookies)
    assert panel_auth.revoke_panel("nope") == []


# --------------------------------------------------------------------------- cookies and IPs
def test_panel_cookie_attributes() -> None:
    response = Response()
    set_panel_cookie(response, "tok.secret", https=False)
    header = response.headers["set-cookie"]
    assert header.startswith("as_panel=tok.secret;")
    assert f"Max-Age={PANEL_COOKIE_MAX_AGE}" in header and "HttpOnly" in header
    assert "Path=/" in header and "SameSite=strict" in header and "Secure" not in header
    secure = Response()
    set_panel_cookie(secure, "tok.secret", https=True)
    assert (
        secure.headers["set-cookie"].startswith("__Host-as_panel=")
        and "Secure" in secure.headers["set-cookie"]
    )
    assert "Domain" not in secure.headers["set-cookie"]


def test_ip_helpers() -> None:
    assert normalize_ip("::ffff:192.168.1.5") == "192.168.1.5"
    assert normalize_ip("[fd00::1]") == "fd00::1"
    assert normalize_ip("testclient") is None and normalize_ip(None) is None
    assert ip_in_networks("10.0.0.5", ["10.0.0.0/24", "bogus"])
    assert not ip_in_networks("10.0.1.5", ["10.0.0.0/24"])
    assert not ip_in_networks("fd00::1", ["10.0.0.0/8"])
    assert not ip_in_networks("nope", ["0.0.0.0/0"])


# --------------------------------------------------------------------------- gate findings
def test_unrelated_events_do_not_refresh_the_burn_budget(
    panel_auth: PanelAuth, panel_factory: PanelFactory, main_panel: PanelRecord
) -> None:
    """§9.6: 10 failures from any source while a code is outstanding burn every outstanding code —
    issuing (or redeeming) another panel's code must not hand the older code a fresh budget."""
    panel_factory("lobby")
    panel_factory("hall")
    code_main, _ = panel_auth.issue_pairing_code("main")
    for _ in range(9):
        assert panel_auth.record_pairing_failure() is False
    code_lobby, _ = panel_auth.issue_pairing_code("lobby")  # used to reset the counter to 0
    assert panel_auth.pairing_failures == 9
    code_hall, _ = panel_auth.issue_pairing_code("hall")
    assert panel_auth.redeem_pairing_code(code_hall, client_ip=None, user_agent=None) is not None
    assert panel_auth.pairing_failures == 9  # a redeem with codes still outstanding does not reset it
    assert panel_auth.record_pairing_failure() is True  # the 10th failure against main's code burns all
    assert panel_auth.redeem_pairing_code(code_main, client_ip=None, user_agent=None) is None
    assert panel_auth.redeem_pairing_code(code_lobby, client_ip=None, user_agent=None) is None
    fresh, _ = panel_auth.issue_pairing_code("main")  # nothing outstanding: a fresh budget
    assert panel_auth.pairing_failures == 0
    assert panel_auth.redeem_pairing_code(fresh, client_ip=None, user_agent=None) is not None
    assert panel_auth.pairing_failures == 0


def test_codes_are_stored_as_an_hmac_with_a_server_key(
    repo: Repo, fake_clock: FakeClock, main_panel: PanelRecord
) -> None:
    """A DB copy or backup must not reveal a live code by brute-forcing the 10⁶ code space."""
    key = b"server-secret-from-secrets-dir"
    keyed = PanelAuth(repo, fake_clock, code_key=key)
    code, _ = keyed.issue_pairing_code("main")
    [stored] = repo.list_pairing_codes(panel_id=main_panel.id)
    assert stored.code_hash == hash_pairing_code(code, key) != hash_pairing_code(code)
    assert PanelAuth(repo, fake_clock).redeem_pairing_code(code, client_ip=None, user_agent=None) is None
    assert keyed.redeem_pairing_code(code, client_ip=None, user_agent=None) is not None
    # A keyed server still redeems a code issued by a keyless instance (e.g. an un-updated CLI).
    legacy, _ = PanelAuth(repo, fake_clock).issue_pairing_code("main")
    assert keyed.redeem_pairing_code(legacy, client_ip=None, user_agent=None) is not None


def test_one_lan_client_cannot_keep_pairing_locked_for_long(
    panel_auth: PanelAuth, main_panel: PanelRecord, fake_clock: FakeClock, tick: Tick
) -> None:
    """Gate finding: 14 bad codes from one address kept ``pair:global`` at the 15 min cap, so the
    kiosk typing the admin's fresh code was told to wait 900 s."""
    throttle = Throttle(fake_clock, free=4, base_s=1.0, cap_s=900.0)  # as the lifespan builds it
    for _ in range(14):
        tick(throttle.wait("pair:ip:10.9.9.9"))
        attempt_pairing(panel_auth, throttle, code="00000x", client_ip="10.9.9.9")
    code, _ = panel_auth.issue_pairing_code("main")
    kiosk = attempt_pairing(panel_auth, throttle, code=code, client_ip="10.0.5.5")
    assert kiosk.throttled and kiosk.retry_after <= 60.0
    tick(kiosk.retry_after)
    assert attempt_pairing(panel_auth, throttle, code=code, client_ip="10.0.5.5").ok
    assert throttle.wait("pair:ip:10.9.9.9") > 60.0  # the noisy address itself still waits long


def test_throttled_pairing_refusals_are_audited_coalesced(
    panel_auth: PanelAuth, main_panel: PanelRecord, fake_clock: FakeClock, audit: Any
) -> None:
    throttle = Throttle(fake_clock, free=0, base_s=30.0, cap_s=900.0)
    attempt_pairing(panel_auth, throttle, code="000000", client_ip="10.0.0.9", audit=audit)
    before = len(audit.rows)
    for n in range(300):
        assert attempt_pairing(
            panel_auth, throttle, code="000000", client_ip=f"fd00::{n}", audit=audit
        ).throttled
    rows = audit.rows[before:]
    assert len(rows) == 1 and rows[0]["detail"] == {
        "reason": "throttled",
        "retry_after": 30.0,
        "suppressed": 0,
    }
