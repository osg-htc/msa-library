"""In-memory rate / concurrency limiters (app/auth/limits.py). Pure unit tests:
no app, no database, time from a fake monotonic clock."""

from __future__ import annotations

import pytest

from app.auth import limits
from app.auth.limits import ConcurrencyLimiter, RateDecision, RateLimiter, ip_key


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


# --- RateLimiter -----------------------------------------------------------


def test_fresh_key_allows_burst_then_refuses(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    decisions = [rl.check("k", per_minute=60, burst=5) for _ in range(5)]
    assert all(d.allowed for d in decisions)
    assert all(d.retry_after == 0.0 for d in decisions)
    refused = rl.check("k", per_minute=60, burst=5)
    assert refused.allowed is False
    assert refused.remaining == 0
    assert refused.retry_after > 0


def test_remaining_counts_down(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    assert [rl.check("k", 60, 4).remaining for _ in range(4)] == [3, 2, 1, 0]


def test_default_capacity_is_per_minute(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    assert rl.check("k", per_minute=7) == RateDecision(True, 6, 0.0)
    for _ in range(6):
        assert rl.check("k", per_minute=7).allowed
    assert not rl.check("k", per_minute=7).allowed


def test_retry_after_value_and_waiting_exactly_that_long(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    for _ in range(3):
        rl.check("k", per_minute=30, burst=3)
    # 30/min = one token every 2 s.
    assert rl.check("k", 30, 3).retry_after == pytest.approx(2.0)

    clock.advance(0.5)
    refused = rl.check("k", 30, 3)
    assert not refused.allowed
    assert refused.retry_after == pytest.approx(1.5)

    clock.advance(refused.retry_after)
    assert rl.check("k", 30, 3) == RateDecision(True, 0, 0.0)
    assert not rl.check("k", 30, 3).allowed


@pytest.mark.parametrize("per_minute", [1, 7, 13, 600])
def test_waiting_retry_after_always_allows_one(clock: FakeClock, per_minute: int) -> None:
    # Awkward rates and repeated waits: float rounding must never turn "wait
    # exactly retry_after" into another refusal.
    rl = RateLimiter(clock=clock)
    assert rl.check("k", per_minute, 1).allowed
    for _ in range(200):
        refused = rl.check("k", per_minute, 1)
        assert not refused.allowed
        clock.advance(refused.retry_after)
        assert rl.check("k", per_minute, 1).allowed


def test_refusal_consumes_nothing(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    rl.check("k", 60, 1)
    first = rl.check("k", 60, 1).retry_after
    for _ in range(50):
        assert rl.check("k", 60, 1).retry_after == pytest.approx(first)


def test_steady_state_rate_equals_per_minute(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    start = clock.t
    for _ in range(5):
        assert rl.check("k", per_minute=30, burst=5).allowed
    # Hammer at 10 req/s for 10 simulated minutes: exactly 30 per minute pass.
    allowed = 0
    for tick in range(1, 6001):
        clock.t = start + tick / 10
        allowed += rl.check("k", per_minute=30, burst=5).allowed
    assert allowed == 300


def test_refill_never_exceeds_capacity(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    for _ in range(3):
        rl.check("k", 60, 3)
    clock.advance(3600)
    assert [rl.check("k", 60, 3).allowed for _ in range(4)] == [True, True, True, False]


def test_keys_are_independent(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    assert rl.check("a", 60, 1).allowed
    assert not rl.check("a", 60, 1).allowed
    assert rl.check("b", 60, 1).allowed
    assert len(rl) == 2


def test_lower_capacity_clamps_existing_bucket(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    assert rl.check("k", 60, 10).remaining == 9
    # Same key, now capacity 2: the 9 stored tokens are clamped to 2.
    assert rl.check("k", 60, 2) == RateDecision(True, 1, 0.0)
    assert rl.check("k", 60, 2).allowed
    assert not rl.check("k", 60, 2).allowed


def test_higher_capacity_and_new_rate_apply_from_now(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock)
    assert rl.check("k", 60, 1).allowed
    # Raising the capacity does not conjure tokens; the new rate (6/min = one
    # per 10 s) sets the wait.
    refused = rl.check("k", per_minute=6, burst=5)
    assert not refused.allowed
    assert refused.retry_after == pytest.approx(10.0)
    clock.advance(30)
    assert [rl.check("k", 6, 5).allowed for _ in range(4)] == [True, True, True, False]


@pytest.mark.parametrize(("per_minute", "burst"), [(0, None), (-1, None), (10, 0), (10, -3)])
def test_rejects_nonpositive_parameters(per_minute: int, burst: int | None) -> None:
    with pytest.raises(ValueError):
        RateLimiter().check("k", per_minute, burst)


def test_rejects_nonpositive_max_keys() -> None:
    with pytest.raises(ValueError):
        RateLimiter(max_keys=0)


def test_idle_full_buckets_are_pruned(clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits, "_SWEEP_MIN", 10)
    rl = RateLimiter(clock=clock)
    for i in range(5):
        rl.check(f"idle-{i}", 60, 2)
    assert len(rl) == 5
    clock.advance(120)  # every bucket is full again
    for _ in range(10):
        rl.check("busy", 60, 2)
    assert len(rl) == 1
    # A pruned key simply starts full.
    assert rl.check("idle-0", 60, 2) == RateDecision(True, 1, 0.0)


def test_sweep_keeps_buckets_that_are_not_full(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limits, "_SWEEP_MIN", 10)
    rl = RateLimiter(clock=clock)
    rl.check("drained", 1, 1)  # needs 60 s to refill
    clock.advance(30)
    for _ in range(20):
        rl.check("busy", 60, 2)
    assert len(rl) == 2
    assert not rl.check("drained", 1, 1).allowed


def test_sweep_is_not_run_on_every_check(clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    rl = RateLimiter(clock=clock)
    sweeps = 0
    real = rl._sweep_full

    def counting(now: float) -> None:
        nonlocal sweeps
        sweeps += 1
        real(now)

    monkeypatch.setattr(rl, "_sweep_full", counting)
    for i in range(5000):
        rl.check(f"k{i}", 1, 1)
    # 5000 checks, sweep period max(1024, tracked keys).
    assert 1 <= sweeps <= 4


def test_max_keys_bound_with_live_buckets(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock, max_keys=50)
    for i in range(1000):
        rl.check(f"k{i}", 1, 1)  # all drained, none prunable as "full"
        assert len(rl) <= 50
    assert len(rl) > 0


def test_max_keys_evicts_fullest_first(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock, max_keys=3)
    rl.check("old", 1, 1)
    clock.advance(50)  # "old" is 10 s from full
    rl.check("mid", 1, 1)
    clock.advance(5)  # "old" 5 s from full, "mid" 55 s
    rl.check("new", 1, 1)
    rl.check("extra", 1, 1)  # table full: the fullest ("old") goes
    assert len(rl) == 3
    assert not rl.check("mid", 1, 1).allowed
    assert not rl.check("new", 1, 1).allowed
    assert not rl.check("extra", 1, 1).allowed


def test_max_keys_drops_all_full_buckets_at_once(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock, max_keys=30)
    for i in range(30):
        rl.check(f"k{i}", 60, 1)
    clock.advance(10)  # all full again
    rl.check("fresh", 60, 1)
    assert len(rl) == 1


def test_max_keys_one(clock: FakeClock) -> None:
    rl = RateLimiter(clock=clock, max_keys=1)
    for i in range(10):
        assert rl.check(f"k{i}", 1, 1).allowed
        assert len(rl) == 1


# --- ip_key ----------------------------------------------------------------


def test_ip_key_ipv4_unchanged() -> None:
    assert ip_key("203.0.113.7") == "203.0.113.7"
    assert ip_key(" 203.0.113.7 ") == "203.0.113.7"
    assert ip_key("203.0.113.7") != ip_key("203.0.113.8")


def test_ip_key_ipv6_collapses_to_slash_64() -> None:
    assert ip_key("2001:db8:1:2:aaaa:bbbb:cccc:dddd") == "2001:db8:1:2::/64"
    assert ip_key("2001:db8:1:2::1") == ip_key("2001:db8:1:2:ffff:ffff:ffff:ffff")
    assert ip_key("2001:db8:1:2::1") != ip_key("2001:db8:1:3::1")
    assert ip_key("::1") == "::/64"


def test_ip_key_ipv6_scope_id_is_ignored() -> None:
    assert ip_key("fe80::1%eth0") == "fe80::/64"


def test_ip_key_ipv4_mapped_ipv6() -> None:
    assert ip_key("::ffff:1.2.3.4") == "1.2.3.4"
    assert ip_key("::ffff:102:304") == "1.2.3.4"


@pytest.mark.parametrize(
    "host", [None, "", "   ", "garbage", "1.2.3", "1.2.3.4:8080", "testclient", "2001:db8::/64"]
)
def test_ip_key_unknown(host: str | None) -> None:
    assert ip_key(host) == "unknown"


# --- ConcurrencyLimiter ----------------------------------------------------


def test_concurrency_acquire_up_to_cap_then_refuse() -> None:
    cl = ConcurrencyLimiter()
    assert [cl.acquire("k", 3) for _ in range(4)] == [True, True, True, False]
    assert cl.in_flight("k") == 3  # the refusal was not counted


def test_concurrency_release_frees_a_slot() -> None:
    cl = ConcurrencyLimiter()
    assert cl.acquire("k", 1)
    assert not cl.acquire("k", 1)
    cl.release("k")
    assert cl.acquire("k", 1)


def test_concurrency_extra_release_is_harmless() -> None:
    cl = ConcurrencyLimiter()
    cl.release("never-held")
    assert cl.acquire("k", 2)
    cl.release("k")
    cl.release("k")
    cl.release("k")
    assert cl.in_flight("k") == 0
    # Not driven negative: the cap still holds.
    assert [cl.acquire("k", 2) for _ in range(3)] == [True, True, False]


def test_concurrency_zero_count_keys_are_removed() -> None:
    cl = ConcurrencyLimiter()
    assert len(cl) == 0
    cl.acquire("a", 5)
    cl.acquire("a", 5)
    cl.acquire("b", 5)
    assert len(cl) == 2
    cl.release("a")
    assert len(cl) == 2
    cl.release("a")
    cl.release("b")
    assert len(cl) == 0
    assert cl.in_flight("a") == 0


def test_concurrency_keys_are_independent() -> None:
    cl = ConcurrencyLimiter()
    assert cl.acquire("a", 1)
    assert not cl.acquire("a", 1)
    assert cl.acquire("b", 1)
    cl.release("a")
    assert cl.in_flight("a") == 0
    assert cl.in_flight("b") == 1


def test_concurrency_lowered_cap_refuses_until_drained() -> None:
    cl = ConcurrencyLimiter()
    assert cl.acquire("k", 3)
    assert cl.acquire("k", 3)
    assert not cl.acquire("k", 1)
    cl.release("k")
    assert not cl.acquire("k", 1)
    cl.release("k")
    assert cl.acquire("k", 1)
