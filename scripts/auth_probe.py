#!/usr/bin/env python3
"""Run one CILogon device login with the client in auth.yaml and show what
userinfo returns for it, so the group rules and requester claim can be checked
against reality before the policy is enforced.

    uv run python scripts/auth_probe.py deploy/jetstream2/auth.yaml

Prints the login link, waits for approval, then prints the claim NAMES, the
values of the claims the policy uses (iss, aud, nbf, sub, the requester claims,
isMemberOf), which configured groups match, and whether the audience would be
accepted. The access token itself is never printed or stored.
"""

from __future__ import annotations

import asyncio
import sys
import time

import httpx

from app.auth.groups import resolve_groups
from app.auth.oidc import IdpError, OidcClient
from app.auth.principal import derive_requester
from app.core.auth_config import AuthConfigError, load_auth_config


async def main(path: str) -> int:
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
        del token
    if info.status != "ok" or info.claims is None:
        print(f"\nuserinfo: {info.status} ({info.detail})", file=sys.stderr)
        return 1
    c = info.claims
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
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: auth_probe.py <auth.yaml>", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(asyncio.run(main(sys.argv[1])))
