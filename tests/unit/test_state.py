"""StateStore: merge semantics, per-control seq, copies, retain."""

from __future__ import annotations

from automation_server.clock import FakeClock
from automation_server.core.state import ControlState, StateStore, Status


def test_ensure_creates_unknown_state(fake_clock: FakeClock) -> None:
    store = StateStore(fake_clock)
    state = store.ensure("gym.volume")
    assert state.status is Status.UNKNOWN
    assert state.value is None and state.available is True
    assert store.seq_base == int(fake_clock.time() * 1000)
    assert state.seq == store.seq_base + 1
    assert store.ensure("gym.volume").seq == store.seq_base + 1  # idempotent
    assert "gym.volume" in store and len(store) == 1


async def test_apply_bumps_seq_only_on_change(fake_clock: FakeClock) -> None:
    store = StateStore(fake_clock)
    base = store.seq_base
    store.ensure("v")
    await fake_clock.advance(1.5)
    s1 = store.apply("v", value=0.5, status=Status.PENDING, origin="c1")
    assert s1 is not None and s1.seq == base + 2 and s1.value == 0.5 and s1.ts == fake_clock.time()
    assert store.apply("v", value=0.5, status=Status.PENDING) is None  # no-op
    s2 = store.apply("v", status=Status.CONFIRMED)
    assert s2 is not None and s2.seq == base + 3 and s2.value == 0.5 and s2.origin == "c1"
    forced = store.apply("v", force=True)
    assert forced is not None and forced.seq == base + 4


def test_bool_and_float_are_different_values(fake_clock: FakeClock) -> None:
    store = StateStore(fake_clock)
    store.apply("x", value=1.0)
    assert store.apply("x", value=True) is not None  # True == 1.0 in Python, but not for us


def test_apply_creates_missing_controls(fake_clock: FakeClock) -> None:
    store = StateStore(fake_clock)
    state = store.apply("new", value="full", status=Status.ASSUMED)
    assert state is not None and state.seq == store.seq_base + 1 and state.value == "full"


def test_readers_get_copies(fake_clock: FakeClock) -> None:
    store = StateStore(fake_clock)
    store.apply("x", value=0.1)
    got = store.get("x")
    assert got is not None
    got.value = 0.9
    assert store.get("x").value == 0.1  # type: ignore[union-attr]
    snap = store.snapshot()
    snap["x"].value = 0.7
    assert store.get("x").value == 0.1  # type: ignore[union-attr]
    assert store.get("missing") is None


def test_snapshot_subset(fake_clock: FakeClock) -> None:
    store = StateStore(fake_clock)
    for cid in ("a", "b", "c"):
        store.ensure(cid)
    assert set(store.snapshot(["a", "c", "zzz"])) == {"a", "c"}


def test_seq_survives_removal(fake_clock: FakeClock) -> None:
    store = StateStore(fake_clock)
    store.apply("x", value=0.1)
    store.apply("x", value=0.2)
    assert store.retain(["y"]) == ["x"]
    assert "x" not in store
    again = store.ensure("x")
    assert again.seq == store.seq_base + 3  # never reuses a sequence number a client has seen
    assert store.remove("x") and not store.remove("x")


def test_seq_keeps_increasing_across_a_restart() -> None:
    """A restarted server (same build) must not send seqs a client would drop as stale."""
    before = StateStore(FakeClock(wall=1_790_000_000.0))
    last = None
    for i in range(500):  # a long fader drag
        last = before.apply("v", value=i / 500)
    after = StateStore(FakeClock(wall=1_790_000_005.0))  # restarted 5 s later
    assert last is not None
    assert after.ensure("v").seq > last.seq


def test_to_dict() -> None:
    state = ControlState(value=0.5, status=Status.CONFIRMED, origin="device", seq=7)
    assert state.to_dict() == {
        "value": 0.5,
        "status": "confirmed",
        "available": True,
        "origin": "device",
        "error": None,
        "other": False,
        "ts": 0.0,
        "seq": 7,
    }  # never the structured look note (``error`` carries its text)
