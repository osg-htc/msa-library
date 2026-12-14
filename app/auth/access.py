"""The one app-wide access dependency.

`enforce_access` is attached to the FastAPI app itself, so it runs for every
route. It looks up the route's entry in auth.yaml, works out who is calling,
picks the first tier the caller satisfies, applies that tier's limits, and
leaves the resulting `Principal` on `request.state.principal` for handlers
(`CurrentPrincipal`).

Three modes, all from auth.yaml:

  enabled: false       Exactly the pre-OIDC behaviour: /v1/uploads/* needs an
                       API key, /v1/admin/* the admin key, everything else is
                       open. No token is ever looked up.
  enforcement: monitor The same key gates still hold on uploads/admin, and a
                       CILogon token that satisfies the tier is accepted too.
                       Everything else the policy would refuse or limit is
                       counted and logged, never applied.
  enforcement: enforce The policy applies.

A route entry may also carry `options:`, extra tiers for one opt-in request
feature (e.g. /v2/query's `similarity_search`). Those cannot be decided here:
whether the caller asked for the feature is only known once the body has been
validated. The handler declares `Depends(option_gate("<name>"))` and asks the
resulting `OptionGrant`; see the "route options" section below.

Credential order when a request carries more than one: a CILogon bearer token
is tried first (it carries a verified identity); if it does not get the caller
in and a valid key is also present, the key is tried.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response, Security, status
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.auth.groups import resolve_groups
from app.auth.limits import ConcurrencyLimiter, RateLimiter, ip_key
from app.auth.oidc import OidcClient
from app.auth.principal import (
    ADMIN_KEY,
    ANONYMOUS,
    ANONYMOUS_PRINCIPAL,
    API_KEY,
    BEARER,
    DEVICE,
    Principal,
    derive_requester,
)
from app.auth.token_cache import TokenCache, TokenState
from app.core.access_log import note
from app.core.auth_config import (
    AuthConfig,
    ResolvedEnrollment,
    RouteEntry,
    RouteOption,
    Tier,
)
from app.core.config import Settings, get_settings
from app.core.errors import (
    AppError,
    Forbidden,
    IdpUnavailable,
    RateLimited,
    Unauthenticated,
)
from app.core.metrics import (
    record_access_tier,
    record_auth,
    record_concurrency_reject,
    record_rate_limit,
)

log = logging.getLogger("af3cache.auth")

# OpenAPI security schemes: Swagger /docs gets an "Authorize" button for both.
# auto_error=False: this module produces its own 401s.
_bearer_scheme = HTTPBearer(
    auto_error=False,
    description="CILogon access token (opaque). OSPool jobs read it from "
                "$_CONDOR_CREDS/<service>.use.",
)
_api_key_scheme = APIKeyHeader(
    name="X-API-Key", auto_error=False,
    description="Legacy static key, accepted while a tier lists api_key / admin_key.",
)

# What "today's behaviour" means, by route-template prefix. Used verbatim when
# auth.yaml says `enabled: false`, and as the floor in monitor mode.
LEGACY_GATES: tuple[tuple[str, str], ...] = (
    ("/v1/uploads/", API_KEY),
    ("/v1/in-flight/", API_KEY),
    ("/v1/admin/", ADMIN_KEY),
)

_REMEDY_401 = (
    "Send a current CILogon access token as 'Authorization: Bearer <token>'. "
    "Jobs: re-read the token file in $_CONDOR_CREDS and retry."
)


def legacy_gate(route_path: str) -> str | None:
    for prefix, kind in LEGACY_GATES:
        if route_path.startswith(prefix):
            return kind
    return None


class DeviceFlowRequired(Exception):
    """Raised by `enforce_access` when a token-less request should be offered
    a device login. Caught by PolicyRoute (app/auth/device_route.py), which
    owns the held connection; never reaches a client as-is."""

    def __init__(self, entry: RouteEntry, route_path: str):
        super().__init__("device login required")
        self.entry = entry
        self.route_path = route_path


# What GET /v1/device/{user_code} can say about a device login.
DEVICE_PENDING = "pending"
DEVICE_APPROVED = "approved"
DEVICE_DENIED = "denied"
DEVICE_EXPIRED = "expired"
DEVICE_UNKNOWN = "unknown"


def normalize_user_code(code: str) -> str:
    """A device user code as the registry keys it: surrounding whitespace
    dropped, case folded. Codes are shown to people and typed back, so
    'abc-def' and 'ABC-DEF' are the same code."""
    return code.strip().casefold()


@dataclass
class DeviceFlowState:
    """Held device-login connections: counters (caps in auth.yaml) and, by
    user code, the handle that lets a waiting login be cancelled."""

    pending_total: int = 0
    pending_per_ip: dict[str, int] = field(default_factory=dict)
    # normalised user code -> set once the login has been rejected. An entry
    # exists exactly while a request is waiting on that code.
    _rejections: dict[str, asyncio.Event] = field(default_factory=dict, repr=False)
    # normalised user code -> (state, monotonic time it finished), for logins
    # that are over. Kept for a while so GET /v1/device/{user_code} can say
    # how a code ended instead of "unknown"; oldest first.
    _finished: dict[str, tuple[str, float]] = field(default_factory=dict, repr=False)

    # How a finished login is reported. `outcome` is what the held connection
    # recorded (device_route._stream). A code nobody is waiting on any more
    # cannot usefully be approved, so a timeout and a vanished client are
    # reported like a lapsed code.
    _STATE_OF_OUTCOME = {
        "approved": DEVICE_APPROVED,
        "denied": DEVICE_DENIED,
        "rejected": DEVICE_DENIED,
        "expired": DEVICE_EXPIRED,
        "timeout": DEVICE_EXPIRED,
        "disconnected": DEVICE_EXPIRED,
    }
    _MAX_FINISHED = 10_000

    def register(self, user_code: str) -> asyncio.Event:
        """Start tracking a waiting login. Returns the event its wait loop
        watches; `reject()` sets it."""
        key = normalize_user_code(user_code)
        event = asyncio.Event()
        self._rejections[key] = event
        self._finished.pop(key, None)
        return event

    def finish(self, user_code: str, event: asyncio.Event, outcome: str, now: float) -> None:
        """The login is over: stop tracking it as waiting and remember how it
        ended. `now` is the runtime's monotonic clock."""
        key = normalize_user_code(user_code)
        if self._rejections.get(key) is not event:
            return
        del self._rejections[key]
        self._finished[key] = (self._STATE_OF_OUTCOME.get(outcome, DEVICE_DENIED), now)
        while len(self._finished) > self._MAX_FINISHED:
            del self._finished[next(iter(self._finished))]

    def status(self, user_code: str, now: float, retention: float) -> str:
        """pending | approved | denied | expired | unknown, and nothing else:
        no client, no user, no times."""
        key = normalize_user_code(user_code)
        event = self._rejections.get(key)
        if event is not None:
            # Rejected, but its connection has not wound up yet: already denied.
            return DEVICE_DENIED if event.is_set() else DEVICE_PENDING
        # Entries are in finishing order, so the expired ones are at the front.
        for old in list(self._finished):
            if now - self._finished[old][1] < retention:
                break
            del self._finished[old]
        done = self._finished.get(key)
        return done[0] if done is not None else DEVICE_UNKNOWN

    def reject(self, user_code: str) -> bool:
        """Cancel the waiting login with this code, if there is one. All this
        can ever do is end a wait: it grants nothing and returns only whether
        something was waiting (for the server's own log, never for a caller)."""
        event = self._rejections.get(normalize_user_code(user_code))
        if event is None:
            return False
        event.set()
        return True

    def add(self, ip: str) -> None:
        self.pending_total += 1
        self.pending_per_ip[ip] = self.pending_per_ip.get(ip, 0) + 1

    def remove(self, ip: str) -> None:
        self.pending_total = max(0, self.pending_total - 1)
        n = self.pending_per_ip.get(ip, 0) - 1
        if n > 0:
            self.pending_per_ip[ip] = n
        else:
            self.pending_per_ip.pop(ip, None)


