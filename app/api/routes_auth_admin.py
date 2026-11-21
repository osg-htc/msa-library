"""Admin view of, and control over, the inbound token cache.

GET  /v1/admin/auth/cache        -> entry counts and ages (no tokens, hashes or claims)
POST /v1/admin/auth/cache/flush  -> drop every entry
POST /v1/admin/auth/cache/evict  -> drop one identity's entries, so a
                                    membership change applies on its next request

The cache is in-memory (app/auth/token_cache.py); a restart also empties it.
Access is the /v1/admin/** entry in auth.yaml.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, model_validator

from app.auth.access import AuthRuntime, get_auth_runtime
from app.auth.device_route import PolicyRoute

router = APIRouter(prefix="/v1/admin/auth", tags=["admin"], route_class=PolicyRoute)


class TokenCacheStats(BaseModel):
    entries: int
    max_entries: int
    valid: int
    stale_unverified: int
    negative: int
    oldest_fetch_age_seconds: float | None
    newest_fetch_age_seconds: float | None


class EvictRequest(BaseModel):
    sub: str | None = None
    requester: str | None = None

    @model_validator(mode="after")
    def _one(self) -> EvictRequest:
        if not (self.sub or self.requester):
            raise ValueError("give `sub` or `requester`")
        return self


class RemovedResponse(BaseModel):
    removed: int


@router.get("/cache", response_model=TokenCacheStats)
async def cache_stats(auth: AuthRuntime = Depends(get_auth_runtime)) -> TokenCacheStats:
    return TokenCacheStats(**auth.tokens.stats())


@router.post("/cache/flush", response_model=RemovedResponse)
async def cache_flush(auth: AuthRuntime = Depends(get_auth_runtime)) -> RemovedResponse:
    return RemovedResponse(removed=auth.tokens.flush())


@router.post("/cache/evict", response_model=RemovedResponse)
async def cache_evict(
    body: EvictRequest, auth: AuthRuntime = Depends(get_auth_runtime)
) -> RemovedResponse:
    return RemovedResponse(
        removed=auth.tokens.evict(sub=body.sub, requester=body.requester)
    )
