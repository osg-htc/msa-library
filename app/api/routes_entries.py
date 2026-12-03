"""Endpoints addressed by entry: /v1/entries/{entry_id}.

`entry_id` is the opaque id every query hit carries. An id that is unknown
and an id of an entry the caller may not read are answered identically
(404 entry_not_found), so these routes never confirm that someone else's
private entry exists.

PATCH /v1/entries/{entry_id}  -> the owner makes a private entry public
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import CurrentPrincipal
from app.auth.device_route import PolicyRoute
from app.db.session import get_session
from app.schemas.entries import EntryResponse, EntryUpdate
from app.services.entry_access import EntryRecord, Viewer
from app.services.entry_service import set_visibility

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