class AuthRuntime:
    """Process-singleton holding the loaded policy and all in-memory auth
    state (token cache, limiters, pending device logins). Lives on
    `app.state.auth`; one uvicorn process, so plain in-memory state is right
    (same assumption as app/core/metrics.py). Everything resets on restart."""

    def __init__(
        self,
        config: AuthConfig,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        self.config = config
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient()
        self.oidc = OidcClient(config.issuer, self.http)
        self.tokens = TokenCache(config.issuer, self.oidc, clock=clock)
        self.rate = RateLimiter(clock=monotonic)
        self.concurrency = ConcurrencyLimiter()
        self.device = DeviceFlowState()
        self.device_starts = RateLimiter(clock=monotonic)
        self.device_rejects = RateLimiter(clock=monotonic)
        self.device_status_checks = RateLimiter(clock=monotonic)
        self.monotonic = monotonic
        self.sleep = sleep
        self.bound: dict[tuple[str, str], RouteEntry] = {}

    def bind(self, app: FastAPI) -> None:
        """Resolve every API route to its auth.yaml entry. Raises
        AuthConfigError for an uncovered route, a dead entry, or an
        `options:` name no route under its entry gates."""
        self.bound = self.config.bind_routes(_api_routes(app), _declared_options(app))

    def entry_for(self, request: Request) -> tuple[RouteEntry | None, str]:
        route = request.scope.get("route")
        path = getattr(route, "path", None) or ""
        return self.bound.get((path, request.method.upper())), path

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()


def _api_routes(app: FastAPI) -> Iterable[tuple[str, set[str]]]:
    # Only APIRoutes: FastAPI's own /docs, /redoc and /openapi.json are plain
    # Starlette routes, carry no data, and are not subject to the policy.
    return [(r.path, set(r.methods or ())) for r in app.routes if isinstance(r, APIRoute)]


def _declared_options(app: FastAPI) -> dict[str, set[str]]:
    """Route template -> option names its handler gates, read off each
    route's dependency tree (every `Depends(option_gate(...))`)."""

    def walk(dependant: Any) -> Iterator[str]:
        for dep in dependant.dependencies:
            if isinstance(dep.call, OptionGate):
                yield dep.call.name
            yield from walk(dep)

    out: dict[str, set[str]] = {}
    for r in app.routes:
        if isinstance(r, APIRoute):
            names = set(walk(r.dependant))
            if names:
                out.setdefault(r.path, set()).update(names)
    return out


def get_auth_runtime(request: Request) -> AuthRuntime:
    return request.app.state.auth


# --- credentials ----------------------------------------------------------------


def _fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _key_kinds(candidate: str, settings: Settings) -> frozenset[str]:
    """Which static keys the candidate equals. Constant-time over the whole
    set (no early exit). The admin key may also be a job key (ADMIN_API_KEY
    unset falls back to one), so this is a set."""
    kinds: set[str] = set()
    # Compared as bytes: compare_digest refuses non-ASCII str, and a header
    # value is caller-controlled.
    cand = candidate.encode("utf-8", "surrogatepass")
    for key in settings.api_key_set:
        if hmac.compare_digest(cand, key.encode()):
            kinds.add(API_KEY)
    if hmac.compare_digest(cand, settings.admin_key.encode()):
        kinds.add(ADMIN_KEY)
    return frozenset(kinds)


def _key_principal(kinds: frozenset[str], key: str, wanted: str | None = None) -> Principal:
    method = wanted if wanted in kinds else (ADMIN_KEY if ADMIN_KEY in kinds else API_KEY)
    return Principal(method=method, key_fingerprint=_fingerprint(key))


def _note_principal(request: Request, principal: Principal) -> None:
    """Who the caller is, for the access log line. Called as soon as an
    identity is established, so a 403 or 429 line names the caller too."""
    note(
        request,
        auth=principal.method,
        who=principal.requester,
        sub=principal.sub,
        groups=principal.groups or None,
        tier=principal.tier,
        stale=principal.stale or None,
        key=principal.key_fingerprint,
    )


def _oidc_principal(
    config: AuthConfig, method: str, claims: dict, *, stale: bool = False
) -> Principal:
    return Principal(
        method=method,
        issuer=claims.get("iss") if isinstance(claims.get("iss"), str) else config.issuer.issuer,
        sub=claims.get("sub"),
        claims=claims,
        groups=resolve_groups(config.groups, claims),
        requester=derive_requester(claims, config.issuer.requester_claims),
        stale=stale,
    )


# --- tier selection -------------------------------------------------------------


def _tier_admits(tier: Tier, principal: Principal, kinds: frozenset[str]) -> bool:
    """Does this (non-anonymous) tier admit the caller, ignoring staleness?"""
    if principal.method in (API_KEY, ADMIN_KEY):
        # Keys carry no claims: a key satisfies any tier that lists its type.
        return any(k in tier.credentials for k in kinds)
    if principal.method not in tier.credentials:
        return False
    if tier.who == "authenticated":
        return True
    return any(g in principal.groups for g in tier.group_names)


@dataclass(frozen=True)
class _Selection:
    tier: int | None  # index, or None if no tier admits the caller
    stale_blocked: bool = False  # a tier would admit, but refuses stale claims


def select_tier(
    entry: RouteEntry | RouteOption, principal: Principal, kinds: frozenset[str]
) -> _Selection:
    stale_blocked = False
    for i, tier in enumerate(entry.tiers):
        if tier.is_anonymous:
            # Matches every caller. If a membership tier above was only
            # blocked by stale claims, that is an outage, not "not a member".
            return _Selection(None if stale_blocked else i, stale_blocked)
        if not _tier_admits(tier, principal, kinds):
            continue
        if principal.stale and tier.stale_claims != "allow":
            stale_blocked = True
            continue
        return _Selection(i)
    return _Selection(None, stale_blocked)


# --- outcomes -------------------------------------------------------------------


def _unauthenticated(message: str) -> Unauthenticated:
    return Unauthenticated(
        message,
        extra={"remedy": _REMEDY_401},
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


def _idp_unavailable() -> IdpUnavailable:
    return IdpUnavailable(
        "The identity provider is unreachable, so the token could not be "
        "verified. This is not a problem with the token; retry shortly.",
        headers={"Retry-After": "30"},
    )


def _forbidden(
    config: AuthConfig, entry: RouteEntry, principal: Principal, route_path: str
) -> Forbidden:
    flow = config.forbidden_enrollment(entry, principal.groups, route_path)
    extra: dict[str, Any] = {}
    message = "Authenticated, but not authorized for this route."
    if flow is not None:
        extra["enrollment"] = flow.as_dict()
        message = f"{message} {flow.message} {flow.url}"
    return Forbidden(message, extra=extra)


@dataclass
class _Decision:
    principal: Principal
    kinds: frozenset[str] = frozenset()


async def _decide(
    request: Request,
    runtime: AuthRuntime,
    entry: RouteEntry,
    route_path: str,
    token: str | None,
    api_key: str | None,
    settings: Settings,
) -> _Decision:
    """The enforce-mode decision. Returns the admitted principal (tier set) or
    raises Unauthenticated / Forbidden / IdpUnavailable / DeviceFlowRequired.
    Limits are applied by the caller."""
    config = runtime.config
    anon = entry.anonymous_tier

    def as_anonymous(p: Principal = ANONYMOUS_PRINCIPAL) -> _Decision:
        return _Decision(_with(p, tier=anon))

    # A completed device login (set by PolicyRoute for the re-invocation).
    device_claims = getattr(request.state, "device_claims", None)
    if device_claims is not None:
        principal = _oidc_principal(config, DEVICE, device_claims)
        _note_principal(request, principal)
        sel = select_tier(entry, principal, frozenset())
        if sel.tier is None:
            record_auth(DEVICE, "forbidden")
            raise _forbidden(config, entry, principal, route_path)
        record_auth(DEVICE, "ok")
        return _Decision(_with(principal, tier=sel.tier))

    # Static keys: X-API-Key, or (as before) a key sent as a bearer value.
    # A bearer value that IS one of our keys is always treated as that key
    # and never looked up: a lookup would send the key to the identity
    # provider.
    key = api_key
    kinds: frozenset[str] = frozenset()
    if key:
        kinds = _key_kinds(key, settings)
    if token:
        token_kinds = _key_kinds(token, settings)
        if token_kinds:
            if not kinds:
                key = token
            kinds, token = kinds | token_kinds, None

    pending_error: AppError | None = None
    if token:
        result = await runtime.tokens.lookup(token)
        note(request, token_cache=result.cache)
        if result.state in (TokenState.VALID, TokenState.STALE):
            principal = _oidc_principal(
                config, BEARER, dict(result.claims or {}),
                stale=result.state is TokenState.STALE,
            )
            _note_principal(request, principal)
            sel = select_tier(entry, principal, frozenset())
            if sel.tier is not None:
                record_auth(BEARER, "ok")
                return _Decision(_with(principal, tier=sel.tier))
            if sel.stale_blocked:
                record_auth(BEARER, "idp_unavailable")
                pending_error = _on_idp_unavailable(entry)
                if pending_error is None and not kinds:
                    return as_anonymous(principal)
            else:
                record_auth(BEARER, "forbidden")
                log.info(
                    "auth: forbidden route=%s sub=%s requester=%s groups=%s",
                    route_path, principal.sub, principal.requester,
                    ",".join(sorted(principal.groups)) or "-",
                )
                pending_error = _forbidden(config, entry, principal, route_path)
        elif result.state is TokenState.UNAVAILABLE:
            record_auth(BEARER, "idp_unavailable")
            pending_error = _on_idp_unavailable(entry)
            if pending_error is None and not kinds:
                return as_anonymous()
        else:
            record_auth(BEARER, "rejected")
            note(request, reason=result.reason or "rejected")
            pending_error = _unauthenticated(
                f"The access token was not accepted ({result.reason or 'rejected'})."
            )

    if key:
        if kinds:
            principal = _key_principal(kinds, key)
            sel = select_tier(entry, principal, kinds)
            if sel.tier is not None and not entry.tiers[sel.tier].is_anonymous:
                wanted = next(
                    (k for k in entry.tiers[sel.tier].credentials if k in kinds), None
                )
                record_auth(wanted or principal.method, "ok")
                return _Decision(
                    _with(_key_principal(kinds, key, wanted), tier=sel.tier), kinds
                )
            if pending_error is None:
                record_auth(principal.method, "forbidden")
                if sel.tier is not None:
                    # Valid key, route does not accept keys, but has an
                    # anonymous tier: serve as anonymous.
                    return as_anonymous()
                pending_error = Forbidden(
                    "This route does not accept this API key; "
                    "authenticate with a CILogon token instead."
                )
        elif pending_error is None:
            record_auth(API_KEY, "rejected")
            log.warning(
                "auth: rejected route=%s credential matched no configured key "
                "(sha256=%s… len=%d)", route_path, _fingerprint(key), len(key),
            )
            note(request, reason="invalid_api_key", key=_fingerprint(key))
            pending_error = Unauthenticated(
                "invalid API key",
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )

    if pending_error is not None:
        raise pending_error

    # An Authorization header that carries no usable bearer token (empty
    # value, another scheme) is a broken credential, not "no credential": a
    # job whose token file is empty must get a 401 it can act on, not a held
    # login prompt or a quiet downgrade to anonymous.
    if not token and not key and request.headers.get("authorization") is not None:
        record_auth(BEARER, "rejected")
        note(request, auth=BEARER, reason="empty_authorization")
        raise _unauthenticated(
            "The Authorization header carries no bearer token "
            "(expected 'Authorization: Bearer <token>')."
        )

    # No credential at all.
    mode = _auth_override(request)
    wants_device = mode == "device" and entry.accepts(DEVICE)
    if wants_device or (entry.on_no_credential == "device_flow" and mode != "none"):
        raise DeviceFlowRequired(entry, route_path)
    if entry.on_no_credential == "anonymous" and anon is not None:
        return as_anonymous()
    record_auth("none", "rejected")
    note(request, reason="no_credential")
    raise Unauthenticated(
        "Authentication required.",
        extra={"remedy": _REMEDY_401},
        headers={"WWW-Authenticate": "Bearer"},
    )


def _on_idp_unavailable(entry: RouteEntry) -> AppError | None:
    """The route's configured answer when a token cannot be verified. None
    means "serve through the anonymous tier"."""
    if entry.on_idp_unavailable == "anonymous":
        return None
    if entry.on_idp_unavailable == "401":
        return _unauthenticated(
            "The access token could not be verified (identity provider unreachable)."
        )
    return _idp_unavailable()


def _auth_override(request: Request) -> str | None:
    """Per-request `?auth=device|none` (or header X-AF3-Auth)."""
    v = request.query_params.get("auth") or request.headers.get("x-af3-auth")
    v = (v or "").strip().lower()
    return v if v in ("device", "none") else None


def _with(p: Principal, **changes: Any) -> Principal:
    from dataclasses import replace

    return replace(p, **changes)


# --- limits ---------------------------------------------------------------------


def _limit_key(scope: str, tier_index: int, kind: str, principal: Principal,
               request: Request) -> str:
    """`scope` is the entry's path pattern, or "<pattern>#<option>" for an
    option's own buckets."""
    who = (
        principal.identity if kind == "identity" else None
    ) or ip_key(request.client.host if request.client else None)
    return f"{scope}|{tier_index}|{who}"


def _notice(hint: ResolvedEnrollment | None) -> dict[str, str] | None:
    return None if hint is None else {"message": hint.message, "url": hint.url}


def _apply_limits(
    request: Request,
    response: Response,
    runtime: AuthRuntime,
    entry: RouteEntry,
    route_path: str,
    principal: Principal,
    *,
    monitor: bool,
) -> str | None:
    """Rate limit, then concurrency cap. Returns the concurrency key that was
    acquired (the caller releases it), or None. In monitor mode nothing is
    refused; what would have been is counted."""
    assert principal.tier is not None
    tier = entry.tiers[principal.tier]
    hint = runtime.config.anonymous_hint(entry, route_path) if tier.is_anonymous else None

    if tier.rate_limit is not None:
        rl = tier.rate_limit
        d = runtime.rate.check(
            _limit_key(entry.match.path, principal.tier, rl.key, principal, request),
            rl.per_minute, rl.burst,
        )
        if d.allowed:
            record_rate_limit(route_path, principal.tier, "allowed")
            if not monitor:
                response.headers["X-RateLimit-Remaining"] = str(d.remaining)
        elif monitor:
            record_rate_limit(route_path, principal.tier, "would_limit")
        else:
            record_rate_limit(route_path, principal.tier, "limited")
            note(request, result="rate_limited", reason="rate")
            retry = max(1, math.ceil(d.retry_after))
            extra: dict[str, Any] = {"retry_after": retry}
            message = f"Rate limit reached; retry in {retry} s."
            if hint is not None:
                extra["notice"] = _notice(hint)
                message = f"Anonymous rate limit reached; retry in {retry} s."
            raise RateLimited(message, extra=extra, headers={"Retry-After": str(retry)})

    if hint is not None and not monitor:
        # Non-blocking pointer for anonymous-tier answers: headers here, and
        # the same object as `notice` in the JSON body (see access_notice).
        # Set BEFORE the concurrency slot is taken, so nothing that can fail
        # sits between acquiring the slot and handing it to the caller.
        response.headers["X-Access-Hint"] = hint.message
        response.headers["X-Access-Hint-Url"] = hint.url
        request.state.access_notice = _notice(hint)

    held: str | None = None
    if tier.concurrency is not None:
        c = tier.concurrency
        key = _limit_key(entry.match.path, principal.tier, c.key, principal, request)
        if runtime.concurrency.acquire(key, c.max_in_flight):
            held = key
        else:
            record_concurrency_reject(route_path, principal.tier)
            if not monitor:
                note(request, result="rate_limited", reason="concurrency")
                raise RateLimited(
                    f"Too many requests in flight (limit {c.max_in_flight}); retry shortly.",
                    extra={"retry_after": 1},
                    headers={"Retry-After": "1"},
                )

    return held


# --- legacy (enabled: false, and the monitor-mode floor) --------------------------


def _legacy_candidate(token: str | None, api_key: str | None) -> str | None:
    return api_key or token


def _legacy_check(
    gate: str, candidate: str | None, settings: Settings, request: Request | None = None
) -> Principal:
    """The pre-OIDC key gates, with their original 401 bodies. `request` is
    only for the access log line."""
    try:
        return _legacy_gate(gate, candidate, settings)
    except HTTPException:
        if request is not None:
            note(
                request, result="unauthenticated",
                reason="invalid_key" if candidate else "no_credential",
                key=_fingerprint(candidate) if candidate else None,
            )
        raise


def _legacy_gate(gate: str, candidate: str | None, settings: Settings) -> Principal:
    if gate == ADMIN_KEY:
        if not candidate or ADMIN_KEY not in _key_kinds(candidate, settings):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or missing admin key"
            )
        return Principal(method=ADMIN_KEY, key_fingerprint=_fingerprint(candidate))
    if not candidate:
        log.warning("upload rejected: no credential presented")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="missing upload credential"
        )
    if API_KEY not in _key_kinds(candidate, settings):
        # Fingerprint, never the key: enough to tell "same wrong value every
        # time" from garbage, and to compare against what the job holds.
        log.warning(
            "upload rejected: credential matched no configured key (sha256=%s… len=%d)",
            _fingerprint(candidate), len(candidate),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or missing API key"
        )
    return Principal(method=API_KEY, key_fingerprint=_fingerprint(candidate))


