"""In-flight claim schemas.

Two shapes on purpose:

* `InFlightClaim` is the REDACTED view shown on public routes (query results)
  and in a claim response's `others`. It never carries the claim id (which is
  the claimant's secret), `requester` or `job_id`.
* `AdminInFlightClaim` is the full row, admin-key routes only.

The claim endpoints soft-fail: a server-side problem is answered with HTTP 200
and a null id / `active: false`, never a 5xx, so a job script cannot be broken
by this informational feature. Only a malformed body is a 422.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.hashing import is_valid_seq_hash

_INT32_MAX = 2_147_483_647  # the columns are Postgres integer


class InFlightClaim(BaseModel):
    """Redacted: what another client needs to decide wait-vs-compute."""

    status: str
    db_version: str
    seq_length: int | None = None
    expected_duration_seconds: int | None = None
    started_at: datetime
    last_heartbeat_at: datetime | None = None
    expires_at: datetime
    age_seconds: int


class ClaimRequest(BaseModel):
    sequence: str | None = Field(default=None, description="Raw amino-acid sequence")
    seq_hash: str | None = Field(default=None, description="SHA256 hex (if no sequence)")
    seq_length: int | None = Field(default=None, gt=0, le=_INT32_MAX)
    # The reference-DB bundle version the job will compute against. Other
    # clients filter on it: a claim for a different db_version is not theirs.
    db_version: str = Field(min_length=1)
    requester: str | None = Field(default=None, max_length=512)
    job_id: str | None = Field(default=None, max_length=512)
    expected_duration_seconds: int | None = Field(default=None, gt=0, le=_INT32_MAX)

    @model_validator(mode="after")
    def _check(self) -> ClaimRequest:
        has_seq = bool(self.sequence and self.sequence.strip())
        has_hash = bool(self.seq_hash)
        if has_seq == has_hash:
            raise ValueError("provide exactly one of 'sequence' or 'seq_hash'")
        if has_hash and not is_valid_seq_hash(self.seq_hash or ""):
            raise ValueError("invalid seq_hash")
        return self


class ClaimResponse(BaseModel):
    # None => the claim was NOT recorded (see `reason`). The job should simply
    # carry on computing; nothing else depends on the claim.
    in_flight_claim_id: str | None = None
    reason: str | None = None
    seq_hash: str
    db_version: str
    status: str | None = None
    started_at: datetime | None = None
    expires_at: datetime | None = None
    others: list[InFlightClaim] = Field(default_factory=list)


class HeartbeatRequest(BaseModel):
    status: Literal["claimed", "running"] | None = None
    expected_duration_seconds: int | None = Field(default=None, gt=0, le=_INT32_MAX)


class HeartbeatResponse(BaseModel):
    # False => unknown/expired claim, tracking disabled, or a server-side
    # problem. Never a reason to stop computing.
    active: bool
    status: str | None = None
    expires_at: datetime | None = None
    last_heartbeat_at: datetime | None = None


class AdminInFlightClaim(BaseModel):
    id: str
    seq_hash: str
    seq_length: int | None
    db_version: str
    status: str
    requester: str | None
    job_id: str | None
    expected_duration_seconds: int | None
    started_at: datetime
    last_heartbeat_at: datetime | None
    expires_at: datetime
    age_seconds: int
    expired: bool


class PruneInFlightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dry_run: bool = False


class PruneInFlightResponse(BaseModel):
    dry_run: bool
    expired: int  # claims found past expires_at
    deleted: int  # rows actually removed (0 on dry_run)
