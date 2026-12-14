"""TokenCache against the in-memory CILogon (tests/fake_cilogon.py).

Time is driven by FakeClock; `fake.calls["userinfo"]` is how each test asserts
how many upstream calls a rule is allowed to make.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging

import pytest

from app.auth.oidc import OidcClient
from app.auth.token_cache import TokenCache, TokenResult, TokenState
from app.core.auth_config import parse_auth_config
from tests.fake_cilogon import (
    ADMINS,
    CLIENT_ID,
    ISSUER,
    MEMBERS_ALL,
    USERS,
    FakeCILogon,
    FakeClock,
    base_auth_doc,
)

REVALIDATE = 60.0
NEGATIVE = 30.0
LIFETIME = 900.0


def _issuer(accepted_audiences=(), **token_cache):
    doc = base_auth_doc()
    issuer = doc["issuers"]["cilogon"]
    issuer["accepted_audiences"] = list(accepted_audiences)
    issuer["token_cache"] = {
        "revalidate_after_seconds": REVALIDATE,
        "negative_cache_seconds": NEGATIVE,
        "token_lifetime_seconds": LIFETIME,
        "upstream_timeout_seconds": 5,
        "max_entries": 100,
        **token_cache,
    }
    return parse_auth_config(doc).issuer


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def fake(clock):
    return FakeCILogon(clock)


@pytest.fixture
async def http(fake):
    async with fake.client() as client:
        yield client


@pytest.fixture
def make_cache(fake, clock, http):
    def make(**kwargs) -> TokenCache:
        issuer = _issuer(**kwargs)
        return TokenCache(issuer, OidcClient(issuer, http), clock=clock)

    return make


@pytest.fixture
def cache(make_cache):
    return make_cache()


@pytest.fixture
def metrics(monkeypatch):
    """Captured recorder calls: {"results": [...], "sizes": [...]}."""
    seen: dict[str, list] = {"results": [], "sizes": []}
    monkeypatch.setattr("app.auth.token_cache.record_token_cache", seen["results"].append)
    monkeypatch.setattr("app.auth.token_cache.set_token_cache_entries", seen["sizes"].append)
    return seen


# --- rule 1: unknown token ------------------------------------------------------


async def test_first_sight_valid(fake, cache, metrics):
    token = fake.issue_token(groups=[USERS])
    res = await cache.lookup(token)
    assert res.state is TokenState.VALID
    assert res.claims["isMemberOf"] == [USERS]
    assert res.claims["sub"] == fake.tokens[token]["sub"]
    assert res.reason is None
    assert fake.calls["userinfo"] == 1
    assert metrics["results"] == ["miss"]
    assert metrics["sizes"][-1] == 1


async def test_fifty_concurrent_first_sights_make_one_call(fake, cache):
    fake.userinfo_delay = 0.01
    token = fake.issue_token()
    results = await asyncio.gather(*(cache.lookup(token) for _ in range(50)))
    assert fake.calls["userinfo"] == 1
    assert all(r.state is TokenState.VALID for r in results)
    assert all(r.claims == fake.tokens[token] for r in results)
    assert cache._inflight == {}  # nothing left behind


async def test_concurrent_lookups_of_different_tokens_are_independent(fake, cache):
    fake.userinfo_delay = 0.01
    a, b = fake.issue_token(sub="sub-a"), fake.issue_token(sub="sub-b")
    results = await asyncio.gather(*(cache.lookup(t) for t in (a, b, a, b, "bogus", "bogus")))
    assert fake.calls["userinfo"] == 3
    assert [r.state for r in results] == [TokenState.VALID] * 4 + [TokenState.REJECTED] * 2
    assert results[0].claims["sub"] == "sub-a" and results[1].claims["sub"] == "sub-b"
    assert cache._inflight == {}


async def test_unknown_token_rejected_and_negative_cached(fake, clock, cache, metrics):
    res = await cache.lookup("bogus-token")
    assert res.state is TokenState.REJECTED
    assert res.claims is None
    assert res.reason == "http_401"
    assert fake.calls["userinfo"] == 1

    clock.advance(NEGATIVE - 1)
    for _ in range(5):
        again = await cache.lookup("bogus-token")
        assert again.state is TokenState.REJECTED and again.reason == "http_401"
    assert fake.calls["userinfo"] == 1  # negative entry answered all of them
    assert metrics["results"] == ["rejected"] + ["negative_hit"] * 5


async def test_negative_entry_lapses(fake, clock, cache):
    token = fake.issue_token()
    claims = fake.tokens.pop(token)  # not live yet
    assert (await cache.lookup(token)).state is TokenState.REJECTED
    fake.tokens[token] = claims  # now it is, but the negative entry still holds
    clock.advance(NEGATIVE - 1)
    assert (await cache.lookup(token)).state is TokenState.REJECTED
    assert fake.calls["userinfo"] == 1
    clock.advance(1)  # lapsed: unknown again
    assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 2


async def test_concurrent_rejections_make_one_call(fake, cache):
    fake.userinfo_delay = 0.01
    results = await asyncio.gather(*(cache.lookup("bogus") for _ in range(20)))
    assert fake.calls["userinfo"] == 1
    assert all(r.state is TokenState.REJECTED for r in results)


# --- rule 2: fresh entry ----------------------------------------------------------


async def test_fresh_entry_served_from_memory(fake, clock, cache, metrics):
    token = fake.issue_token()
    await cache.lookup(token)
    clock.advance(REVALIDATE - 1)
    for _ in range(10):
        assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 1
    assert metrics["results"] == ["miss"] + ["hit"] * 10


async def test_fresh_entry_needs_no_idp_at_all(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    fake.mode = "timeout"
    clock.advance(REVALIDATE - 1)
    assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 1


# --- rule 3: revalidation ---------------------------------------------------------


async def test_revalidation_after_window(fake, clock, cache, metrics):
    token = fake.issue_token()
    await cache.lookup(token)
    clock.advance(REVALIDATE)
    assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 2
    # The fetch time was reset: another full window of memory answers.
    clock.advance(REVALIDATE - 1)
    assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 2
    assert metrics["results"] == ["miss", "revalidated", "hit"]


async def test_revalidation_is_single_flight(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    clock.advance(REVALIDATE + 1)
    fake.userinfo_delay = 0.01
    results = await asyncio.gather(*(cache.lookup(token) for _ in range(50)))
    assert fake.calls["userinfo"] == 2
    assert all(r.state is TokenState.VALID for r in results)
    assert cache._inflight == {}


async def test_membership_change_seen_only_after_revalidation(fake, clock, cache):
    token = fake.issue_token(groups=[USERS])
    assert (await cache.lookup(token)).claims["isMemberOf"] == [USERS]
    fake.set_groups(token, [USERS, ADMINS])
    clock.advance(REVALIDATE - 1)
    assert (await cache.lookup(token)).claims["isMemberOf"] == [USERS]  # inside the window
    clock.advance(1)
    assert (await cache.lookup(token)).claims["isMemberOf"] == [USERS, ADMINS]
    fake.set_groups(token, [])  # and removal the same way
    clock.advance(REVALIDATE)
    assert (await cache.lookup(token)).claims["isMemberOf"] == []
    assert fake.calls["userinfo"] == 3


async def test_revocation_rejected_at_next_revalidation(fake, clock, cache, metrics):
    token = fake.issue_token()
    await cache.lookup(token)
    fake.revoke(token)
    clock.advance(REVALIDATE - 1)
    assert (await cache.lookup(token)).state is TokenState.VALID  # not yet noticed
    clock.advance(1)
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED and res.claims is None
    assert fake.calls["userinfo"] == 2
    # ...and it is negative-cached, not asked about again straight away.
    assert (await cache.lookup(token)).state is TokenState.REJECTED
    assert fake.calls["userinfo"] == 2
    assert cache.stats()["valid"] == 0 and cache.stats()["negative"] == 1
    assert metrics["results"] == ["miss", "hit", "rejected", "negative_hit"]


async def test_cached_claims_cannot_be_mutated_by_a_caller(fake, cache):
    token = fake.issue_token(groups=[USERS])
    res = await cache.lookup(token)
    with pytest.raises(TypeError):
        res.claims["isMemberOf"] = [ADMINS]


# --- rule 4: hard expiry ----------------------------------------------------------


async def test_hard_expiry_at_nbf_plus_lifetime_without_upstream_call(fake, clock, cache, metrics):
    token = fake.issue_token(nbf=clock() - 100)  # 100 s old when first seen
    await cache.lookup(token)
    clock.advance(LIFETIME - 100 - 1)
    assert (await cache.lookup(token)).state is TokenState.VALID
    calls = fake.calls["userinfo"]
    clock.advance(1)  # exactly nbf + lifetime
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED
    assert res.reason == "expired"
    assert res.claims is None
    assert fake.calls["userinfo"] == calls  # the IdP was not asked
    assert metrics["results"][-1] == "expired"
    assert cache.stats()["entries"] == 0  # evicted, not negative-cached


async def test_revalidation_does_not_move_expiry(fake, clock, cache):
    token = fake.issue_token()  # nbf = now
    await cache.lookup(token)
    for _ in range(int(LIFETIME // REVALIDATE) - 1):
        clock.advance(REVALIDATE)
        assert (await cache.lookup(token)).state is TokenState.VALID
    clock.advance(REVALIDATE)  # now at nbf + lifetime
    calls = fake.calls["userinfo"]
    assert (await cache.lookup(token)).reason == "expired"
    assert fake.calls["userinfo"] == calls


@pytest.mark.parametrize("nbf", [None, "not-a-number", True])
async def test_missing_or_bad_nbf_falls_back_to_first_seen(fake, clock, cache, nbf):
    token = fake.issue_token(nbf=None)
    if nbf is not None:
        fake.tokens[token]["nbf"] = nbf
    clock.advance(5000)  # token minted long before we first see it
    assert (await cache.lookup(token)).state is TokenState.VALID
    clock.advance(LIFETIME - 1)
    assert (await cache.lookup(token)).state is TokenState.VALID
    calls = fake.calls["userinfo"]
    clock.advance(1)
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED and res.reason == "expired"
    assert fake.calls["userinfo"] == calls


async def test_first_sight_already_past_nbf_trusts_userinfo(fake, clock, cache, caplog):
    token = fake.issue_token(nbf=clock() - LIFETIME - 500)
    with caplog.at_level(logging.WARNING, logger="af3cache.auth.token_cache"):
        res = await cache.lookup(token)
        assert res.state is TokenState.VALID
        clock.advance(REVALIDATE)
        assert (await cache.lookup(token)).state is TokenState.VALID  # revalidation: no 2nd warning
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert fake.tokens[token]["sub"] in warnings[0].getMessage()
    assert token not in caplog.text
    # Lifetime counts from first sight for this entry.
    clock.advance(LIFETIME - REVALIDATE - 1)
    assert (await cache.lookup(token)).state is TokenState.VALID
    calls = fake.calls["userinfo"]
    clock.advance(1)
    assert (await cache.lookup(token)).reason == "expired"
    assert fake.calls["userinfo"] == calls


async def test_future_nbf_does_not_stretch_lifetime(fake, clock, cache):
    token = fake.issue_token(nbf=clock() + 10_000)
    await cache.lookup(token)
    clock.advance(LIFETIME)
    assert (await cache.lookup(token)).reason == "expired"


# --- rule 5: IdP unavailable ------------------------------------------------------


@pytest.mark.parametrize("mode", ["timeout", "error"])
async def test_outage_on_known_entry_serves_stale_with_backoff(
    fake, clock, cache, metrics, mode
):
    token = fake.issue_token(groups=[USERS])
    await cache.lookup(token)
    clock.advance(REVALIDATE)
    fake.mode = mode

    res = await cache.lookup(token)  # failed revalidation no. 1
    assert res.state is TokenState.STALE
    assert res.claims["isMemberOf"] == [USERS]
    assert fake.calls["userinfo"] == 2

    # A burst of requests inside the 5 s backoff: no call storm.
    for _ in range(100):
        assert (await cache.lookup(token)).state is TokenState.STALE
    clock.advance(4.9)
    assert (await cache.lookup(token)).state is TokenState.STALE
    assert fake.calls["userinfo"] == 2

    clock.advance(0.1)  # 5 s elapsed: attempt no. 2, backoff doubles to 10 s
    assert (await cache.lookup(token)).state is TokenState.STALE
    assert fake.calls["userinfo"] == 3
    clock.advance(9.9)
    assert (await cache.lookup(token)).state is TokenState.STALE
    assert fake.calls["userinfo"] == 3
    clock.advance(0.1)  # attempt no. 3, backoff 20 s
    assert (await cache.lookup(token)).state is TokenState.STALE
    assert fake.calls["userinfo"] == 4
    clock.advance(19.9)
    await cache.lookup(token)
    assert fake.calls["userinfo"] == 4
    assert cache.stats()["stale_unverified"] == 1 and cache.stats()["valid"] == 0
    assert set(metrics["results"][2:]) == {"stale_served"}

    # Recovery: the next due attempt succeeds and the entry is VALID again.
    fake.mode = "ok"
    fake.set_groups(token, [USERS, MEMBERS_ALL])
    assert (await cache.lookup(token)).state is TokenState.STALE  # still backing off
    clock.advance(0.1)
    res = await cache.lookup(token)
    assert res.state is TokenState.VALID
    assert res.claims["isMemberOf"] == [USERS, MEMBERS_ALL]
    assert fake.calls["userinfo"] == 5
    clock.advance(REVALIDATE - 1)
    assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 5
    assert cache.stats()["stale_unverified"] == 0 and cache.stats()["valid"] == 1


async def test_backoff_is_capped_at_revalidation_window(fake, clock, cache):
    token = fake.issue_token(nbf=None)
    await cache.lookup(token)
    clock.advance(REVALIDATE)
    fake.mode = "error"
    for _ in range(8):  # 5, 10, 20, 40, then capped at 60
        await cache.lookup(token)
        clock.advance(REVALIDATE)
    calls = fake.calls["userinfo"]
    clock.advance(-0.5)  # just short of one window since the last attempt
    await cache.lookup(token)
    assert fake.calls["userinfo"] == calls
    clock.advance(0.5)
    await cache.lookup(token)
    assert fake.calls["userinfo"] == calls + 1


async def test_backoff_resets_after_recovery(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    fake.mode = "error"
    clock.advance(REVALIDATE)
    await cache.lookup(token)  # fail 1 -> 5 s
    clock.advance(5)
    await cache.lookup(token)  # fail 2 -> 10 s
    fake.mode = "ok"
    clock.advance(10)
    assert (await cache.lookup(token)).state is TokenState.VALID
    fake.mode = "error"
    clock.advance(REVALIDATE)
    await cache.lookup(token)  # first failure of a new outage -> 5 s again
    calls = fake.calls["userinfo"]
    clock.advance(5)
    await cache.lookup(token)
    assert fake.calls["userinfo"] == calls + 1


async def test_concurrent_lookups_during_outage_make_one_call(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    clock.advance(REVALIDATE)
    fake.mode = "error"
    results = await asyncio.gather(*(cache.lookup(token) for _ in range(50)))
    assert all(r.state is TokenState.STALE for r in results)
    assert fake.calls["userinfo"] == 2


async def test_stale_entry_still_hard_expires(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    fake.mode = "timeout"
    clock.advance(REVALIDATE)
    assert (await cache.lookup(token)).state is TokenState.STALE
    clock.advance(LIFETIME - REVALIDATE)
    calls = fake.calls["userinfo"]
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED and res.reason == "expired"
    assert fake.calls["userinfo"] == calls


async def test_revoked_during_outage_rejected_on_recovery(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    fake.mode = "error"
    clock.advance(REVALIDATE)
    assert (await cache.lookup(token)).state is TokenState.STALE
    fake.revoke(token)
    fake.mode = "ok"
    clock.advance(5)
    assert (await cache.lookup(token)).state is TokenState.REJECTED


@pytest.mark.parametrize("mode", ["timeout", "error"])
async def test_outage_on_unknown_token_is_unavailable_and_not_cached(
    fake, clock, cache, metrics, mode
):
    token = fake.issue_token()
    fake.mode = mode
    res = await cache.lookup(token)
    assert res.state is TokenState.UNAVAILABLE
    assert res.claims is None
    assert cache.stats()["entries"] == 0
    assert metrics["results"] == ["unavailable"]
    # Not negative-cached: it works the moment the IdP is back, no clock advance.
    fake.mode = "ok"
    assert (await cache.lookup(token)).state is TokenState.VALID


async def test_outage_does_not_disturb_a_live_negative_entry(fake, cache):
    await cache.lookup("bogus")
    fake.mode = "timeout"
    assert (await cache.lookup("bogus")).state is TokenState.REJECTED
    assert fake.calls["userinfo"] == 1


# --- claim validation -------------------------------------------------------------


async def test_wrong_issuer_rejected_and_negative_cached(fake, cache, metrics):
    token = fake.issue_token(iss="https://evil.example")
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED
    assert res.reason == "iss_mismatch"
    assert res.claims is None
    assert (await cache.lookup(token)).reason == "iss_mismatch"
    assert fake.calls["userinfo"] == 1
    assert metrics["results"] == ["iss_mismatch", "negative_hit"]
    assert cache.stats()["valid"] == 0


@pytest.mark.parametrize("iss", [None, ISSUER + "/"])
async def test_issuer_must_match_exactly(fake, cache, iss):
    assert (await cache.lookup(fake.issue_token(iss=iss))).reason == "iss_mismatch"


@pytest.mark.parametrize(
    "aud",
    [
        "cilogon:/client_id/someone-else",
        None,
        ["cilogon:/client_id/a", "cilogon:/client_id/b"],
        [],
        {"aud": CLIENT_ID},
        CLIENT_ID + "x",
    ],
)
async def test_wrong_audience_rejected(fake, cache, metrics, aud):
    token = fake.issue_token(aud=None)
    if aud is not None:
        fake.tokens[token]["aud"] = aud
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED
    assert res.reason == "aud_mismatch"
    assert (await cache.lookup(token)).state is TokenState.REJECTED
    assert fake.calls["userinfo"] == 1
    assert metrics["results"] == ["aud_mismatch", "negative_hit"]


async def test_accepted_audiences_are_accepted(fake, make_cache):
    other = "cilogon:/client_id/partner"
    cache = make_cache(accepted_audiences=[other])
    assert (await cache.lookup(fake.issue_token(aud=other))).state is TokenState.VALID
    assert (await cache.lookup(fake.issue_token(aud=CLIENT_ID))).state is TokenState.VALID
    stranger = fake.issue_token(aud="cilogon:/client_id/stranger")
    assert (await cache.lookup(stranger)).reason == "aud_mismatch"


async def test_audience_list_with_one_match_accepted(fake, cache):
    token = fake.issue_token()
    fake.tokens[token]["aud"] = ["cilogon:/client_id/other", CLIENT_ID]
    assert (await cache.lookup(token)).state is TokenState.VALID


@pytest.mark.parametrize("sub", [None, "", "   ", 12345])
async def test_missing_sub_rejected(fake, cache, metrics, sub):
    token = fake.issue_token()
    if sub is None:
        del fake.tokens[token]["sub"]
    else:
        fake.tokens[token]["sub"] = sub
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED and res.reason == "no_sub"
    assert metrics["results"] == ["rejected"]


async def test_claims_turning_invalid_at_revalidation_evicts(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    fake.tokens[token]["aud"] = "cilogon:/client_id/someone-else"
    clock.advance(REVALIDATE)
    res = await cache.lookup(token)
    assert res.state is TokenState.REJECTED and res.reason == "aud_mismatch"
    assert cache.stats()["valid"] == 0


def test_validate_claims_directly(cache):
    good = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "s"}
    assert cache.validate_claims(good) is None
    assert cache.validate_claims({**good, "iss": "https://cilogon.org"}) == "iss_mismatch"
    assert cache.validate_claims({**good, "aud": "other"}) == "aud_mismatch"
    assert cache.validate_claims({**good, "aud": [1, None]}) == "aud_mismatch"
    assert cache.validate_claims({**good, "sub": ""}) == "no_sub"
    assert cache.validate_claims({}) == "iss_mismatch"


# --- size bound -------------------------------------------------------------------


async def test_lru_eviction(fake, make_cache, metrics):
    cache = make_cache(max_entries=3)
    a, b, c, d = (fake.issue_token(sub=f"sub-{n}") for n in "abcd")
    for t in (a, b, c):
        await cache.lookup(t)
    await cache.lookup(a)  # a is now the most recently used; b the least
    await cache.lookup(d)  # evicts b
    assert cache.stats()["entries"] == 3
    assert max(metrics["sizes"]) == 3
    calls = fake.calls["userinfo"]
    for t in (a, c, d):
        await cache.lookup(t)
    assert fake.calls["userinfo"] == calls  # all still cached
    await cache.lookup(b)
    assert fake.calls["userinfo"] == calls + 1  # b had to be fetched again
    assert cache.stats()["entries"] == 3


async def test_negative_entries_count_towards_the_bound(fake, make_cache):
    cache = make_cache(max_entries=3)
    for n in range(10):
        await cache.lookup(f"bogus-{n}")
    stats = cache.stats()
    assert stats["entries"] == 3 and stats["negative"] == 3 and stats["max_entries"] == 3


async def test_dead_entries_are_dropped_before_live_ones(fake, clock, make_cache):
    cache = make_cache(max_entries=3)
    a = fake.issue_token()
    await cache.lookup("bogus-1")
    await cache.lookup(a)
    await cache.lookup("bogus-2")
    clock.advance(NEGATIVE)  # both negative entries lapsed; `a` is the LRU live one
    await cache.lookup(a)
    b, c = fake.issue_token(), fake.issue_token()
    await cache.lookup(b)  # over the bound: the lapsed negatives go, `a` stays
    await cache.lookup(c)
    calls = fake.calls["userinfo"]
    assert (await cache.lookup(a)).state is TokenState.VALID
    assert fake.calls["userinfo"] == calls
    assert cache.stats() == {**cache.stats(), "entries": 3, "valid": 3, "negative": 0}


async def test_stats_drops_expired_entries(fake, clock, cache):
    await cache.lookup(fake.issue_token())
    await cache.lookup("bogus")
    assert cache.stats()["entries"] == 2
    clock.advance(NEGATIVE)
    assert cache.stats()["entries"] == 1
    clock.advance(LIFETIME)
    assert cache.stats()["entries"] == 0


# --- flush / evict ----------------------------------------------------------------


async def test_flush_removes_everything(fake, cache, metrics):
    tokens = [fake.issue_token() for _ in range(3)]
    for t in tokens:
        await cache.lookup(t)
    await cache.lookup("bogus")
    assert cache.flush() == 4
    assert cache.stats()["entries"] == 0
    assert metrics["sizes"][-1] == 0
    assert cache.flush() == 0
    calls = fake.calls["userinfo"]
    await cache.lookup(tokens[0])
    await cache.lookup("bogus")  # the negative entry went too
    assert fake.calls["userinfo"] == calls + 2


async def test_evict_by_sub(fake, cache, metrics):
    alice1 = fake.issue_token(sub="sub-alice", eppn="alice@example.edu")
    alice2 = fake.issue_token(sub="sub-alice", eppn="alice@example.edu")
    bob = fake.issue_token(sub="sub-bob", eppn="bob@example.edu")
    for t in (alice1, alice2, bob):
        await cache.lookup(t)
    await cache.lookup("bogus")
    assert cache.evict(sub="sub-alice") == 2
    assert metrics["sizes"][-1] == 2
    assert cache.evict(sub="sub-alice") == 0
    calls = fake.calls["userinfo"]
    await cache.lookup(bob)
    assert fake.calls["userinfo"] == calls  # untouched
    await cache.lookup(alice1)
    await cache.lookup(alice2)
    assert fake.calls["userinfo"] == calls + 2  # verified afresh


async def test_evict_by_requester(fake, cache):
    alice = fake.issue_token(sub="sub-alice", eppn="alice@example.edu")
    # No eppn: the requester falls through to email (requester_claims order).
    alice_mail = fake.issue_token(sub="sub-alice-2", eppn=None, email="alice@example.edu")
    bob = fake.issue_token(sub="sub-bob", eppn="bob@example.edu")
    for t in (alice, alice_mail, bob):
        await cache.lookup(t)
    assert cache.evict(requester="alice@example.edu") == 2
    assert cache.stats()["valid"] == 1
    assert cache.evict(requester="nobody@example.edu") == 0


async def test_evict_matches_either_argument_and_needs_one(fake, cache):
    alice = fake.issue_token(sub="sub-alice", eppn="alice@example.edu")
    bob = fake.issue_token(sub="sub-bob", eppn="bob@example.edu")
    carol = fake.issue_token(sub="sub-carol", eppn="carol@example.edu")
    for t in (alice, bob, carol):
        await cache.lookup(t)
    assert cache.evict() == 0
    assert cache.stats()["entries"] == 3
    assert cache.evict(sub="sub-alice", requester="bob@example.edu") == 2
    assert cache.stats()["entries"] == 1


async def test_evict_follows_requester_change_at_revalidation(fake, clock, cache):
    token = fake.issue_token(sub="sub-alice", eppn="old@example.edu")
    await cache.lookup(token)
    fake.tokens[token]["eppn"] = "new@example.edu"
    clock.advance(REVALIDATE)
    await cache.lookup(token)
    assert cache.evict(requester="old@example.edu") == 0
    assert cache.evict(requester="new@example.edu") == 1


async def test_flush_during_a_fetch_is_not_undone_by_it(fake, cache):
    fake.userinfo_delay = 0.01
    token = fake.issue_token()
    pending = asyncio.ensure_future(cache.lookup(token))
    await asyncio.sleep(0)  # the upstream call is now in flight
    cache.flush()
    assert (await pending).state is TokenState.VALID  # the caller still gets its answer
    assert cache.stats()["entries"] == 0
    assert cache._inflight == {}


# --- stats / secrecy --------------------------------------------------------------


async def test_stats_shape(fake, clock, cache):
    assert cache.stats() == {
        "entries": 0, "max_entries": 100, "valid": 0, "stale_unverified": 0,
        "negative": 0, "oldest_fetch_age_seconds": None, "newest_fetch_age_seconds": None,
    }
    old, stale = fake.issue_token(), fake.issue_token()
    await cache.lookup(old)
    clock.advance(20)
    await cache.lookup(stale)
    clock.advance(REVALIDATE - 10)
    new = fake.issue_token()
    await cache.lookup(new)
    await cache.lookup("bogus")
    fake.mode = "error"
    clock.advance(10)
    await cache.lookup(stale)  # due, IdP down -> stale
    stats = cache.stats()
    assert stats == {
        "entries": 4, "max_entries": 100, "valid": 2, "stale_unverified": 1,
        "negative": 1, "oldest_fetch_age_seconds": 80.0, "newest_fetch_age_seconds": 10.0,
    }
    assert all(isinstance(stats[k], int) for k in ("entries", "max_entries", "valid", "negative"))


async def test_no_raw_token_or_identity_leaks(fake, clock, cache, caplog):
    caplog.set_level(logging.DEBUG)
    token = fake.issue_token(sub="sub-secret-alice", eppn="alice@example.edu")
    old = fake.issue_token(nbf=clock() - LIFETIME - 1)
    for t in (token, old, "bogus-token-value"):
        await cache.lookup(t)
    fake.mode = "error"
    clock.advance(REVALIDATE)
    result = await cache.lookup(token)
    assert result.state is TokenState.STALE

    held = repr(vars(cache))
    stats = repr(cache.stats())
    for raw in (token, old, "bogus-token-value"):
        assert raw not in held
        assert raw not in stats
        assert raw not in caplog.text
        assert raw not in repr(result)
        assert hashlib.sha256(raw.encode()).hexdigest() not in stats
    assert hashlib.sha256(token.encode()).hexdigest() in held  # keyed by hash only
    assert "sub-secret-alice" not in stats and "alice@example.edu" not in stats
    assert "alice@example.edu" not in repr(result)  # claims stay out of reprs
    assert repr(TokenResult(TokenState.REJECTED, reason="expired")) == (
        "TokenResult(state=<TokenState.REJECTED: 'rejected'>, reason='expired')"
    )


# --- single-flight hygiene ----------------------------------------------------------


async def test_cancelled_waiter_does_not_break_the_others(fake, cache):
    fake.userinfo_delay = 0.02
    token = fake.issue_token()
    first = asyncio.ensure_future(cache.lookup(token))  # this one starts the upstream call
    await asyncio.sleep(0)
    others = [asyncio.ensure_future(cache.lookup(token)) for _ in range(10)]
    await asyncio.sleep(0)
    first.cancel()
    others[3].cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    results = await asyncio.gather(*others, return_exceptions=True)
    assert isinstance(results[3], asyncio.CancelledError)
    rest = [r for i, r in enumerate(results) if i != 3]
    assert all(r.state is TokenState.VALID for r in rest)
    assert fake.calls["userinfo"] == 1
    assert cache._inflight == {}
    # The answer was cached for later callers too.
    assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 1


async def test_all_waiters_cancelled_still_completes_and_cleans_up(fake, cache):
    fake.userinfo_delay = 0.01
    token = fake.issue_token()
    only = asyncio.ensure_future(cache.lookup(token))
    await asyncio.sleep(0)
    only.cancel()
    with pytest.raises(asyncio.CancelledError):
        await only
    await asyncio.sleep(0.05)  # the shared call finishes on its own
    assert cache._inflight == {}
    assert (await cache.lookup(token)).state is TokenState.VALID
    assert fake.calls["userinfo"] == 1


async def test_inflight_is_cleaned_after_every_outcome(fake, clock, cache):
    token = fake.issue_token()
    await cache.lookup(token)
    await cache.lookup("bogus")
    fake.mode = "timeout"
    await cache.lookup("unknown-during-outage")
    clock.advance(REVALIDATE)
    await cache.lookup(token)
    assert cache._inflight == {}


async def test_unexpected_oidc_failure_fails_closed(fake, cache, monkeypatch):
    async def boom(token):
        raise RuntimeError(f"bug mentioning {token}")

    monkeypatch.setattr(cache._oidc, "userinfo", boom)
    res = await cache.lookup(fake.issue_token())
    assert res.state is TokenState.UNAVAILABLE
    assert cache._inflight == {}
    assert cache.stats()["entries"] == 0