# --- the dependency -------------------------------------------------------------


async def enforce_access(
    request: Request,
    response: Response,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_scheme)] = None,
    x_api_key: Annotated[str | None, Security(_api_key_scheme)] = None,
    settings: Annotated[Settings, Depends(get_settings)] = None,  # type: ignore[assignment]
) -> AsyncIterator[None]:
    runtime: AuthRuntime = request.app.state.auth
    config = runtime.config
    entry, route_path = runtime.entry_for(request)
    token = bearer.credentials.strip() if bearer and bearer.credentials else None
    api_key = x_api_key.strip() if x_api_key else None

    if entry is None:
        # Every APIRoute is bound at startup, so this is a route registered
        # afterwards. Fail closed.
        log.error("auth: no policy bound for %s %s", request.method, route_path)
        note(request, result="forbidden", reason="no_policy")
        raise Forbidden("This route has no access policy.")

    gate = legacy_gate(route_path)

    if entry.public and (config.enabled and not (config.monitor and gate)):
        request.state.principal = ANONYMOUS_PRINCIPAL
        note(request, auth="public", result="ok")
        yield
        return

    # What the caller presented; replaced by what admitted them on success.
    presented = (
        DEVICE if getattr(request.state, "device_claims", None) is not None
        else BEARER if token else API_KEY if api_key else "none"
    )
    note(request, auth=presented, result=None, reason=None)

    if not config.enabled:
        principal = (
            _legacy_check(gate, _legacy_candidate(token, api_key), settings, request)
            if gate else ANONYMOUS_PRINCIPAL
        )
        request.state.principal = principal
        _note_principal(request, principal)
        note(request, result="ok")
        yield
        return

    monitor = config.monitor
    explicit_device = _auth_override(request) == "device"
    try:
        if entry.public:  # only reachable in monitor mode on a key-gated path
            raise Unauthenticated("Authentication required.")
        decision = await _decide(
            request, runtime, entry, route_path, token, api_key, settings
        )
        principal = decision.principal
        request.state.auth_kinds = decision.kinds
        if monitor and gate and (
            principal.tier is None or entry.tiers[principal.tier].is_anonymous
        ):
            # The monitor floor is today's key gate, whatever the file says:
            # an anonymous tier on a key-gated path opens nothing here.
            principal = _legacy_check(
                gate, _legacy_candidate(token, api_key), settings, request
            )
    except DeviceFlowRequired:
        if not monitor or explicit_device:
            note(request, result="device_flow")
            raise
        record_auth("none", "would_reject")
        if gate:
            # Today's behaviour for a token-less call to a gated route.
            _legacy_check(gate, None, settings, request)
        would_reject = "device_flow"
        principal = ANONYMOUS_PRINCIPAL
    except AppError as e:
        if not monitor:
            note(request, result=e.code)
            raise
        would_reject = e.code
        if gate:
            # Monitor never opens a key-gated route, and never closes one to
            # a key that works today: the caller needs a token that satisfied
            # the tier (it did not) or the legacy key.
            try:
                principal = _legacy_check(
                    gate, _legacy_candidate(token, api_key), settings
                )
            except HTTPException:
                note(request, result=e.code)
                raise e from None
            record_auth(principal.method, "would_reject")
            request.state.principal = principal
            _note_principal(request, principal)
            note(request, result="would_reject", reason=e.code)
            yield
            return
        record_auth(BEARER if token else (API_KEY if api_key else "none"), "would_reject")
        log.info("auth(monitor): would refuse route=%s code=%s", route_path, e.code)
        principal = ANONYMOUS_PRINCIPAL
    else:
        would_reject = None

    if would_reject is None:
        _note_principal(request, principal)
        note(request, result="ok", reason=None)
    else:
        # Monitor let through a caller the policy would have refused. Keep
        # whatever identity was noted; say what enforce would have answered.
        note(request, result="would_reject", reason=would_reject)

    held: str | None = None
    if principal.tier is not None:
        held = _apply_limits(
            request, response, runtime, entry, route_path, principal, monitor=monitor
        )
        record_access_tier(route_path, principal.tier)
    request.state.principal = principal
    try:
        yield
    finally:
        if held is not None:
            runtime.concurrency.release(held)


