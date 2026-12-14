"""Entries: browse them, and act on one by id.

`entry_id` is the opaque id every query hit carries. An id that is unknown
and an id of an entry the caller may not read are answered identically
(404 entry_not_found), so these routes never confirm that someone else's
private entry exists. The listing follows the same rule: it is exactly what
it would be if the entries the caller cannot read did not exist.

GET   /v1/entries                        -> browse / text-search, newest first
PATCH /v1/entries/{entry_id}             -> the owner makes a private entry public
POST  /v1/entries/{entry_id}/read-token  -> read-only token for the entry's one
                                            object (off unless enabled)
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import CurrentPrincipal
from app.auth.device_route import PolicyRoute
from app.db.session import get_session
from app.schemas.entries import (
    EntryListResponse,
    EntryResponse,
    EntryUpdate,
    ReadTokenResponse,
)
from app.services.deps import get_read_token_service
from app.services.entry_access import EntryRecord, Viewer
from app.services.entry_browse import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MIN_QUERY_CHARS,
    list_entries,
)
from app.services.entry_service import require_readable_entry, set_visibility
from app.services.read_token_service import ReadTokenService

router = APIRouter(prefix="/v1/entries", tags=["entries"], route_class=PolicyRoute)

NOT_FOUND = {
    404: {
        "description": (
            "`entry_not_found`: no entry has this id, or the caller may not "
            "read it. The two cases are deliberately indistinguishable."
        )
    }
}


def entry_response(e: EntryRecord) -> EntryResponse:
    return EntryResponse(
        seq_hash=e.seq_hash,
        source=e.source,
        osdf_uri=e.osdf_uri,
        db_version=e.db_version,
        species=e.species,
        query_name=e.query_name,
        a3m_size_bytes=e.a3m_size_bytes,
        a3m_sha256=e.a3m_sha256,
        n_sequences=e.n_sequences,
        seq_length=e.seq_length,
        visibility=e.visibility,
        entry_id=e.entry_id,
        created_at=e.created_at,
    )


@router.get(
    "",
    response_model=EntryListResponse,
    summary="Browse and search entries, newest first",
    responses={
        400: {
            "description": (
                "`invalid_cursor`: `cursor` was not issued by this API. "
                f"`query_too_short`: `q` has fewer than {MIN_QUERY_CHARS} "
                "characters."
            )
        }
    },
)
async def browse_entries(
    principal: CurrentPrincipal,
    q: str | None = Query(
        None,
        max_length=200,
        description=(
            "Case-insensitive text search: entries whose `query_name` or "
            "`species` contains this text, or whose `seq_hash` starts with it "
            f"(paste the start of a hash). At least {MIN_QUERY_CHARS} "
            "characters. Omit, or leave empty, to list everything. Entries "
            "not yet classified have no name to match; find them by hash or "
            "with `classified=false`."
        ),
    ),
    species: str | None = Query(None, description="Exact species filter."),
    source: str | None = Query(None, description="Exact source filter."),
    visibility: Literal["public", "private"] | None = Query(
        None,
        description=(
            "`private`: only the caller's own private entries (nothing for a "
            "caller without a user identity). `public`: only public ones."
        ),
    ),
    classified: bool | None = Query(
        None,
        description=(
            "`false`: only entries still waiting for classification (species "
            "and name are 'Pending Classification' or 'Unclassified'). "
            "`true`: only classified ones. Omit for both."
        ),
    ),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Page size."),
    cursor: str | None = Query(
        None, description="`next_cursor` of the previous page; omit for the first."
    ),
    session: AsyncSession = Depends(get_session),
) -> EntryListResponse:
    """List cached alignments without having a sequence in hand.

    Items have the fields of a query hit plus `created_at`, and the listing
    holds what a query could return: active entries of enabled sources.

    **Order and paging.** Newest first. `next_cursor` continues exactly after
    the last item, so walking the pages never skips or repeats an entry, even
    while new entries are being added. There is no total count.

    **Visibility.** Public entries, plus the private entries the caller may
    read (today: their own). Entries the caller may not read are absent in
    every respect: they are not listed, do not take up room on a page, and do
    not affect cursors. A caller without a user identity (anonymous, API key)
    gets public entries only.

    **Unclassified entries.** A newly uploaded entry has
    'Pending Classification' as species and name until it is classified. Such
    entries are listed like any other (so the newest uploads appear first),
    are never matched by the text in `q`, and can be included or excluded
    with `classified`."""
    return await list_entries(
        session,
        Viewer.from_principal(principal),
        q=q,
        species=species,
        source=source,
        visibility=visibility,
        classified=classified,
        limit=limit,
        cursor=cursor,
    )


@router.patch(
    "/{entry_id}",
    response_model=EntryResponse,
    summary="Make a private entry public",
    responses={
        **NOT_FOUND,
        403: {
            "description": (
                "`not_entry_owner`: the caller can read the entry but does "
                "not own it."
            )
        },
        409: {
            "description": (
                "`visibility_change_not_allowed`: the entry is public and "
                "`private` was requested (the change is one-way). "
                "`already_cached`: a public entry for the same sequence, "
                "source and db_version exists; its `osdf_uri` and `entry_id` "
                "are in the error and this entry stays private."
            )
        },
    },
)
async def update_entry(
    entry_id: UUID,
    body: EntryUpdate,
    principal: CurrentPrincipal,
    session: AsyncSession = Depends(get_session),
) -> EntryResponse:
    """Change an entry's visibility. Owner only, and only private -> public.

    After this the entry is returned to every caller and its sequence becomes
    a similarity-search target at the next index build. Sending the
    visibility the entry already has changes nothing and returns it."""
    entry = await set_visibility(
        session, str(entry_id), body.visibility, Viewer.from_principal(principal)
    )
    return entry_response(entry)


@router.post(
    "/{entry_id}/read-token",
    response_model=ReadTokenResponse,
    summary="Read token for one entry's object (disabled by default)",
    responses={
        **NOT_FOUND,
        401: {
            "description": (
                "`unauthenticated`: read tokens are only issued to a "
                "signed-in user."
            )
        },
        409: {
            "description": (
                "`read_tokens_disabled`: the feature exists but is switched "
                "off on this deployment; no token is issued to anyone and "
                "retrying does not help. Only answered to a caller who may "
                "read the entry. `read_token_unsupported`: the entry's "
                "object is in a store the Library cannot issue tokens for."
            )
        },
        503: {"description": "`token_issuance_failed`: signing failed; retry."},
    },
)
async def create_read_token(
    entry_id: UUID,
    principal: CurrentPrincipal,
    session: AsyncSession = Depends(get_session),
    svc: ReadTokenService = Depends(get_read_token_service),
) -> ReadTokenResponse:
    """A short-lived, read-only OSDF token scoped to this entry's one object.

    Intended for private entries stored in a protected namespace. The caller
    must be allowed to read the entry; that check comes first, so a caller
    who is not gets 404 entry_not_found whether or not the feature is
    enabled, exactly as for an id that does not exist.

    **This feature is disabled by default.** While it is disabled the answer
    for a caller who may read the entry is 409 `read_tokens_disabled`."""
    viewer = Viewer.from_principal(principal)
    entry = await require_readable_entry(session, str(entry_id), viewer)
    issued = await svc.issue(entry, viewer)
    return ReadTokenResponse(read_token=issued.token, expires_at=issued.expires_at)
