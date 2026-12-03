"""Schemas for the /v1/user endpoints (the caller's own view)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Enrollment(BaseModel):
    """Where a caller who may not upload goes to change that."""

    url: str
    message: str


class ContributionCounts(BaseModel):
    """The caller's uploads by status (what /v1/user/contributions lists)."""

    total: int
    pending: int = Field(description="Token issued, completion not yet reported.")
    uploaded: int = Field(description="Completion reported, being verified.")
    available: int = Field(description="Verified and published.")
    rejected: int


class UserResponse(BaseModel):
    """Who the Library takes the caller to be, from the CILogon token on the
    request and the access policy (auth.yaml)."""

    sub: str = Field(description="The token's subject: the caller's stable id.")
    issuer: str = Field(description="The identity provider that issued it.")
    requester: str | None = Field(
        description=(
            "The name uploads by this caller are recorded under (eppn, else "
            "email, else sub)."
        )
    )
    credential: Literal["bearer", "device"] = Field(
        description="How the token arrived: sent by the client, or a device login."
    )
    groups: list[str] = Field(
        description=(
            "The policy groups the caller's claims place them in, sorted. "
            "These are the Library's own group names (auth.yaml `groups:`), "
            "not raw COmanage group names. Access tiers are defined in terms "
            "of them."
        )
    )
    can_upload: bool = Field(
        description=(
            "Whether POST /v1/uploads/request would admit this caller right "
            "now: the Library's answer to 'is this an active member'."
        )
    )
    is_admin: bool = Field(
        description="Whether the admin routes would admit this caller."
    )
    can_use_similarity_search: bool = Field(
        description=(
            "Whether the policy lets this caller set `similarity_search` on "
            "POST /v2/query (the route's tiers and the option's own). About "
            "the caller only: a deployment with similarity search switched "
            "off still answers 409 similarity_disabled."
        )
    )
    enrollment: Enrollment | None = Field(
        description=(
            "Present only when `can_upload` is false: the enrollment flow the "
            "policy points this caller at, the same one a 403 from the "
            "upload route carries. Null when the caller can upload, or the "
            "policy names no flow."
        )
    )
    contributions: ContributionCounts


class Contribution(BaseModel):
    """One upload the caller requested. The first block is known from the
    moment the upload is requested; the second is filled in once it has been
    verified and published (null until then, and for a rejected upload)."""

    ingestion_id: str
    status: Literal["pending", "uploaded", "available", "rejected"] = Field(
        description=(
            "pending: write token issued, completion not yet reported. "
            "uploaded: completion reported, verification in progress. "
            "available: verified and published. rejected: see reject_reason."
        )
    )
    reject_reason: str | None = None
    visibility: Literal["public", "private"] = Field(
        description="Current visibility (follows the entry if it was made public)."
    )
    created_at: datetime = Field(description="When the upload was requested.")
    seq_hash: str
    source: str = Field(
        description="The source the upload was requested under; the published "
        "entry's source once available."
    )
    db_version: str
    seq_length: int | None = None

    entry_id: str | None = Field(
        default=None,
        description="The published entry's id, for /v1/entries/{entry_id}.",
    )
    osdf_uri: str | None = None
    species: str | None = None
    query_name: str | None = None
    a3m_size_bytes: int | None = None
    n_sequences: int | None = None


class ContributionsResponse(BaseModel):
    items: list[Contribution]
    next_cursor: str | None = Field(
        description="Pass as `cursor` for the next page; null on the last page."
    )
