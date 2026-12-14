"""Query request/response schemas.

A job sends either one raw `sequence` (server normalizes + hashes) or a batch
of pre-computed `seq_hashes`. Exactly one must be provided. "No hits" is an
explicit, machine-checkable signal: HTTP 200 with `found=false` and an empty
`hits` list — never a 404.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.core.hashing import is_valid_seq_hash
from app.schemas.in_flight import InFlightClaim


class QueryRequest(BaseModel):
    sequence: str | None = Field(default=None, description="Raw amino-acid sequence")
    seq_hashes: list[str] | None = Field(
        default=None, description="Pre-normalized SHA256 hex hashes"
    )
    sources: list[str] | None = Field(
        default=None, description="Restrict to these sources; None = all enabled"
    )

    @model_validator(mode="after")
    def _exactly_one(self) -> QueryRequest:
        has_seq = bool(self.sequence and self.sequence.strip())
        has_hashes = bool(self.seq_hashes)
        if has_seq == has_hashes:
            raise ValueError("provide exactly one of 'sequence' or 'seq_hashes'")
        if has_hashes:
            bad = [h for h in self.seq_hashes or [] if not is_valid_seq_hash(h)]
            if bad:
                raise ValueError(f"invalid seq_hash(es): {bad}")
        return self


class QueryHit(BaseModel):
    seq_hash: str
    source: str
    osdf_uri: str
    db_version: str
    species: str = "Unclassified"
    query_name: str = "Unclassified"
    a3m_size_bytes: int | None = None
    a3m_sha256: str | None = None
    n_sequences: int | None = None
    seq_length: int | None = None
    visibility: Literal["public", "private"] = Field(
        default="public",
        description=(
            "'public': every caller gets this hit. 'private': only its owner "
            "does (the caller, identified by their CILogon token). Callers "
            "without a user identity (anonymous, API key) only ever see "
            "'public' hits."
        ),
    )
    entry_id: str | None = Field(
        default=None,
        description=(
            "Opaque id of the cache entry, for the /v1/entries/{entry_id} "
            "endpoints. Stable for the life of the entry."
        ),
    )


class QuerySeqResult(BaseModel):
    seq_hash: str
    found: bool
    hits: list[QueryHit]
    # Open in-flight claims for this exact seq_hash: someone is computing an
    # alignment right now. Informational and best-effort -- [] means "none
    # known", including when the lookup was skipped or failed. `found` is
    # unaffected (cached hits only). Each item carries db_version so a client
    # can ignore claims for a bundle it does not want.
    in_flight: list[InFlightClaim] = Field(default_factory=list)


class AccessNotice(BaseModel):
    """Non-blocking pointer attached to answers served through an anonymous
    access tier (auth.yaml `anonymous_hint`): where to sign in or enrol."""

    message: str
    url: str


def _absent(v: object) -> bool:
    return v is None


class QueryResponse(BaseModel):
    results: list[QuerySeqResult]
    # Present only on anonymous-tier answers; the key is omitted (not null)
    # for everyone else, so authenticated callers see the body unchanged.
    notice: AccessNotice | None = Field(default=None, exclude_if=_absent)
