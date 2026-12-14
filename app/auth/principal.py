"""The authenticated (or anonymous) caller of one request."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

BEARER = "bearer"
DEVICE = "device"
API_KEY = "api_key"
ADMIN_KEY = "admin_key"
ANONYMOUS = "anonymous"

# Credential types that carry verified CILogon claims.
OIDC_METHODS = frozenset({BEARER, DEVICE})


def derive_requester(claims: Mapping[str, Any], requester_claims: Sequence[str]) -> str | None:
    """First present, non-empty string claim in `requester_claims` order."""
    for name in requester_claims:
        v = claims.get(name)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


@dataclass(frozen=True)
class Principal:
    method: str  # bearer | device | api_key | admin_key | anonymous
    issuer: str | None = None
    sub: str | None = None
    # Full userinfo claims. Held in memory for policy evaluation only: never
    # logged, never stored. Log `sub` / `requester` / `groups` instead.
    claims: Mapping[str, Any] = field(default_factory=dict, repr=False)
    groups: frozenset[str] = frozenset()
    requester: str | None = None
    # Index of the tier (within the matched route entry) that admitted the
    # caller; None for public routes and legacy (disabled) mode.
    tier: int | None = None
    # True when the claims could not be revalidated (CILogon unreachable).
    stale: bool = False
    # sha256 prefix of an API key; the rate-limit identity for key callers.
    key_fingerprint: str | None = None

    @property
    def is_oidc(self) -> bool:
        return self.method in OIDC_METHODS

    @property
    def is_anonymous(self) -> bool:
        return self.method == ANONYMOUS

    @property
    def identity(self) -> str | None:
        """Stable per-caller key for `key: identity` limits."""
        if self.is_oidc and self.sub:
            return f"{self.issuer}|{self.sub}"
        if self.key_fingerprint:
            return f"{self.method}|{self.key_fingerprint}"
        return None


ANONYMOUS_PRINCIPAL = Principal(method=ANONYMOUS)
