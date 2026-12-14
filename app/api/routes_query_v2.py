"""POST /v2/query — POST /v1/query plus an opt-in MMseqs2 similarity search.

EXPERIMENTAL COPY. The body below is routes_query.py verbatim (same public,
no-auth router; same inflight gauge, hit-ratio counters, SAVEPOINT-wrapped
query_metrics bump, and hash-collision guard) followed by ONE extra block: if
the exact lookup missed AND the caller set `similarity_search: true`, ask
SimilarityService for neighbours and resolve them through the SAME
SequenceService.lookup() the exact path uses. Once proven, the extra block and
the v2 schemas fold back into v1 and this module goes away.

Similarity is never consulted for an exact hit, for batch `seq_hashes`
requests, or when the flag is absent -- those behave exactly like v1.

The flag can have its own access tiers and limits, separate from the route's
(auth.yaml `routes[].options.similarity_search`): a caller the option does not
admit gets 403 whenever the flag is set, hit or miss; the option's rate limit
and concurrency cap are charged only when a search actually runs.
"""

from __future__ import annotations

import logging
from collections import defaultdict

from fastapi import APIRouter, Depends, Request
from sqlalchemy import text

from app.api.routes_query import _QUERY_METRIC_BUMP_SQL, note_query
from app.auth.access import AccessNotice, CurrentPrincipal, OptionGrant, option_gate
from app.auth.device_route import PolicyRoute
from app.core.metrics import QUERY_INFLIGHT, record_query
from app.schemas.query_v2 import (
    QueryHitV2,
    QueryRequestV2,
    QueryResponseV2,
    QuerySeqResultV2,
    SimilarityStats,
)
from app.services.deps import (
    get_in_flight_service,
    get_sequence_service,
    get_similarity_service,
)
from app.services.entry_access import Viewer
from app.services.in_flight_service import InFlightService
from app.services.sequence_service import LookupRow, SequenceService
from app.services.similarity import SimilarityServiceBase

log = logging.getLogger("af3cache.query")
# Access is set in auth.yaml (members only once enforced).
router = APIRouter(prefix="/v2", tags=["query"], route_class=PolicyRoute)
# Declares that this route supports auth.yaml `options.similarity_search`.
_similarity_gate = option_gate("similarity_search")


def _hit_from_row(r: LookupRow, similarity: SimilarityStats | None = None) -> QueryHitV2:
    # Field-for-field the v1 QueryHit construction, plus the optional
    # similarity block (omitted from JSON when None).
    return QueryHitV2(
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
        similarity=similarity,
    )


@router.post("/query", response_model=QueryResponseV2)
async def query_v2(
    req: QueryRequestV2,
    request: Request,
    notice: AccessNotice,
    principal: CurrentPrincipal,
    svc: SequenceService = Depends(get_sequence_service),
    similarity: SimilarityServiceBase = Depends(get_similarity_service),
    similarity_access: OptionGrant = Depends(_similarity_gate),
    in_flight_svc: InFlightService = Depends(get_in_flight_service),
) -> QueryResponseV2:
    """/v1/query plus the opt-in similarity search.

    Every hit carries `visibility` and `entry_id`, similar hits included.

    Private entries are returned only to a caller who may read them (today:
    their owner), as exact matches and as similar hits alike. For such a
    caller a private sequence is a neighbour candidate on the same terms as a
    public one: same thresholds, same ranking, same cap. Its hits carry
    `visibility: "private"` and `similarity.source_database: "private"`.

    For every other caller (another user, an API key, an anonymous caller)
    the response is exactly what it would be if the private entry did not
    exist: the same hits, in the same order, with the same scores. Private
    sequences are searched from a target built for the one caller who may
    read them and are never part of the shared search databases, so a hidden
    sequence cannot take the place of a public hit.

    A newly published private entry is searchable by its owner at once."""
    viewer = Viewer.from_principal(principal)
    if req.similarity_search:
        # Before any work, and regardless of whether the exact lookup will
        # hit: "may this caller use the option" must not depend on the data.
        similarity_access.authorize()
    QUERY_INFLIGHT.inc()
    try:
        # ---- verbatim from /v1/query -------------------------------------
        expected_seq: str | None = None
        if req.sequence:
            normalized, h = svc.normalize_and_hash(req.sequence)
            expected_seq = normalized
            order = [h]
        else:
            order = list(dict.fromkeys(req.seq_hashes or []))

        rows = await svc.lookup(order, req.sources, viewer=viewer)

        grouped: dict[str, list[QueryHitV2]] = {h: [] for h in order}
        for r in rows:
            if expected_seq is not None and r.sequence != expected_seq:
                log.warning(
                    "query: dropping hit for %s source=%s — stored sequence != requested "
                    "(hash collision / corruption guard)",
                    r.seq_hash,
                    r.source,
                )
                continue
            grouped.setdefault(r.seq_hash, []).append(_hit_from_row(r))

        # Same best-effort in-flight lookup as /v1/query (exact hashes only),
        # and like there it must run BEFORE the query_metrics row lock below.
        in_flight = await in_flight_svc.lookup(order)

        # Exact hits only: the cache hit ratio keeps its meaning. Similarity
        # outcomes are counted separately in af3cache_similarity_total.
        hits_served = sum(1 for h in order if grouped[h])
        record_query(len(order), hits_served)
        try:
            async with svc.session.begin_nested():
                await svc.session.execute(
                    text(_QUERY_METRIC_BUMP_SQL), {"hits": hits_served}
                )
        except Exception:
            log.warning("query_metrics increment failed", exc_info=True)
        # ---- end verbatim --------------------------------------------------

        match_type: dict[str, str | None] = {
            h: ("exact" if grouped[h] else None) for h in order
        }
        if req.similarity_search and expected_seq is not None and not grouped[order[0]]:
            h = order[0]
            with similarity_access.use():
                sim_hits = await similarity.query_similarity(expected_seq, viewer)
            if sim_hits:
                # Same metadata path as exact hits: active/enabled/idle/source
                # filters and the access bump all apply to the neighbours.
                neighbour_rows = await svc.lookup(
                    [s.seq_hash for s in sim_hits], req.sources, viewer=viewer
                )
                by_hash: dict[str, list[LookupRow]] = defaultdict(list)
                for r in neighbour_rows:
                    by_hash[r.seq_hash].append(r)
                for s in sim_hits:  # preserve MMseqs ranking
                    stats = SimilarityStats.from_hit(s)
                    for r in by_hash.get(s.seq_hash, []):
                        grouped[h].append(_hit_from_row(r, stats))
                if grouped[h]:
                    match_type[h] = "similar"

        # Similar neighbours count as an answer here (match=similar), unlike
        # in the hit-ratio metrics above.
        note_query(
            request, len(order), sum(1 for h in order if grouped[h]),
            match=match_type[order[0]] if len(order) == 1 else None,
        )
        return QueryResponseV2(
            results=[
                QuerySeqResultV2(
                    seq_hash=h,
                    found=bool(grouped[h]),
                    match_type=match_type[h],
                    hits=grouped[h],
                    in_flight=in_flight.get(h, []),
                )
                for h in order
            ],
            notice=notice,
        )
    finally:
        QUERY_INFLIGHT.dec()
