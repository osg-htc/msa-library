"""Outbound calls to the identity provider (CILogon).

Four endpoints, all found through OIDC discovery: the discovery document
itself, userinfo, device authorization, and the token endpoint for the device
grant.

CILogon access tokens are opaque, so there is nothing to verify locally: the
userinfo endpoint is the only validity oracle. HTTP 200 means the token is live
and the JSON body is its claims. `userinfo()` therefore reports one of three
things and never raises:

    ok           200 with a JSON object
    rejected     the IdP answered and said no (4xx)
    unavailable  we could not get an answer (timeout, connection error, 5xx,
                 a 200 that is not a JSON object, discovery failure)

408 and 429 are counted as `unavailable`, not `rejected`: they say "ask again
later", not "this token is bad", and treating them as a rejection would evict
(and negative-cache) live tokens whenever the IdP throttles us.

Nothing here logs or raises with a token, device_code or client_secret in the
message; reasons are short fixed strings such as `http_401` or `ConnectTimeout`.
Callers go through app/auth/token_cache.py rather than calling userinfo per
request.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from app.core.auth_config import IssuerConfig
from app.core.metrics import record_idp_request

# How long a failed discovery fetch is not retried (callers fail fast).
_DISCOVERY_RETRY_SECONDS = 3.0

log = logging.getLogger("af3cache.auth.oidc")

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
DEFAULT_POLL_INTERVAL = 5.0  # RFC 8628 section 3.2, when the server omits `interval`

# 4xx codes that mean "try again", not "no".
_RETRYABLE_4XX = frozenset({408, 429})

_POLL_ERRORS: dict[str, str] = {
    "authorization_pending": "pending",
    "slow_down": "slow_down",
    "access_denied": "denied",
    "expired_token": "expired",
}


class IdpError(Exception):
    """The identity provider is unreachable or its answer is unusable."""


class IdpRejected(IdpError):
    """The identity provider answered, and refused OUR client (wrong client
    ID or secret, device grant not enabled, scope not allowed). A
    configuration fault on this side, not an outage: retrying will not help.
    `error` is the provider's OAuth error code."""

    def __init__(self, error: str, description: str | None = None):
        super().__init__(f"{error}: {description}" if description else error)
        self.error = error
        self.description = description


@dataclass(frozen=True)
class UserinfoResult:
    status: Literal["ok", "rejected", "unavailable"]
    claims: dict | None = field(default=None, repr=False)
    detail: str | None = None  # short, token-free reason


@dataclass(frozen=True)
class DeviceAuthorization:
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None
    expires_in: float
    interval: float


@dataclass(frozen=True)
class DevicePoll:
    status: Literal["pending", "slow_down", "approved", "denied", "expired", "unavailable"]
    access_token: str | None = field(default=None, repr=False)  # set only when approved


def _is_rejection(status_code: int) -> bool:
    return 400 <= status_code < 500 and status_code not in _RETRYABLE_4XX


def _json_object(resp: httpx.Response) -> dict | None:
    try:
        body = resp.json()
    except ValueError:  # includes JSONDecodeError and UnicodeDecodeError
        return None
    return body if isinstance(body, dict) else None


