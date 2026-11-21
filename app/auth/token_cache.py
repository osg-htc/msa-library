"""In-memory cache of inbound CILogon access tokens.

The userinfo endpoint is the only way to tell whether an opaque token is live
(app/auth/oidc.py), and many OSPool jobs present the same token at once. This
cache makes at most one upstream call per token per revalidation window:

    unknown token      one userinfo call, shared by every concurrent caller
    known, fresh       answered from memory (`revalidate_after_seconds`)
    known, due         one shared revalidation; new claims replace the old ones,
                       which is how group membership changes are picked up
    rejected           remembered for `negative_cache_seconds`
    IdP unreachable    a known token keeps working as STALE (the route's tier
                       decides whether stale claims are good enough) and is
                       retried with backoff; an unknown token is UNAVAILABLE
                       and nothing is cached
    hard expiry        `nbf + token_lifetime_seconds` (first-seen time when the
                       token has no usable `nbf`): evicted without asking

Entries are keyed by the SHA-256 of the token. The raw token is never stored;
it exists only in the frame of the lookup that is talking to the IdP. Nothing
here logs a token or claims: only `sub`.

A 200 from userinfo is not enough on its own. `validate_claims` also requires
our issuer and one of our audiences, because CILogon answers userinfo for a
token issued to ANY of its clients.

State is per process: each worker has its own cache, and a restart empties it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from app.auth.oidc import OidcClient
from app.auth.principal import derive_requester
from app.core.auth_config import IssuerConfig
from app.core.metrics import record_token_cache, set_token_cache_entries

log = logging.getLogger("af3cache.auth.token_cache")

BACKOFF_START_SECONDS = 5.0  # doubles per consecutive failure, capped at the revalidation window


class TokenState(StrEnum):
    VALID = "valid"
    # Known-good claims, but the last revalidation could not reach the IdP.
    STALE = "stale_unverified"
    REJECTED = "rejected"
    # Cannot verify: IdP unreachable and nothing cached.
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class TokenResult:
    state: TokenState
    # Set for VALID and STALE. Claims are never logged, so not in the repr either.
    claims: Mapping[str, Any] | None = field(default=None, repr=False)
    reason: str | None = None  # short, token-free
    # How the cache answered, for the access log: the value counted in
    # af3cache_token_cache_total (hit, miss, revalidated, negative_hit, ...).
    cache: str | None = field(default=None, compare=False, repr=False)


@dataclass
class _Valid:
    claims: Mapping[str, Any]
    sub: str
    requester: str | None
    base: float  # hard expiry is base + token_lifetime_seconds; never moves
    fetched_at: float  # last SUCCESSFUL userinfo fetch
    failures: int = 0  # consecutive unavailable revalidations; > 0 means stale
    retry_at: float = 0.0  # no revalidation attempt before this time while stale


@dataclass
class _Negative:
    until: float
    reason: str


def _nbf(claims: Mapping[str, Any]) -> float | None:
    v = claims.get("nbf")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


class TokenCache:
    def __init__(
        self,
        issuer: IssuerConfig,
        oidc: OidcClient,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._issuer = issuer
        self._cfg = issuer.token_cache
        self._oidc = oidc
        self._clock = clock
        self._entries: OrderedDict[str, _Valid | _Negative] = OrderedDict()
        # Single-flight: one task per token hash while an upstream call is in
        # progress. Removed by the task's done callback.
        self._inflight: dict[str, asyncio.Task[TokenResult]] = {}
        # Bumped by flush()/evict(), so a call that was already in flight does
        # not put back what the operator just removed.
        self._epoch = 0

    # -- lookup -------------------------------------------------------------------

    async def lookup(self, token: str) -> TokenResult:
        key = hashlib.sha256(token.encode()).hexdigest()
        task = self._inflight.get(key)
        if task is None:
            cached = self._from_memory(key)
            if cached is not None:
                return cached
            task = asyncio.get_running_loop().create_task(
                self._fetch(key, token, self._epoch)
            )
            self._inflight[key] = task
            task.add_done_callback(lambda t, k=key: self._flight_done(k, t))
        # Shielded: the upstream call belongs to every waiter, so one waiter
        # being cancelled (client disconnect) must not cancel it for the rest.
        return await asyncio.shield(task)

    def _flight_done(self, key: str, task: asyncio.Task[TokenResult]) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]
        if not task.cancelled():
            task.exception()  # mark retrieved; _fetch does not raise

    def _from_memory(self, key: str) -> TokenResult | None:
        """Answer without the network, or None when an upstream call is due."""
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None:
            return None
        if isinstance(entry, _Negative):
            if now >= entry.until:
                self._drop(key)
                return None  # lapsed: the token is unknown again
            self._entries.move_to_end(key)
            record_token_cache("negative_hit")
            return TokenResult(
                TokenState.REJECTED, reason=entry.reason, cache="negative_hit"
            )
        if self._expired(entry, now):
            return self._expire(key)
        if entry.failures:
            if now < entry.retry_at:
                self._entries.move_to_end(key)
                record_token_cache("stale_served")
                return TokenResult(
                    TokenState.STALE, entry.claims, "idp_unavailable", cache="stale_served"
                )
            return None
        if now - entry.fetched_at < self._cfg.revalidate_after_seconds:
            self._entries.move_to_end(key)
            record_token_cache("hit")
            return TokenResult(TokenState.VALID, entry.claims, cache="hit")
        return None

    async def _fetch(self, key: str, token: str, epoch: int) -> TokenResult:
        """The one upstream call for this token, and the cache update after it.
        `epoch` is the cache epoch when the call was requested."""
        try:
            res = await self._oidc.userinfo(token)
        except Exception as e:  # noqa: BLE001 - userinfo() should not raise; fail closed
            log.error("token cache: userinfo raised %s", type(e).__name__)
            record_token_cache("unavailable")
            return TokenResult(
                TokenState.UNAVAILABLE, reason="internal_error", cache="unavailable"
            )
        now = self._clock()
        entry = self._entries.get(key)
        known = entry if isinstance(entry, _Valid) else None
        # A known token past its hard expiry is gone whatever the IdP said.
        if known is not None and self._expired(known, now):
            return self._expire(key)

        if res.status == "unavailable":
            if known is None:
                record_token_cache("unavailable")
                return TokenResult(
                    TokenState.UNAVAILABLE, reason="idp_unavailable", cache="unavailable"
                )
            known.failures += 1
            backoff = BACKOFF_START_SECONDS * 2 ** min(known.failures - 1, 30)
            known.retry_at = now + min(backoff, self._cfg.revalidate_after_seconds)
            self._entries.move_to_end(key)
            if known.failures == 1:
                log.warning(
                    "token cache: IdP unavailable (%s); serving stale claims for sub=%s",
                    res.detail, known.sub,
                )
            record_token_cache("stale_served")
            return TokenResult(
                TokenState.STALE, known.claims, "idp_unavailable", cache="stale_served"
            )

        if res.status == "ok":
            claims = res.claims or {}
            reason = self.validate_claims(claims)
            metric = reason if reason in ("iss_mismatch", "aud_mismatch") else "rejected"
        else:
            claims = {}
            reason = res.detail or "rejected"
            metric = "rejected"

        if reason is not None:
            if known is not None:
                log.info("token cache: sub=%s no longer accepted (%s)", known.sub, reason)
            self._store(
                key, _Negative(until=now + self._cfg.negative_cache_seconds, reason=reason)
            )
            record_token_cache(metric)
            return TokenResult(TokenState.REJECTED, reason=reason, cache=metric)

        frozen = MappingProxyType(dict(claims))
        sub = claims["sub"]
        requester = derive_requester(claims, self._issuer.requester_claims)
        if known is not None:
            known.claims, known.sub, known.requester = frozen, sub, requester
            known.fetched_at = now
            known.failures, known.retry_at = 0, 0.0
            self._entries.move_to_end(key)
            record_token_cache("revalidated")
            return TokenResult(TokenState.VALID, frozen, cache="revalidated")

        record_token_cache("miss")
        if epoch == self._epoch:
            self._store(
                key,
                _Valid(
                    claims=frozen, sub=sub, requester=requester,
                    base=self._base(claims, now, sub), fetched_at=now,
                ),
            )
        return TokenResult(TokenState.VALID, frozen, cache="miss")

    # -- expiry -------------------------------------------------------------------

    def _base(self, claims: Mapping[str, Any], now: float, sub: str) -> float:
        """Start of the token's lifetime, fixed at first sight."""
        nbf = _nbf(claims)
        if nbf is None:
            return now
        if nbf + self._cfg.token_lifetime_seconds <= now:
            # The IdP is the oracle: it says the token is live, so our configured
            # lifetime is shorter than the real one (or clocks disagree).
            log.warning(
                "token cache: userinfo accepted a token for sub=%s whose nbf + "
                "token_lifetime_seconds (%gs) is already past; counting its lifetime "
                "from now. Is token_lifetime_seconds too short?",
                sub, self._cfg.token_lifetime_seconds,
            )
            return now
        # An nbf ahead of our clock must not stretch the lifetime.
        return min(nbf, now)

    def _expired(self, entry: _Valid, now: float) -> bool:
        return now >= entry.base + self._cfg.token_lifetime_seconds

    def _expire(self, key: str) -> TokenResult:
        self._drop(key)
        record_token_cache("expired")
        return TokenResult(TokenState.REJECTED, reason="expired", cache="expired")

    def _dead(self, entry: _Valid | _Negative, now: float) -> bool:
        if isinstance(entry, _Negative):
            return now >= entry.until
        return self._expired(entry, now)

    # -- storage ------------------------------------------------------------------

    def _drop(self, key: str) -> None:
        if self._entries.pop(key, None) is not None:
            set_token_cache_entries(len(self._entries))

    def _sweep(self) -> None:
        now = self._clock()
        dead = [k for k, e in self._entries.items() if self._dead(e, now)]
        for k in dead:
            del self._entries[k]
        if dead:
            set_token_cache_entries(len(self._entries))

    def _store(self, key: str, entry: _Valid | _Negative) -> None:
        self._entries[key] = entry
        self._entries.move_to_end(key)
        if len(self._entries) > self._cfg.max_entries:
            self._sweep()  # dead entries go before live ones
            while len(self._entries) > self._cfg.max_entries:
                self._entries.popitem(last=False)  # least recently used
        set_token_cache_entries(len(self._entries))

    # -- claims -------------------------------------------------------------------

    def validate_claims(self, claims: Mapping[str, Any]) -> str | None:
        """None if these userinfo claims are acceptable, else the reason:
        "iss_mismatch" | "aud_mismatch" | "no_sub"."""
        if claims.get("iss") != self._issuer.issuer:
            return "iss_mismatch"
        aud = claims.get("aud")
        auds = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
        accepted = self._issuer.audiences
        if not any(isinstance(a, str) and a in accepted for a in auds):
            return "aud_mismatch"
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            return "no_sub"
        return None

    # -- admin --------------------------------------------------------------------

    def stats(self) -> dict:
        """Counts and ages only: no hashes, tokens, subs or claims."""
        self._sweep()
        now = self._clock()
        valid = [e for e in self._entries.values() if isinstance(e, _Valid)]
        stale = sum(1 for e in valid if e.failures)
        ages = [max(0.0, now - e.fetched_at) for e in valid]
        return {
            "entries": len(self._entries),
            "max_entries": self._cfg.max_entries,
            "valid": len(valid) - stale,
            "stale_unverified": stale,
            "negative": len(self._entries) - len(valid),
            "oldest_fetch_age_seconds": max(ages) if ages else None,
            "newest_fetch_age_seconds": min(ages) if ages else None,
        }

    def flush(self) -> int:
        """Forget everything, negative entries included. Returns entries removed."""
        n = len(self._entries)
        self._entries.clear()
        self._epoch += 1
        set_token_cache_entries(0)
        return n

    def evict(self, *, sub: str | None = None, requester: str | None = None) -> int:
        """Drop every entry for an identity (matching `sub` or `requester`), so
        the next request with any of its tokens is verified afresh. Returns
        entries removed."""
        if sub is None and requester is None:
            return 0
        self._epoch += 1
        doomed = [
            k for k, e in self._entries.items()
            if isinstance(e, _Valid)
            and ((sub is not None and e.sub == sub)
                 or (requester is not None and e.requester == requester))
        ]
        for k in doomed:
            del self._entries[k]
        if doomed:
            set_token_cache_entries(len(self._entries))
        return len(doomed)
