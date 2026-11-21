"""In-memory rate and concurrency limiters for the per-route, per-tier limits.

The API is one uvicorn process with one event loop (see `app/core/metrics.py`),
and nothing here awaits, so plain dicts are correct: no locks, no Redis. A
restart forgets every bucket, which only ever errs in the client's favour.

Callers build the key (e.g. "<route entry>|<tier index>|<ip or identity>") and
decide what a refusal means (429 + Retry-After, a metric, ...). This module
only answers "may this one through?".

    RateLimiter         token bucket per key, from `RateLimit` in auth_config:
                        capacity = burst (default per_minute), refilled
                        continuously at per_minute / 60 tokens per second.
    ConcurrencyLimiter  in-flight counter per key, from `Concurrency`.
    ip_key              client address -> key fragment (IPv6 collapses to /64).

Memory bound: a bucket that has refilled to full behaves exactly like a key
never seen, so it can be dropped at no cost to accuracy. Full buckets are swept
every max(_SWEEP_MIN, tracked keys) checks, and when a new key would exceed
`max_keys` a batch of the fullest buckets is evicted in one pass. Both are
O(tracked keys) work paid for by at least a proportional number of O(1) checks.
"""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Callable
from dataclasses import dataclass

# Float slack for "is one whole token there yet": waiting exactly `retry_after`
# must succeed even when tokens + elapsed * rate lands on 0.9999999999.
_EPS = 1e-9

# Never sweep more often than this many checks, however few keys are tracked.
_SWEEP_MIN = 1024

# Share of max_keys evicted in one go when the table is full, so the O(n log n)
# eviction pass is paid for by that many inserts rather than by each one.
_EVICT_FRACTION = 10

_IPV6_PREFIX = 64


def ip_key(host: str | None) -> str:
    """Normalise a client address into a rate-limit key.

    IPv4 is kept as is. IPv6 becomes its /64 network ("2001:db8:1:2::/64"):
    one customer typically controls a whole /64, so limiting per address would
    hand them 2**64 buckets. IPv4-mapped IPv6 ("::ffff:1.2.3.4") is the IPv4
    address, so a client is the same key over either socket family. Anything
    missing or unparseable is "unknown": such requests share one bucket rather
    than escaping the limit.
    """
    if not host:
        return "unknown"
    try:
        addr = ipaddress.ip_address(host.strip())
    except ValueError:
        return "unknown"
    if isinstance(addr, ipaddress.IPv4Address):
        return str(addr)
    if addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    shift = ipaddress.IPV6LENGTH - _IPV6_PREFIX
    return str(ipaddress.IPv6Network(((int(addr) >> shift) << shift, _IPV6_PREFIX)))


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    remaining: int  # whole tokens left after this decision (0 when not allowed)
    retry_after: float  # seconds until one token is available; 0.0 when allowed


class _Bucket:
    __slots__ = ("capacity", "rate", "tokens", "updated")

    def __init__(self, tokens: float, updated: float, capacity: float, rate: float) -> None:
        self.tokens = tokens
        self.updated = updated
        self.capacity = capacity
        self.rate = rate  # tokens per second

    def seconds_until_full(self, now: float) -> float:
        """<= 0 once the bucket is full, i.e. indistinguishable from a new key."""
        elapsed = max(0.0, now - self.updated)
        return (self.capacity - self.tokens) / self.rate - elapsed


class RateLimiter:
    """Token bucket per key. A new key starts full."""

    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, max_keys: int = 100_000
    ) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1")
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: dict[str, _Bucket] = {}
        self._checks_until_sweep = _SWEEP_MIN

    def __len__(self) -> int:
        return len(self._buckets)

    def check(self, key: str, per_minute: int, burst: int | None = None) -> RateDecision:
        """Consume one token for `key` if there is one.

        A refusal consumes nothing; its `retry_after` is the time until one
        whole token exists (always > 0). The same key may arrive with different
        parameters (per-tier config, or a reused key): the stored tokens are
        clamped to the new capacity and refilled at the new rate from now on.
        """
        if per_minute <= 0:
            raise ValueError("per_minute must be > 0")
        if burst is not None and burst <= 0:
            raise ValueError("burst must be > 0")
        capacity = float(burst if burst is not None else per_minute)
        rate = per_minute / 60.0
        now = self._clock()

        self._checks_until_sweep -= 1
        if self._checks_until_sweep <= 0:
            self._sweep_full(now)

        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self._max_keys:
                self._make_room(now)
            bucket = self._buckets[key] = _Bucket(capacity, now, capacity, rate)
        else:
            # Refill at the rate the elapsed time was earned under, then apply
            # the (possibly new) parameters.
            elapsed = max(0.0, now - bucket.updated)
            bucket.tokens = min(capacity, bucket.tokens + elapsed * bucket.rate)
            bucket.updated = now
            bucket.capacity = capacity
            bucket.rate = rate

        if bucket.tokens >= 1.0 - _EPS:
            bucket.tokens = max(0.0, bucket.tokens - 1.0)
            return RateDecision(True, int(bucket.tokens + _EPS), 0.0)
        return RateDecision(False, 0, (1.0 - bucket.tokens) / rate)

    def _sweep_full(self, now: float) -> None:
        """Drop every bucket that has refilled to full, and schedule the next
        sweep far enough out that sweeping stays O(1) per check."""
        full = [k for k, b in self._buckets.items() if b.seconds_until_full(now) <= 0]
        for k in full:
            del self._buckets[k]
        self._checks_until_sweep = max(_SWEEP_MIN, len(self._buckets))

    def _make_room(self, now: float) -> None:
        """The table is full and a new key needs a slot. Evict a batch of the
        buckets closest to full (all the full ones, at least), which gives away
        the least: a dropped key simply starts full again."""
        batch = max(1, self._max_keys // _EVICT_FRACTION)
        ranked = sorted(
            ((b.seconds_until_full(now), k) for k, b in self._buckets.items()),
            key=lambda item: item[0],
        )
        for i, (until_full, k) in enumerate(ranked):
            if i >= batch and until_full > 0:
                break
            del self._buckets[k]
        self._checks_until_sweep = max(_SWEEP_MIN, len(self._buckets))


class ConcurrencyLimiter:
    """In-flight request counter per key. The caller pairs every successful
    `acquire` with one `release` (try/finally around the handler)."""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._counts)

    def acquire(self, key: str, max_in_flight: int) -> bool:
        """True and counted, or False and not counted."""
        count = self._counts.get(key, 0)
        if count >= max_in_flight:
            return False
        self._counts[key] = count + 1
        return True

    def release(self, key: str) -> None:
        """Free one slot. A key that is not held is a no-op, so a stray release
        can neither raise nor drive a count negative."""
        count = self._counts.get(key)
        if count is None:
            return
        if count <= 1:
            del self._counts[key]
        else:
            self._counts[key] = count - 1

    def in_flight(self, key: str) -> int:
        return self._counts.get(key, 0)
