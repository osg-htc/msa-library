"""POST /v1/query — sequence/hash -> cached MSA hits.

Always 200. "No hits" = `found=false` + empty `hits` (never 404). When the
caller supplies a raw sequence we additionally enforce plan.md's defensive
check: a returned row whose stored `sequence` != the requested normalized
sequence is dropped and logged (hash-collision / corruption guard).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from sqlalchemy import text

from app.auth.access import AccessNotice, CurrentPrincipal
from app.auth.device_route import PolicyRoute
from app.core.access_log import note
from app.core.metrics import QUERY_INFLIGHT, record_query
from app.schemas.query import QueryHit, QueryRequest, QueryResponse, QuerySeqResult
from app.services.deps import get_in_flight_service, get_sequence_service
from app.services.entry_access import Viewer
from app.services.in_flight_service import InFlightService
from app.services.sequence_service import SequenceService

log = logging.getLogger("af3cache.query")
# Access (anonymous tier and its rate limit, member tier) is set in auth.yaml.
router = APIRouter(prefix="/v1", tags=["query"], route_class=PolicyRoute)

# Per-day counters for /v1/stats. `count` is +1 per request; `hit_count` is
# +N where N = sequences in this request that came back with >=1 hit (so the
# two are different units and hit_count may exceed count on batch traffic).
# Hot-row contention is fine at modest QPS; if it ever becomes a bottleneck
# switch to bucketed counters or an in-process flush.
_QUERY_METRIC_BUMP_SQL = (
    "insert into public.query_metrics (day, count, hit_count) "
    "values (current_date, 1, :hits) "
    "on conflict (day) do update set count = query_metrics.count + 1, "
    "hit_count = query_metrics.hit_count + excluded.hit_count"
)


def note_query(request: Request, sequences: int, hits: int, match: str | None = None) -> None:
    """The query outcome on the access log line. `hits` is sequences
    answered, not cache entries returned."""
    outcome = "miss" if hits == 0 else "hit" if hits >= sequences else "partial"
    note(request, query=outcome, seqs=sequences, hits=hits, match=match)


@router.post("/query", response_model=QueryResponse)
async def query(
    req: QueryRequest,
    request: Request,
    notice: AccessNotice,
    principal: CurrentPrincipal,
    svc: SequenceService = Depends(get_sequence_service),
    in_flight_svc: InFlightService = Depends(get_in_flight_service),
) -> QueryResponse:
    """Cached MSAs for a sequence or a batch of hashes.

    Every hit carries `visibility` and `entry_id`. Private entries are
    returned to their owner only (the caller's CILogon identity); for every
    other caller the answer is exactly what it would be if those entries did
    not exist."""
    QUERY_INFLIGHT.inc()
    try:
        expected_seq: str | None = None
        if req.sequence:
            normalized, h = svc.normalize_and_hash(req.sequence)
            expected_seq = normalized
            order = [h]
        else:
            order = list(dict.fromkeys(req.seq_hashes or []))

        rows = await svc.lookup(
            order, req.sources, viewer=Viewer.from_principal(principal)
        )

        grouped: dict[str, list[QueryHit]] = {h: [] for h in order}
        for r in rows:
            if expected_seq is not None and r.sequence != expected_seq:
                log.warning(
                    "query: dropping hit for %s source=%s — stored sequence != requested "
                    "(hash collision / corruption guard)",
                    r.seq_hash,
                    r.source,
                )
                continue
            grouped.setdefault(r.seq_hash, []).append(
                QueryHit(
                    seq_hash=r.seq_hash,
                    source=r.source,
                    osdf_uri=r.osdf_uri,
                    db_version=r.db_version,
                    species=r.species,
                    query_name=r.query_name,
                    a3m_size_bytes=r.a3m_size_bytes,
                    a3m_sha256=r.a3m_sha256,
                    n_sequences=r.n_sequences,
                    seq_length=r.seq_length,
                    visibility=r.visibility,
                    entry_id=r.entry_id,
                )
            )

        # Open in-flight claims per hash. Best-effort by contract: lookup()
        # is savepoint-isolated, time-bounded and returns {} on any problem,
        # so it cannot fail this read. It MUST stay above the query_metrics
        # bump: that upsert takes today's hot row lock until commit, and a
        # slow lookup under that lock would serialise every concurrent query.
        in_flight = await in_flight_svc.lookup(order)

        # Best-effort per-day metrics. Bumped *after* grouping so hit_count sees
        # the post-collision-guard picture. Wrapped in a SAVEPOINT so a write
        # failure here (table missing, lock timeout, etc.) doesn't invalidate the
        # outer read transaction and 500 the query.
        hits_served = sum(1 for h in order if grouped[h])
        # Real-time counterpart to the query_metrics table below. Same numbers, no
        # DB write -- which is what makes a cache hit ratio cheap to graph.
        record_query(len(order), hits_served)
        note_query(request, len(order), hits_served)
        try:
            async with svc.session.begin_nested():
                await svc.session.execute(
                    text(_QUERY_METRIC_BUMP_SQL), {"hits": hits_served}
                )
        except Exception:
            log.warning("query_metrics increment failed", exc_info=True)

        return QueryResponse(
            results=[
                QuerySeqResult(
                    seq_hash=h,
                    found=bool(grouped[h]),
                    hits=grouped[h],
                    in_flight=in_flight.get(h, []),
                )
                for h in order
            ],
            notice=notice,
        )
    finally:
        QUERY_INFLIGHT.dec()
