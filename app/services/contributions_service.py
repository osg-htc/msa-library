"""The caller's own uploads, newest first.

Rows come from msa_ingestions by owner (the verified CILogon identity
recorded at upload-request time, migration 0019), so uploads still being
verified and rejected ones are listed, not only published entries. Uploads
with no recorded owner (API key, admin ingest, anything before 0019) belong
to nobody and never appear.

Entry fields are attached only while the ingestion's entry still holds THIS
upload's object (`e.osdf_uri = i.osdf_uri`): a public entry can later be
replaced by someone else's upload of the same sequence, and that file is not
this caller's contribution.

Keyset pagination on (created_at, id), which msa_ingestions_owner_idx serves.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidCursor
from app.schemas.user import Contribution, ContributionCounts, ContributionsResponse
from app.services.entry_access import Viewer, owner_sql

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

_SQL = """
    select i.id::text as ingestion_id, i.status::text as status, i.reject_reason,
           i.visibility, i.created_at, i.seq_hash, i.db_version, i.seq_length,
           coalesce(e.source, i.source) as source,
           e.entry_id::text as entry_id, e.osdf_uri, e.species, e.query_name,
           e.a3m_size_bytes, e.n_sequences
      from public.msa_ingestions i
      left join public.msa_cache_entries e
        on e.id = i.cache_entry_id
       and e.osdf_uri = i.osdf_uri
       and i.status = 'available'
     where {owned}
       {after}
     order by i.created_at desc, i.id desc
     limit :limit
"""


def encode_cursor(created_at: datetime, ingestion_id: str) -> str:
    raw = f"{created_at.isoformat()}|{ingestion_id}".encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        ts, _, iid = raw.partition("|")
        return datetime.fromisoformat(ts), str(uuid.UUID(iid))
    except (ValueError, binascii.Error, UnicodeDecodeError) as e:
        raise InvalidCursor("cursor is not one this API issued") from e


async def list_contributions(
    session: AsyncSession, viewer: Viewer, *, limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> ContributionsResponse:
    owned, params = owner_sql("i", viewer)
    after = ""
    if cursor:
        ts, iid = decode_cursor(cursor)
        after = "and (i.created_at, i.id) < (:after_ts, cast(:after_id as uuid))"
        params = {**params, "after_ts": ts, "after_id": iid}
    rows = (
        await session.execute(
            text(_SQL.format(owned=owned, after=after)),
            {**params, "limit": limit + 1},  # one extra: is there a next page?
        )
    ).all()
    page = rows[:limit]
    items = [Contribution(**dict(r._mapping)) for r in page]
    next_cursor = (
        encode_cursor(page[-1].created_at, page[-1].ingestion_id)
        if len(rows) > limit
        else None
    )
    return ContributionsResponse(items=items, next_cursor=next_cursor)


async def count_contributions(session: AsyncSession, viewer: Viewer) -> ContributionCounts:
    """The caller's uploads by status: the same rows list_contributions
    pages through."""
    owned, params = owner_sql("i", viewer)
    rows = (
        await session.execute(
            text(
                f"select i.status::text as status, count(*) as n "
                f"from public.msa_ingestions i where {owned} group by 1"
            ),
            params,
        )
    ).all()
    by_status = {r.status: int(r.n) for r in rows}
    return ContributionCounts(
        total=sum(by_status.values()),
        pending=by_status.get("pending", 0),
        uploaded=by_status.get("uploaded", 0),
        available=by_status.get("available", 0),
        rejected=by_status.get("rejected", 0),
    )
