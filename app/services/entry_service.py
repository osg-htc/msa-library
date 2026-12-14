"""Changes to an existing cache entry, on behalf of a caller.

Reads and the "may this caller..." decisions come from entry_access; this
module holds the writes. Today there is one: the owner of a private entry
makes it public.
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    AlreadyCached,
    EntryNotFound,
    NotEntryOwner,
    VisibilityChangeNotAllowed,
)
from app.services.entry_access import (
    PRIVATE,
    PUBLIC,
    EntryRecord,
    Viewer,
    can_manage,
    get_readable_entry,
)

log = logging.getLogger("af3cache.entries")


async def require_readable_entry(
    session: AsyncSession, entry_id: str, viewer: Viewer
) -> EntryRecord:
    """The entry, or 404 entry_not_found. The 404 is the same whether the id
    is unknown or names an entry this caller may not read."""
    entry = await get_readable_entry(session, entry_id, viewer)
    if entry is None:
        raise EntryNotFound(f"no entry {entry_id}")
    return entry


async def set_visibility(
    session: AsyncSession, entry_id: str, visibility: str, viewer: Viewer
) -> EntryRecord:
    """Private -> public, by the owner. Idempotent when nothing changes.

    Order of checks: readable (else 404), owner (else 403), then the change.
    The 403 can only be reached for an entry the caller can already read, so
    it confirms nothing they do not know."""
    entry = await require_readable_entry(session, entry_id, viewer)
    if not can_manage(entry):
        raise NotEntryOwner("only the owner of an entry can change it")
    if visibility == entry.visibility:
        return entry
    if visibility == PRIVATE:
        raise VisibilityChangeNotAllowed(
            "a public entry cannot be made private"
        )

    try:
        async with session.begin_nested():
            await session.execute(
                text(
                    "update public.msa_cache_entries "
                    "set visibility = 'public', updated_at = now() where id = :id"
                ),
                {"id": entry.id},
            )
    except IntegrityError as e:
        # msa_cache_entries_public_key: a public entry for this
        # (sequence, source, db_version) already exists. It is public, so
        # telling the caller about it reveals nothing.
        twin = (
            await session.execute(
                text(
                    """
                    select t.osdf_uri, t.entry_id::text as entry_id
                      from public.msa_cache_entries e
                      join public.msa_cache_entries t
                        on t.sequence_id = e.sequence_id and t.source = e.source
                       and t.db_version = e.db_version and t.visibility = 'public'
                     where e.id = :id
                    """
                ),
                {"id": entry.id},
            )
        ).one_or_none()
        raise AlreadyCached(
            "a public entry for this sequence, source and db_version already "
            "exists; this entry stays private",
            extra={
                "osdf_uri": twin.osdf_uri if twin else None,
                "entry_id": twin.entry_id if twin else None,
                "source": entry.source,
                "db_version": entry.db_version,
                "visibility": PUBLIC,
            },
        ) from e

    # The upload record follows its entry, so the uploader's listing and
    # /complete show the current visibility.
    await session.execute(
        text(
            "update public.msa_ingestions set visibility = 'public', updated_at = now() "
            "where cache_entry_id = :id and visibility = 'private'"
        ),
        {"id": entry.id},
    )
    log.info("entry %s made public by its owner", entry.entry_id)
    return await require_readable_entry(session, entry_id, viewer)
