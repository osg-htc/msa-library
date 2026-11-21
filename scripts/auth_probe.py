#!/usr/bin/env python3
"""Run one CILogon device login with the client in auth.yaml and show what
userinfo returns for it, so the group rules and requester claim can be checked
against reality before the policy is enforced.

    uv run python scripts/auth_probe.py deploy/jetstream2/auth.yaml

Prints the login link, waits for approval, then prints the claim NAMES, the
values of the claims the policy uses (iss, aud, nbf, sub, the requester claims,
isMemberOf), which configured groups match, and whether the audience would be
accepted. The access token itself is never printed or stored.

With --similarity-search the same login is then used against a running api:

    uv run python scripts/auth_probe.py deploy/jetstream2/auth.yaml \
        --similarity-search https://<api host>

It sends POST /v2/query with `"similarity_search": true` for random sequences
(so every one is an exact miss and a search really runs) and compares the
answers with what the file's `options.similarity_search` block says this
caller should get: 403 when no option tier admits them, otherwise as many 200s
as the tier's burst and then 429. The file must be the one the api is running.
This spends the caller's real allowance, the route's as well as the option's,
and runs real searches; buckets refill within a minute. Exit status is 0 only
when every answer was the expected one.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time

import httpx

from app.auth.groups import resolve_groups
from app.auth.oidc import IdpError, OidcClient
from app.auth.principal import derive_requester
from app.core.auth_config import AuthConfig, AuthConfigError, Tier, load_auth_config

OPTION = "similarity_search"
ROUTE = "/v2/query"
# Never send more than this many searches, whatever the configured burst.
MAX_SEARCHES = 5
_AMINO = "ACDEFGHIKLMNPQRSTVWY"


def _admitting_tier(tiers: list[Tier], groups: frozenset[str]) -> Tier | None:
    """First tier a bearer-token caller in `groups` satisfies (the same rule
    as app.auth.access.select_tier for a fresh token)."""
    for t in tiers:
        if t.is_anonymous:
            return t
        if "bearer" not in t.credentials:
            continue
        if t.who == "authenticated" or any(g in groups for g in t.group_names):
            return t
    return None


def _expected(cfg: AuthConfig, groups: frozenset[str]) -> tuple[list[int], str, bool]:
    """(expected status of each request to send, why, whether an expected
    refusal comes from the option rather than from the route itself)."""
    statuses, why = _expected_statuses(cfg, groups)
    return statuses, why, "route itself" not in why


def _expected_statuses(cfg: AuthConfig, groups: frozenset[str]) -> tuple[list[int], str]:
    entry = cfg.entry_for(ROUTE, "POST")
    if entry is None:
        return [], f"no `routes:` entry covers POST {ROUTE}"
    if not cfg.enabled:
        return [200], "enabled: false, nothing applies"
    if _admitting_tier(entry.tiers, groups) is None:
        return [403], f"the route itself does not admit this caller (groups {sorted(groups)})"
    option = entry.options.get(OPTION)
    if option is None:
        return [200], f"no `options.{OPTION}` block: the route's policy is the only control"
    if cfg.monitor:
        return [200], "enforcement: monitor, option refusals are only counted"
    tier = _admitting_tier(option.tiers, groups)
    if tier is None:
        return [403], f"no `{OPTION}` tier admits groups {sorted(groups) or 'none'}"
    who = tier.who if isinstance(tier.who, str) else "|".join(tier.who)
    if tier.rate_limit is None:
        return [200], f"option tier `{who}` has no rate limit"
    rl = tier.rate_limit
    burst = rl.burst if rl.burst is not None else rl.per_minute
    if burst >= MAX_SEARCHES:
        return [200], (
            f"option tier `{who}` allows a burst of {burst}; not exhausting it "
            f"(sending 1 search)"
        )
    return [200] * burst + [429], (
        f"option tier `{who}`: {rl.per_minute}/min, burst {burst}, per {rl.key}"
    )


async def _probe_similarity(
    http: httpx.AsyncClient, base_url: str, token: str, cfg: AuthConfig,
    groups: frozenset[str],
) -> bool:
    expected, why, refusal_from_option = _expected(cfg, groups)
    print(f"\n{OPTION} on {base_url.rstrip('/')}{ROUTE}")
    print(f"  expecting: {why}")
    if not expected:
        return False
    ok = True
    for i, want in enumerate(expected, 1):
        sequence = "".join(random.choices(_AMINO, k=60))
        try:
            r = await http.post(
                base_url.rstrip("/") + ROUTE,
                json={"sequence": sequence, OPTION: True},
                headers={"Authorization": f"Bearer {token}", "X-AF3-Auth": "none"},
                timeout=180,
            )
        except httpx.HTTPError as e:
            print(f"  request {i}: failed to reach the api: {type(e).__name__}: {e}")
            return False
        detail = ""
        from_option = True
        if r.status_code >= 400:
            try:
                err = r.json().get("error") or {}
            except ValueError:
                err = {}
            from_option = err.get("option") == OPTION
            detail = f" {err.get('code', '')}".rstrip()
            if "retry-after" in r.headers:
                detail += f", Retry-After {r.headers['retry-after']}"
            detail += f", from the {'option' if from_option else 'route (no `option` in body)'}"
        else:
            try:
                result = r.json()["results"][0]
                detail = f" match_type={result.get('match_type')!r} hits={len(result['hits'])}"
            except (ValueError, KeyError, IndexError, TypeError):
                detail = " (unexpected body)"
        # A refusal only counts when it comes from where the file says it
        # should: the route's own 429 is not the option's limit working.
        good = r.status_code == want and (
            r.status_code < 400 or from_option == refusal_from_option
        )
        ok = ok and good
        print(f"  request {i}: {r.status_code}{detail}  "
              f"[{'ok' if good else f'expected {want}'}]")
        if not good and r.status_code == 429 and not from_option:
            print("  the route's own rate limit was hit first; wait a minute and rerun")
            break
        if not good:
            break
    print(f"  result: {'PASS' if ok else 'FAIL'}")
    return ok


async def main(path: str, similarity_url: str | None = None) -> int:
    try:
        cfg = load_auth_config(path)
    except AuthConfigError as e:
        print(f"INVALID: {e}", file=sys.stderr)
        return 1
    issuer = cfg.issuer
    async with httpx.AsyncClient() as http:
        oidc = OidcClient(issuer, http)
        try:
            grant = await oidc.start_device()
        except IdpError as e:
            print(f"could not start a device login: {e}", file=sys.stderr)
            return 1
        link = grant.verification_uri_complete or (
            f"{grant.verification_uri}?user_code={grant.user_code}"
        )
        print(f"Open this link and approve:\n\n  {link}\n\nWaiting ", end="", flush=True)
        deadline = time.monotonic() + grant.expires_in
        interval = max(1.0, grant.interval)
        token = None
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            poll = await oidc.poll_device(grant.device_code)
            if poll.status == "approved":
                token = poll.access_token
                break
            if poll.status in ("denied", "expired"):
                print(f"\nlogin {poll.status}", file=sys.stderr)
                return 1
            if poll.status == "slow_down":
                interval += 5
            print(".", end="", flush=True)
        if token is None:
            print("\ntimed out", file=sys.stderr)
            return 1
        info = await oidc.userinfo(token)
        if info.status != "ok" or info.claims is None:
            del token
            print(f"\nuserinfo: {info.status} ({info.detail})", file=sys.stderr)
            return 1
        _report_claims(cfg, info.claims)
        probe_ok = True
        if similarity_url:
            probe_ok = await _probe_similarity(
                http, similarity_url, token, cfg, resolve_groups(cfg.groups, info.claims)
            )
        del token
    return 0 if probe_ok else 1


def _report_claims(cfg: AuthConfig, c: dict) -> None:
    issuer = cfg.issuer
    print("\n\nclaim names: " + ", ".join(sorted(c)))
    for name in ["iss", "aud", "nbf", "sub", *issuer.requester_claims]:
        print(f"  {name}: {c.get(name)!r}")
    print("  isMemberOf:")
    members = c.get("isMemberOf")
    for g in members if isinstance(members, list) else [members]:
        print(f"    - {g!r}")
    aud = c.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    print(f"\naudience accepted: {any(a in issuer.audiences for a in auds)}")
    print(f"issuer matches:    {c.get('iss') == issuer.issuer}")
    print(f"requester:         {derive_requester(c, issuer.requester_claims)!r}")
    print(f"groups matched:    {sorted(resolve_groups(cfg.groups, c)) or 'none'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("auth_yaml", help="path to auth.yaml")
    parser.add_argument(
        "--similarity-search", metavar="API_URL",
        help=f"after the login, test {ROUTE}'s {OPTION} option against this api "
             "(e.g. https://<api host>); spends the caller's allowance",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.auth_yaml, args.similarity_search)))
