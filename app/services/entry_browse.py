"""Browse and text-search cache entries: GET /v1/entries.

What is listed is what a query could return: active entries of an enabled
source that have not gone idle, restricted to the ones the caller may read
(entry_access.readable_sql, the same decision queries and read tokens use).
That predicate is part of the WHERE clause, so an entry the caller cannot read
never fills a page slot and never ends up in a cursor: the listing and its
paging are exactly what they would be if that entry did not exist.

Order is newest first, (created_at desc, entry_id desc). Both are immutable
and the cursor is the last row's pair, so paging neither skips nor repeats an
entry while new ones are added (a new entry sorts before every cursor already
handed out).

No total count is returned: an exact count of a filtered listing over ~1.6M
rows costs far more than the page itself.

Text search (`q`, 3+ characters) is a case-insensitive substring match on
query_name and species, served by the trigram indexes of migration 0020, plus
a seq_hash prefix match when `q` is hexadecimal. The placeholder values new
uploads carry until they are classified ('Pending Classification',
'Unclassified') are never matched by `q`: otherwise "class" would match every
unclassified entry.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import QueryTooShort
from app.schemas.entries import EntryListResponse, EntryResponse
from app.services.classifier import PENDING_CLASSIFICATION
from app.services.contributions_service import decode_cursor, encode_cursor
from app.services.entry_access import Viewer, readable_sql

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MIN_QUERY_CHARS = 3

# What species / query_name hold until an entry has been classified.
UNCLASSIFIED_VALUES = ("Unclassified", PENDING_CLASSIFICATION)
_UNNAMED = ", ".join(f"'{v}'" for v in UNCLASSIFIED_VALUES)
# An entry is unclassified when it has neither a species nor a name.
_UNCLASSIFIED_SQL = f"(e.species in ({_UNNAMED}) and e.query_name in ({_UNNAMED}))"

_HEX = re.compile(r"^[0-9a-f]+$")
# A hash prefix resolves to at most this many sequences (3 hex characters
# already narrow 1.6M sequences to about 400).
_MAX_PREFIX_SEQUENCES = 5000

# The page is chosen from msa_cache_entries alone (inner query); the sequence
# row is joined only for the rows on the page.
_SQL = """
    select e.entry_id::text as entry_id, sq.seq_hash, sq.seq_length,
           e.source, e.osdf_uri, e.db_version, e.species, e.query_name,
           e.a3m_size_bytes, e.a3m_sha256, e.n_sequences, e.visibility,
           e.created_at
      from (
            select e.id
              from public.msa_cache_entries e
              join public.msa_sources s on s.name = e.source
             where e.status = 'active'
               and s.enabled
               and (s.idle_ttl_days is null
                    or e.last_accessed_at
                       > now() - make_interval(days => s.idle_ttl_days))
               and {readable}
               {filters}
             order by {order}
             limit :limit
           ) page
      join public.msa_cache_entries e on e.id = page.id
      join public.msa_sequences sq on sq.id = e.sequence_id
     order by e.created_at desc, e.entry_id desc
"""

# Two ways to produce the same "newest first" page of a text search, and
# neither is safe on its own (measured on 1.66M entries, see
# deploy/jetstream2/docs/private-entries.md, "Browsing"):
#
#   walk    follow the (created_at, entry_id) index and test each row against
#           the term. Instant for a term most entries contain ("protein": 3
#           ms), seconds for a rarer one whose matches are old ("sapiens":
#           2.4 s), because it reads every newer row first.
#   filter  find the matching rows through the trigram indexes, then sort
#           them. Milliseconds for a rare term, close to a second for one
#           that matches half the table.
#
# The planner assumes matches are spread evenly over time and so picks the
# walk too readily. Its estimate of HOW MANY rows match is good, though, so
# that estimate decides: at most _FILTER_FIRST_MAX_ROWS estimated matches ->
# filter. The "filter" ordering sorts on an expression equal to created_at,
# which keeps the planner from walking the index and changes nothing else.
_ORDER_WALK = "e.created_at desc, e.entry_id desc"
_ORDER_FILTER = "(e.created_at + interval '0') desc, e.entry_id desc"
_FILTER_FIRST_MAX_ROWS = 150_000

_TEXT_MATCH = f"""(
    (e.query_name ilike :pat and e.query_name not in ({_UNNAMED}))
    or (e.species ilike :pat and e.species not in ({_UNNAMED}))
)"""

_ESTIMATE_SQL = f"""
    explain (format json)
    select 1 from public.msa_cache_entries e where {_TEXT_MATCH}
