"""In-memory stand-in for CILogon, served over httpx.MockTransport.

Implements the four endpoints the service uses: OIDC discovery, userinfo (the
token validity oracle), device authorization, and the token endpoint for the
device grant. Access tokens are opaque strings registered with the fake; the
userinfo response mirrors the real one (iss, aud, nbf, sub, eppn, email,
isMemberOf as a list).

    fake = FakeCILogon(clock)
    tok = fake.issue_token(groups=[USERS])
    async with fake.client() as http: ...

`fake.mode` switches every endpoint between "ok", "timeout" (raises
httpx.ConnectTimeout) and "error" (HTTP 503). `fake.calls` counts requests per
endpoint, which is how tests assert "exactly one upstream call".
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import pathlib
from collections import Counter
from typing import Any
from urllib.parse import parse_qs

import httpx
import yaml

ISSUER = "https://cilogon.test"
CLIENT_ID = "cilogon:/client_id/test-client"
CLIENT_SECRET = "test-client-secret"

COU = "CO:COU:Alignment Service User"
USERS = f"{COU}:members:active"
MEMBERS_ALL = f"{COU}:members:all"
ADMINS = f"{COU}:admins"

_EXAMPLE = (
    pathlib.Path(__file__).resolve().parent.parent
    / "deploy" / "jetstream2" / "auth.yaml.example"
)


class FakeClock:
    """Controllable wall clock (seconds since the epoch)."""

    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def base_auth_doc(**top: Any) -> dict:
    """The shipped auth.yaml.example as a dict, pointed at the fake issuer and
    switched to `enabled: true`, `enforcement: enforce`. Keyword arguments
    replace top-level keys; mutate the returned dict for deeper changes."""
    doc = copy.deepcopy(yaml.safe_load(_EXAMPLE.read_text()))
    doc["enabled"] = True
    doc["enforcement"] = "enforce"
    issuer = doc["issuers"]["cilogon"]
    issuer["issuer"] = ISSUER
    issuer["client_id"] = CLIENT_ID
    issuer["client_secret"] = CLIENT_SECRET
    doc["device_flow"]["verification_url_template"] = (
        f"{ISSUER}/device/?user_code={{user_code}}"
    )
    doc.update(top)
    return doc


class FakeCILogon:
    def __init__(self, clock: FakeClock | None = None):
        self.clock = clock or FakeClock()
        self.mode = "ok"  # ok | timeout | error
        self.calls: Counter[str] = Counter()
        self.tokens: dict[str, dict[str, Any]] = {}
        self.userinfo_delay = 0.0  # seconds each userinfo call takes (single-flight tests)
        # Device flow script.
        self.device_outcome = "approve"  # approve | deny | expire | pending
        self.pending_polls = 1  # authorization_pending answers before the outcome
        self.device_interval = 0  # seconds; 0 keeps tests fast
        self.device_expires_in = 600
        self.device_claims: dict[str, Any] = {"groups": [USERS, MEMBERS_ALL]}
        self.device_codes: dict[str, dict[str, Any]] = {}
        self.last_user_code: str | None = None
        self.issued_device_tokens: list[str] = []
        self._seq = itertools.count(1)

    # -- tokens ---------------------------------------------------------------

    def issue_token(
        self,
        groups: list[str] | tuple[str, ...] | None = (USERS, MEMBERS_ALL),
        *,
        sub: str | None = None,
        eppn: str | None = "user@example.edu",
        email: str | None = "user@example.edu",
        aud: str | None = CLIENT_ID,
        iss: str | None = ISSUER,
        nbf: float | None | str = "now",
        **extra: Any,
    ) -> str:
        """Register an opaque access token and return it. Pass `nbf=None` to
        omit the claim, `groups=None` to omit isMemberOf."""
        n = next(self._seq)
        token = f"NB2HI4DTHIXS6Y3JNRXWO33OFZXXEZZPN5QXK5DI-{n:06d}"
        claims: dict[str, Any] = {
            "sub": sub or f"http://cilogon.org/serverE/users/{1000 + n}",
            "idp_name": "Example University",
            "acr": "https://refeds.org/profile/mfa",
            "name": "Test User",
            "jti": f"https://cilogon.org/oauth2/idToken/{n}",
        }
        if iss is not None:
            claims["iss"] = iss
        if aud is not None:
            claims["aud"] = aud
        if eppn is not None:
            claims["eppn"] = eppn
        if email is not None:
            claims["email"] = email
        if groups is not None:
            claims["isMemberOf"] = list(groups)
        if nbf == "now":
            claims["nbf"] = int(self.clock())
        elif nbf is not None:
            claims["nbf"] = int(nbf)  # type: ignore[arg-type]
        claims.update(extra)
        self.tokens[token] = claims
        return token

    def revoke(self, token: str) -> None:
        self.tokens.pop(token, None)

    def set_groups(self, token: str, groups: list[str]) -> None:
        self.tokens[token]["isMemberOf"] = list(groups)

    # -- transport ------------------------------------------------------------

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        endpoint = {
            "/.well-known/openid-configuration": "discovery",
            "/oauth2/userinfo": "userinfo",
            "/oauth2/device_authorization": "device_authorization",
            "/oauth2/token": "token",
        }.get(path)
        if endpoint is None:
            return httpx.Response(404, json={"error": "not_found"})
        self.calls[endpoint] += 1
        if self.mode == "timeout":
            raise httpx.ConnectTimeout("fake cilogon: timeout", request=request)
        if self.mode == "error":
            return httpx.Response(503, text="service unavailable")
        return await getattr(self, f"_{endpoint}")(request)

    async def _discovery(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "issuer": ISSUER,
            "userinfo_endpoint": f"{ISSUER}/oauth2/userinfo",
            "device_authorization_endpoint": f"{ISSUER}/oauth2/device_authorization",
            "token_endpoint": f"{ISSUER}/oauth2/token",
        })

    async def _userinfo(self, request: httpx.Request) -> httpx.Response:
        if self.userinfo_delay:
            await asyncio.sleep(self.userinfo_delay)
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        claims = self.tokens.get(token)
        if claims is None:
            return httpx.Response(
                401, json={"error": "invalid_token", "error_description": "unknown token"}
            )
        return httpx.Response(200, json=claims)

    def _client_ok(self, form: dict[str, list[str]], request: httpx.Request) -> bool:
        if request.headers.get("authorization", "").lower().startswith("basic "):
            import base64

            raw = base64.b64decode(request.headers["authorization"][6:]).decode()
            cid, _, secret = raw.partition(":")
            from urllib.parse import unquote

            return unquote(cid) == CLIENT_ID and unquote(secret) == CLIENT_SECRET
        return (
            form.get("client_id", [""])[0] == CLIENT_ID
            and form.get("client_secret", [""])[0] == CLIENT_SECRET
        )

    async def _device_authorization(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        if not self._client_ok(form, request):
            return httpx.Response(401, json={"error": "invalid_client"})
        n = next(self._seq)
        device_code = f"device-code-{n}"
        user_code = f"ABC-DEF-{n:03d}"
        self.device_codes[device_code] = {"polls": 0, "outcome": self.device_outcome}
        self.last_user_code = user_code
        return httpx.Response(200, json={
            "device_code": device_code,
            "user_code": user_code,
            "verification_uri": f"{ISSUER}/device/",
            "verification_uri_complete": f"{ISSUER}/device/?user_code={user_code}",
            "expires_in": self.device_expires_in,
            "interval": self.device_interval,
        })

    async def _token(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        if not self._client_ok(form, request):
            return httpx.Response(401, json={"error": "invalid_client"})
        state = self.device_codes.get(form.get("device_code", [""])[0])
        if state is None:
            return httpx.Response(400, json={"error": "invalid_grant"})
        state["polls"] += 1
        outcome = state["outcome"]
        if outcome == "pending" or state["polls"] <= self.pending_polls:
            return httpx.Response(400, json={"error": "authorization_pending"})
        if outcome == "deny":
            return httpx.Response(400, json={"error": "access_denied"})
        if outcome == "expire":
            return httpx.Response(400, json={"error": "expired_token"})
        token = self.issue_token(**self.device_claims)
        self.issued_device_tokens.append(token)
        return httpx.Response(200, json={
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": 900,
            "id_token": "eyJhbGciOiJSUzI1NiJ9.ZmFrZS1pZC10b2tlbg.c2ln",
        })
