"""Schemas for the /v1/user endpoints (the caller's own view)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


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