"""

_PREFIX_SQL = """
    select id from public.msa_sequences
     where seq_hash >= :lo and seq_hash < :hi
     limit :max
"""


def _like_pattern(term: str) -> str:
    """`term` as an ILIKE substring pattern, wildcards in it taken literally."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def _estimated_text_matches(session: AsyncSession, pattern: str) -> int:
    """The planner's row estimate for the text match (no rows are read)."""
    plan = (await session.execute(text(_ESTIMATE_SQL), {"pat": pattern})).scalar_one()
    if isinstance(plan, str):
        plan = json.loads(plan)
    return int(plan[0]["Plan"]["Plan Rows"])


async def _sequences_with_hash_prefix(session: AsyncSession, prefix: str) -> list[int]:
    # A range, not LIKE: it uses the unique btree on seq_hash under any
    # collation. 'g' sorts after every hex digit.
    rows = await session.execute(
        text(_PREFIX_SQL), {"lo": prefix, "hi": prefix + "g", "max": _MAX_PREFIX_SEQUENCES}
    )
    return [int(r[0]) for r in rows]


async def list_entries(
    session: AsyncSession,
    viewer: Viewer,
    *,
    q: str | None = None,
    species: str | None = None,
    source: str | None = None,
    visibility: Literal["public", "private"] | None = None,
    classified: bool | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> EntryListResponse:
    readable, params = readable_sql("e", viewer)
    params = dict(params)
    filters: list[str] = []
    expanding: list[str] = []
    order = _ORDER_WALK

    term = (q or "").strip()
    if term:
        if len(term) < MIN_QUERY_CHARS:
            raise QueryTooShort(
                f"q needs at least {MIN_QUERY_CHARS} characters",
                extra={"min_length": MIN_QUERY_CHARS},
            )
        params["pat"] = _like_pattern(term)
        if await _estimated_text_matches(session, params["pat"]) <= _FILTER_FIRST_MAX_ROWS:
            order = _ORDER_FILTER
        matches = [_TEXT_MATCH]
        lowered = term.lower()
        if _HEX.fullmatch(lowered) and len(lowered) <= 64:
            seq_ids = await _sequences_with_hash_prefix(session, lowered)
            if seq_ids:
                matches.append("e.sequence_id in :seq_ids")
                params["seq_ids"] = seq_ids
                expanding.append("seq_ids")
        filters.append("and (" + " or ".join(matches) + ")")
    if species is not None:
        filters.append("and e.species = :species")
        params["species"] = species
    if source is not None:
        filters.append("and e.source = :source")
        params["source"] = source
    if visibility is not None:
        # On top of `readable`, never instead of it: 'private' can only ever
        # narrow to private entries this caller may read.
        filters.append("and e.visibility = :visibility")
        params["visibility"] = visibility
    if classified is not None:
        filters.append(f"and {'not ' if classified else ''}{_UNCLASSIFIED_SQL}")
    if cursor:
        after_ts, after_id = decode_cursor(cursor)
        filters.append("and (e.created_at, e.entry_id) < (:after_ts, cast(:after_id as uuid))")
        params["after_ts"] = after_ts
        params["after_id"] = after_id

    stmt = text(
        _SQL.format(
            readable=readable, filters="\n               ".join(filters), order=order
        )
    )
    for name in expanding:
        stmt = stmt.bindparams(bindparam(name, expanding=True))
    rows = (await session.execute(stmt, {**params, "limit": limit + 1})).all()
    page = rows[:limit]
    return EntryListResponse(
        items=[EntryResponse(**dict(r._mapping)) for r in page],
        next_cursor=encode_cursor(page[-1].created_at, page[-1].entry_id)
        if len(rows) > limit
        else None,
    )