def current_principal(request: Request) -> Principal:
    """The caller, as decided by `enforce_access` for this request."""
    return getattr(request.state, "principal", ANONYMOUS_PRINCIPAL)


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


def access_notice(request: Request) -> dict[str, str] | None:
    """`{message, url}` when this answer is served through an anonymous tier
    that has an `anonymous_hint`; else None. Query routes put it in the body."""
    return getattr(request.state, "access_notice", None)


AccessNotice = Annotated[dict[str, str] | None, Depends(access_notice)]


# --- route options ----------------------------------------------------------------


class OptionGate:
    """Dependency that hands a handler the `OptionGrant` for one named option.
    Its presence in a route's signature is also the declaration that the route
    supports the option: `AuthRuntime.bind` refuses an auth.yaml `options:`
    name no route under that entry gates."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __call__(self, request: Request) -> OptionGrant:
        return OptionGrant(request, self.name)


def option_gate(name: str) -> OptionGate:
    """`grant: OptionGrant = Depends(option_gate("similarity_search"))`"""
    return OptionGate(name)


class OptionGrant:
    """Per-request access to one option of the route (auth.yaml
    `routes[].options.<name>`), on top of what `enforce_access` already
    decided for the route itself.

        grant.authorize()     as soon as the caller is known to want the
                              option: 403 unless one of the option's tiers
                              admits them. Charges nothing.
        with grant.use(): ... around the work the option stands for: the
                              admitting tier's rate limit (429) and
                              concurrency cap (429), held for the block.

    Nothing applies, and nothing is counted, when auth.yaml is disabled or
    the entry has no block for the option: the route's own policy is then
    the only control. In monitor mode refusals are counted and logged,
    never applied."""

    def __init__(self, request: Request, name: str) -> None:
        self._request = request
        self.name = name
        self._checked = False
        self._tier: int | None = None

    @property
    def _context(self) -> tuple[AuthRuntime, RouteEntry | None, str]:
        runtime: AuthRuntime = self._request.app.state.auth
        entry, route_path = runtime.entry_for(self._request)
        return runtime, entry, route_path

    def authorize(self) -> None:
        if self._checked:
            return
        self._checked = True
        runtime, entry, route_path = self._context
        config = runtime.config
        if not config.enabled or entry is None or self.name not in entry.options:
            return
        option = entry.options[self.name]
        label = f"{route_path}#{self.name}"
        principal = current_principal(self._request)
        kinds: frozenset[str] = getattr(self._request.state, "auth_kinds", frozenset())
        if not kinds and principal.method in (API_KEY, ADMIN_KEY):
            kinds = frozenset({principal.method})

        sel = select_tier(option, principal, kinds)
        if sel.tier is not None:
            self._tier = sel.tier
            record_access_tier(label, sel.tier)
            note(self._request, option=f"{self.name}:{sel.tier}")
            return

        record_access_tier(label, None)
        error: AppError
        if sel.stale_blocked:
            # A tier would admit, but refuses claims that could not be
            # revalidated: an outage, not "not authorized".
            error = _idp_unavailable()
        else:
            flow = config.option_forbidden_enrollment(
                entry, self.name, principal.groups, route_path
            )
            extra: dict[str, Any] = {"option": self.name}
            message = f"Not authorized to use '{self.name}' on this route."
            if flow is not None:
                extra["enrollment"] = flow.as_dict()
                message = f"{message} {flow.message} {flow.url}"
            error = Forbidden(message, extra=extra)
        if config.monitor:
            record_auth(principal.method, "would_reject")
            note(self._request, option=f"{self.name}:would_deny")
            log.info(
                "auth(monitor): would refuse route=%s option=%s code=%s",
                route_path, self.name, error.code,
            )
            return
        note(
            self._request, result=error.code,
            option=f"{self.name}:{'idp_unavailable' if sel.stale_blocked else 'denied'}",
        )
        log.info(
            "auth: option refused route=%s option=%s code=%s sub=%s requester=%s groups=%s",
            route_path, self.name, error.code, principal.sub, principal.requester,
            ",".join(sorted(principal.groups)) or "-",
        )
        raise error

    @contextmanager
    def use(self) -> Iterator[None]:
        self.authorize()
        held: str | None = None
        if self._tier is not None:
            held = self._charge(self._tier)
        try:
            yield
        finally:
            if held is not None:
                self._context[0].concurrency.release(held)

    def _charge(self, tier_index: int) -> str | None:
        """Rate limit, then concurrency cap, in the option's own buckets.
        Returns the concurrency key acquired, or None."""
        runtime, entry, route_path = self._context
        assert entry is not None
        tier = entry.options[self.name].tiers[tier_index]
        monitor = runtime.config.monitor
        principal = current_principal(self._request)
        label = f"{route_path}#{self.name}"
        scope = f"{entry.match.path}#{self.name}"

        if tier.rate_limit is not None:
            rl = tier.rate_limit
            d = runtime.rate.check(
                _limit_key(scope, tier_index, rl.key, principal, self._request),
                rl.per_minute, rl.burst,
            )
            if d.allowed:
                record_rate_limit(label, tier_index, "allowed")
            elif monitor:
                record_rate_limit(label, tier_index, "would_limit")
            else:
                record_rate_limit(label, tier_index, "limited")
                note(
                    self._request, result="rate_limited", reason="rate",
                    option=f"{self.name}:limited",
                )
                retry = max(1, math.ceil(d.retry_after))
                raise RateLimited(
                    f"Rate limit for '{self.name}' reached; retry in {retry} s.",
                    extra={"retry_after": retry, "option": self.name},
                    headers={"Retry-After": str(retry)},
                )

        if tier.concurrency is not None:
            c = tier.concurrency
            key = _limit_key(scope, tier_index, c.key, principal, self._request)
            if runtime.concurrency.acquire(key, c.max_in_flight):
                return key
            record_concurrency_reject(label, tier_index)
            if not monitor:
                note(
                    self._request, result="rate_limited", reason="concurrency",
                    option=f"{self.name}:limited",
                )
                raise RateLimited(
                    f"Too many '{self.name}' requests in flight "
                    f"(limit {c.max_in_flight}); retry shortly.",
                    extra={"retry_after": 1, "option": self.name},
                    headers={"Retry-After": "1"},
                )
        return None


# Any route under the admin prefix: its auth.yaml entry is what "admin" means.
_ADMIN_PROBE = ("/v1/admin/config", "GET")


# The route whose policy decides "may upload".
_UPLOAD_PROBE = ("/v1/uploads/request", "POST")


def would_admit(principal: Principal, config: AuthConfig, path: str, method: str) -> bool:
    """Would the policy admit this token caller to the route at `path`
    through a membership tier (not an anonymous one)? The same tier selection
    `enforce_access` runs for a real request to that route, stale-claims rule
    included, so the answer cannot drift from what the route would do."""
    if not principal.is_oidc:
        return False
    entry = config.entry_for(path, method)
    if entry is None or entry.public:
        return False
    selected = select_tier(entry, principal, frozenset())
    return selected.tier is not None and not entry.tiers[selected.tier].is_anonymous


def is_admin_caller(principal: Principal, config: AuthConfig) -> bool:
    """Would this caller be admitted to the admin routes? True for the admin
    key, and for a token whose groups satisfy a tier of the /v1/admin/**
    entry. There is no separate admin flag: the policy file is the single
    definition."""
    if principal.method == ADMIN_KEY:
        return True
    return would_admit(principal, config, *_ADMIN_PROBE)


def may_upload(principal: Principal, config: AuthConfig) -> bool:
    """Would a POST /v1/uploads/request from this token caller be admitted?"""
    return would_admit(principal, config, *_UPLOAD_PROBE)


def upload_enrollment(principal: Principal, config: AuthConfig) -> dict[str, str] | None:
    """The enrollment flow (`{url, message}`) a refused upload would point
    this caller at: the `enrollment` a 403 from POST /v1/uploads/request
    carries, chosen by that route's `on_forbidden` rules from the caller's
    groups. None when the policy names no flow."""
    path, method = _UPLOAD_PROBE
    entry = config.entry_for(path, method)
    if entry is None or entry.public:
        return None
    flow = config.forbidden_enrollment(entry, principal.groups, path)
    return flow.as_dict() if flow is not None else None


def may_use_option(
    principal: Principal, config: AuthConfig, path: str, method: str, option: str
) -> bool:
    """Would the policy let this token caller use the request option `option`
    on the route at `path`? The route must admit the caller, and so must the
    option's own tiers when the policy gives it any (no `options:` block
    means the option is open to everyone the route admits). Same tier
    selection as OptionGrant.authorize."""
    if not would_admit(principal, config, path, method):
        return False
    entry = config.entry_for(path, method)
    block = entry.options.get(option) if entry is not None else None
    if block is None:
        return True
    return select_tier(block, principal, frozenset()).tier is not None


def verified_upload_identity(
    principal: Principal, config: AuthConfig
) -> tuple[str | None, str | None]:
    """(verified_requester, publish_source) for an upload by this caller.
    Both None for key callers: their requester is whatever the body says."""
    if not principal.is_oidc or principal.method == ANONYMOUS:
        return None, None
    return principal.requester, config.publish_source_for(principal.method, principal.groups)
