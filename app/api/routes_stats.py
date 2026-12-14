"""GET /v1/stats — public snapshot counts. No auth (empty curl).

The library counts cover PUBLIC entries only: this route answers anyone, so a
private entry must not move any number here. A sequence whose entries are all
private is not counted as a unique protein either.

How the counts are computed. Asking "which rows are public" row by row is
slow on 1.6M entries (the first visibility-aware version took 4.7 s: a
per-sequence subquery, a `count(distinct)` that sorts on disk, and filters
that defeat index-only scans). Private entries are few, so each number is
instead "count everything" (index-only) minus the private part, which is read
once from the small private-rows index:

    alignments   = all entries           - private entries
    proteins     = all sequences         - sequences whose entries are all private
    species      = all distinct species  - species that only private entries have
    per source   = all of that source    - private ones of that source

The result is the same; on a copy of production it takes 0.67 s.

The library counts are then cached in this process for
STATS_CACHE_SECONDS (default 60; 0 disables), with a single refresh in flight
at a time. They are public-only numbers, so one cached copy serves every
caller. The query counters come from the tiny query_metrics table and are
read live on every call.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.session import get_session
from app.schemas.stats import StatsData, StatsResponse
from app.services.entry_access import PRIVATE, public_sql

router = APIRouter(tags=["stats"])

_COMMUNITY = "Community Contributed - Cached"
_OSG = "OSG-Generated"

# "Public" is the access module's definition (what a caller with no identity
# may read). The hidden part is every other entry: visibility has exactly two
# values, and naming 'private' lets Postgres read it from the partial index
# over private rows instead of scanning the table.
_PUBLIC = public_sql("e")

_LIBRARY_SQL = f"""
with hidden as materialized (
  select p.sequence_id, p.source, p.species
    from public.msa_cache_entries p
   where p.visibility = '{PRIVATE}'
)
select
  (select count(*) from public.msa_cache_entries)
    - (select count(*) from hidden)                                  as alignments_cached,
  (select count(*) from public.msa_sequences)
    - (select count(distinct h.sequence_id) from hidden h
        where not exists (select 1 from public.msa_cache_entries e
                           where e.sequence_id = h.sequence_id and {_PUBLIC}))
                                                                     as unique_proteins,
  (select count(*) from (select 1 from public.msa_cache_entries group by species) g)
    - (select count(distinct h.species) from hidden h
        where not exists (select 1 from public.msa_cache_entries e
                           where e.species = h.species and {_PUBLIC}))
                                                                     as species,
  (select count(*) from public.msa_cache_entries where source = :community)
    - (select count(*) from hidden where source = :community)        as community_contributed,
  (select count(*) from public.msa_cache_entries where source = :osg)
    - (select count(*) from hidden where source = :osg)              as osg_generated
"""

_QUERIES_SQL = """
select
  (select coalesce(count, 0)      from public.query_metrics
     where day = current_date)                                           as queries_today,
  (select coalesce(sum(count), 0) from public.query_metrics)             as queries_total,
  (select coalesce(hit_count, 0)  from public.query_metrics
     where day = current_date)                                          as queries_with_hits_today,
  (select coalesce(sum(hit_count), 0) from public.query_metrics)        as queries_with_hits_total
"""


@dataclass(frozen=True)
class LibraryCounts:
    alignments_cached: int
    unique_proteins: int
    species: int
    community_contributed: int
    osg_generated: int


async def compute_library_counts(session: AsyncSession) -> LibraryCounts:
    row = (
        await session.execute(text(_LIBRARY_SQL), {"community": _COMMUNITY, "osg": _OSG})
    ).one()
    return LibraryCounts(**{k: int(v) for k, v in row._mapping.items()})


class LibraryCountsCache:
    """The last computed library counts, reused for `ttl` seconds. One
    refresh at a time: callers that arrive while one is running wait for it
    instead of each starting their own 0.7 s query."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._value: LibraryCounts | None = None
        self._at = 0.0
        self._lock = asyncio.Lock()

    def _fresh(self, ttl: float) -> LibraryCounts | None:
        if self._value is not None and self._clock() - self._at < ttl:
            return self._value
        return None

    async def get(self, session: AsyncSession, ttl: float) -> LibraryCounts:
        if ttl <= 0:
            return await compute_library_counts(session)
        hit = self._fresh(ttl)
        if hit is not None:
            return hit
        async with self._lock:
            hit = self._fresh(ttl)  # someone else refreshed while we waited
            if hit is not None:
                return hit
            value = await compute_library_counts(session)
            self._value, self._at = value, self._clock()
            return value

    def clear(self) -> None:
        self._value = None


library_counts_cache = LibraryCountsCache()


@router.get("/v1/stats", response_model=StatsResponse)
async def get_stats(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> StatsResponse:
    """Library and usage counts.

    The library counts (`alignmentsCached`, `uniqueProteins`, `species`,
    `communityContributed`, `osgGenerated`) cover public entries only and may
    be up to a minute old. The query counters are current."""
    lib = await library_counts_cache.get(session, settings.stats_cache_seconds)
    row = (await session.execute(text(_QUERIES_SQL))).one()
    return StatsResponse(
        data=StatsData(
            date=datetime.now(UTC).date().isoformat(),
            alignmentsCached=lib.alignments_cached,
            uniqueProteins=lib.unique_proteins,
            species=lib.species,
            communityContributed=lib.community_contributed,
            osgGenerated=lib.osg_generated,
            queriesToday=row.queries_today or 0,
            queriesTotal=row.queries_total or 0,
            queriesWithHitsToday=row.queries_with_hits_today or 0,
            queriesWithHitsTotal=row.queries_with_hits_total or 0,
        )
    )
