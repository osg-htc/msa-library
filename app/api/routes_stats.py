"""GET /v1/stats — public snapshot counts. No auth (empty curl).

The counts cover PUBLIC entries only (entry_access.public_sql): this route
answers anyone, so a private entry must not move any number here. A sequence
whose entries are all private is not counted as a unique protein either.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.schemas.stats import StatsData, StatsResponse
from app.services.entry_access import public_sql

router = APIRouter(tags=["stats"])

_COMMUNITY = "Community Contributed - Cached"
_OSG = "OSG-Generated"

_PUBLIC = public_sql("e")

_STATS_SQL = f"""
select
  (select count(*)                from public.msa_cache_entries e
     where {_PUBLIC})                                                    as alignments_cached,
  (select count(*)                from public.msa_sequences sq
     where exists (select 1 from public.msa_cache_entries e
                    where e.sequence_id = sq.id and {_PUBLIC})
        or not exists (select 1 from public.msa_cache_entries e
                        where e.sequence_id = sq.id))                    as unique_proteins,
  (select count(distinct e.species) from public.msa_cache_entries e
     where {_PUBLIC})                                                    as species,
  (select count(*)                from public.msa_cache_entries e
     where e.source = :community and {_PUBLIC})                          as community_contributed,
  (select count(*)                from public.msa_cache_entries e
     where e.source = :osg and {_PUBLIC})                                as osg_generated,
  (select coalesce(count, 0)      from public.query_metrics
     where day = current_date)                                           as queries_today,
  (select coalesce(sum(count), 0) from public.query_metrics)             as queries_total,
  (select coalesce(hit_count, 0)  from public.query_metrics
     where day = current_date)                                          as queries_with_hits_today,
  (select coalesce(sum(hit_count), 0) from public.query_metrics)        as queries_with_hits_total
"""


@router.get("/v1/stats", response_model=StatsResponse)
async def get_stats(
    session: AsyncSession = Depends(get_session),
) -> StatsResponse:
    row = (
        await session.execute(text(_STATS_SQL), {"community": _COMMUNITY, "osg": _OSG})
    ).one()
    return StatsResponse(
        data=StatsData(
            date=datetime.now(UTC).date().isoformat(),
            alignmentsCached=row.alignments_cached,
            uniqueProteins=row.unique_proteins,
            species=row.species,
            communityContributed=row.community_contributed,
            osgGenerated=row.osg_generated,
            queriesToday=row.queries_today or 0,
            queriesTotal=row.queries_total or 0,
            queriesWithHitsToday=row.queries_with_hits_today or 0,
            queriesWithHitsTotal=row.queries_with_hits_total or 0,
        )
    )