def _number(value: Any) -> float | None:
    """A finite, non-negative JSON number (bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


class OidcClient:
    def __init__(self, issuer: IssuerConfig, http: httpx.AsyncClient) -> None:
        self._issuer = issuer
        self._http = http
        self._timeout = issuer.token_cache.upstream_timeout_seconds
        self._discovery: dict | None = None
        self._discovery_lock = asyncio.Lock()
        self._discovery_retry_at = 0.0

    # -- plumbing ---------------------------------------------------------------

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response | str:
        """The response, or the exception class name when no response arrived.
        Only the class name is kept: it cannot carry request content."""
        try:
            return await self._http.request(method, url, timeout=self._timeout, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            return type(e).__name__

    async def discovery(self) -> dict:
        """The OIDC discovery document. Fetched on first use and kept after the
        first success; a failure raises IdpError and is retried next call."""
        if self._discovery is not None:
            return self._discovery
        # After a failed fetch, fail fast for a few seconds instead of letting
        # every caller queue on the lock for its own full timeout: during an
        # outage that began before the first success, the Nth concurrent
        # request would otherwise wait N timeouts.
        if time.monotonic() < self._discovery_retry_at:
            raise IdpError("discovery failed recently; not retrying yet")
        async with self._discovery_lock:
            if self._discovery is not None:  # another caller fetched it meanwhile
                return self._discovery
            if time.monotonic() < self._discovery_retry_at:
                raise IdpError("discovery failed recently; not retrying yet")
            self._discovery_retry_at = time.monotonic() + _DISCOVERY_RETRY_SECONDS
            url = self._issuer.issuer.rstrip("/") + "/.well-known/openid-configuration"
            resp = await self._send("GET", url)
            if isinstance(resp, str):
                record_idp_request("discovery", "unavailable")
                raise IdpError(f"discovery failed: {resp}")
            doc = _json_object(resp) if resp.status_code == 200 else None
            if doc is None:
                record_idp_request("discovery", "unavailable")
                raise IdpError(
                    f"discovery failed: http_{resp.status_code}"
                    if resp.status_code != 200 else "discovery failed: not a JSON object"
                )
            record_idp_request("discovery", "ok")
            self._discovery_retry_at = 0.0
            self._discovery = doc
            return doc

    async def _endpoint(self, name: str) -> str:
        url = (await self.discovery()).get(name)
        if not isinstance(url, str) or not url.strip():
            raise IdpError(f"discovery document has no {name}")
        return url

    def _client_form(self) -> dict[str, str]:
        return {
            "client_id": self._issuer.client_id,
            "client_secret": self._issuer.client_secret,
        }

    # -- userinfo ---------------------------------------------------------------

    async def userinfo(self, token: str) -> UserinfoResult:
        """Ask the IdP whether `token` is live. Never raises."""
        try:
            url = await self._endpoint("userinfo_endpoint")
        except IdpError as e:
            return UserinfoResult("unavailable", detail=str(e))
        resp = await self._send("GET", url, headers={"Authorization": f"Bearer {token}"})
        if isinstance(resp, str):
            record_idp_request("userinfo", "unavailable")
            return UserinfoResult("unavailable", detail=resp)
        if resp.status_code == 200:
            claims = _json_object(resp)
            if claims is None:
                record_idp_request("userinfo", "unavailable")
                return UserinfoResult("unavailable", detail="userinfo body is not a JSON object")
            record_idp_request("userinfo", "ok")
            return UserinfoResult("ok", claims=claims)
        detail = f"http_{resp.status_code}"
        if _is_rejection(resp.status_code):
            record_idp_request("userinfo", "rejected")
            return UserinfoResult("rejected", detail=detail)
        record_idp_request("userinfo", "unavailable")
        return UserinfoResult("unavailable", detail=detail)

    # -- device flow --------------------------------------------------------------

    async def start_device(self) -> DeviceAuthorization:
        """Begin a device login (RFC 8628). Raises IdpError on any failure."""
        url = await self._endpoint("device_authorization_endpoint")
        form = {**self._client_form(), "scope": " ".join(self._issuer.device_scopes)}
        resp = await self._send("POST", url, data=form)
        if isinstance(resp, str):
            record_idp_request("device_authorization", "unavailable")
            raise IdpError(f"device authorization failed: {resp}")
        if resp.status_code != 200:
            record_idp_request(
                "device_authorization",
                "rejected" if _is_rejection(resp.status_code) else "unavailable",
            )
            if _is_rejection(resp.status_code):
                body = _json_object(resp) or {}
                error = body.get("error")
                description = body.get("error_description")
                error = error if isinstance(error, str) and error else f"http_{resp.status_code}"
                description = description if isinstance(description, str) else None
                # The provider's own words (e.g. "unauthorized_client: unknown
                # client"). They describe our registration, never a secret.
                log.error(
                    "identity provider refused the device authorization request: "
                    "%s (%s). Check client_id, client_secret, the device grant and "
                    "device_scopes for this client in auth.yaml.",
                    error, description or "no description",
                )
                raise IdpRejected(error, description)
            raise IdpError(f"device authorization failed: http_{resp.status_code}")
        body = _json_object(resp) or {}
        device_code = body.get("device_code")
        user_code = body.get("user_code")
        verification_uri = body.get("verification_uri")
        expires_in = _number(body.get("expires_in"))
        if not (
            isinstance(device_code, str) and device_code
            and isinstance(user_code, str) and user_code
            and isinstance(verification_uri, str) and verification_uri
            and expires_in
        ):
            record_idp_request("device_authorization", "unavailable")
            raise IdpError("device authorization failed: incomplete response")
        complete = body.get("verification_uri_complete")
        interval = _number(body.get("interval"))
        record_idp_request("device_authorization", "ok")
        return DeviceAuthorization(
            device_code=device_code,
            user_code=user_code,
            verification_uri=verification_uri,
            verification_uri_complete=complete if isinstance(complete, str) and complete else None,
            expires_in=expires_in,
            interval=DEFAULT_POLL_INTERVAL if interval is None else interval,
        )

    async def poll_device(self, device_code: str) -> DevicePoll:
        """One poll of the token endpoint for a device login. Never raises.
        Only `access_token` is taken from an approval; any id_token or
        refresh_token in the response is ignored."""
        try:
            url = await self._endpoint("token_endpoint")
        except IdpError:
            return DevicePoll("unavailable")
        form = {**self._client_form(), "grant_type": DEVICE_GRANT, "device_code": device_code}
        resp = await self._send("POST", url, data=form)
        if isinstance(resp, str):
            record_idp_request("token", "unavailable")
            return DevicePoll("unavailable")
        if resp.status_code == 200:
            token = (_json_object(resp) or {}).get("access_token")
            if isinstance(token, str) and token:
                record_idp_request("token", "ok")
                return DevicePoll("approved", access_token=token)
            record_idp_request("token", "unavailable")
            return DevicePoll("unavailable")
        if _is_rejection(resp.status_code):
            error = (_json_object(resp) or {}).get("error")
            status = _POLL_ERRORS.get(error, "denied") if isinstance(error, str) else "denied"
            record_idp_request("token", "ok" if status in ("pending", "slow_down") else "rejected")
            return DevicePoll(status)  # type: ignore[arg-type]
        record_idp_request("token", "unavailable")
        return DevicePoll("unavailable")
