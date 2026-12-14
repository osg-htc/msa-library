"""GET/PUT /v1/admin/config — runtime-adjustable operational settings.

Admin-key gated. Never returns or accepts API keys. Updates take effect on the
next request (settings are read per-request from the small app_settings table;
v0.1 keeps this uncached for correctness — hot-adjustability is the
requirement, caching is a future optimization).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import CurrentPrincipal
from app.auth.device_route import PolicyRoute
from app.db.session import get_session
from app.schemas.admin import (
    AdminConfig,
    AdminConfigUpdate,
    AdminIngestRequest,
    NamespaceStatus,
    ReclassifyRequest,
    ReclassifyResponse,
    SourceInfo,
    SourceUpdate,
    SweepIngestionsRequest,
    SweepIngestionsResponse,
)
from app.schemas.in_flight import (
    AdminInFlightClaim,
    PruneInFlightRequest,
    PruneInFlightResponse,
)
from app.schemas.ingestion import UploadCompleteResponse
from app.services.deps import (
    get_capacity_gate,
    get_in_flight_service,
    get_ingestion_service,
    get_ingestion_sweeper,
    get_maintenance_service,
    get_settings_service,
)
from app.services.in_flight_service import InFlightService
from app.services.ingestion_service import IngestionService
from app.services.ingestion_sweeper import IngestionSweeper
from app.services.maintenance_service import MaintenanceService
from app.services.namespace_capacity import NamespaceCapacityGate
from app.services.settings_service import SettingsService

router = APIRouter(
    prefix="/v1/admin", tags=["admin"], route_class=PolicyRoute
)


async def _current(svc: SettingsService) -> AdminConfig:
    eff = await svc.effective()
    return AdminConfig(
        max_upload_size_bytes=eff.max_upload_size_bytes,
        token_ttl_seconds=eff.token_ttl_seconds,
        osdf_namespace_template=eff.osdf_namespace_template,
        reap_grace_hours=eff.reap_grace_hours,
        in_flight_max_age_hours=eff.in_flight_max_age_hours,
        in_flight_heartbeat_timeout_minutes=eff.in_flight_heartbeat_timeout_minutes,
    )


@router.get("/config", response_model=AdminConfig)
async def get_config(
    svc: SettingsService = Depends(get_settings_service),
) -> AdminConfig:
    return await _current(svc)


@router.put("/config", response_model=AdminConfig)
async def update_config(
    body: AdminConfigUpdate,
    principal: CurrentPrincipal,
    svc: SettingsService = Depends(get_settings_service),
) -> AdminConfig:
    # Who changed it: the verified identity for token callers, the literal
    # "admin" for the shared admin key (which identifies nobody).
    by = principal.requester or "admin"
    if body.max_upload_size_bytes is not None:
        await svc.set(
            "max_upload_size_bytes", str(body.max_upload_size_bytes), by
        )
    if body.token_ttl_seconds is not None:
        await svc.set("token_ttl_seconds", str(body.token_ttl_seconds), by)
    if body.osdf_namespace_template is not None:
        await svc.set(
            "osdf_namespace_template", body.osdf_namespace_template, by
        )
    if body.reap_grace_hours is not None:
        await svc.set("reap_grace_hours", str(body.reap_grace_hours), by)
    if body.in_flight_max_age_hours is not None:
        await svc.set("in_flight_max_age_hours", str(body.in_flight_max_age_hours), by)
    if body.in_flight_heartbeat_timeout_minutes is not None:
        await svc.set(
            "in_flight_heartbeat_timeout_minutes",
            str(body.in_flight_heartbeat_timeout_minutes),
            by,
        )
    return await _current(svc)


@router.get("/namespaces", response_model=list[NamespaceStatus])
async def list_namespaces(
    session: AsyncSession = Depends(get_session),
    gate: NamespaceCapacityGate = Depends(get_capacity_gate),
) -> list[NamespaceStatus]:
    """Every configured OSDF namespace with its usage, capacity, headroom and
    whether the capacity gate currently admits new uploads. Bypasses the gate's
    60 s cache so an operator sees the live number."""
    snap = await gate.snapshot(session, fresh=True)
    return [NamespaceStatus(**vars(u)) for _, u in sorted(snap.items())]


@router.get("/sources", response_model=list[SourceInfo])
async def list_sources(
    svc: SettingsService = Depends(get_settings_service),
) -> list[SourceInfo]:
    return [
        SourceInfo(
            name=s.name, enabled=s.enabled,
            idle_ttl_days=s.idle_ttl_days, notes=s.notes,
        )
        for s in await svc.list_sources()
    ]


@router.put("/sources/{name}", response_model=SourceInfo)
async def update_source(
    name: str,
    body: SourceUpdate,
    svc: SettingsService = Depends(get_settings_service),
) -> SourceInfo:
    """Update a source: enabled flag, idle_ttl_days, and/or notes.

    Only fields PRESENT in the request body are written, so idle_ttl_days can be
    set to null ("never cull") distinctly from being omitted. Previously this
    endpoint accepted only `enabled` and silently discarded everything else while
    returning 200 with an unchanged body -- which read exactly like success.
    """
    supplied = body.model_dump(exclude_unset=True)
    # `name` is accepted only so a GET response can be round-tripped; it is not
    # a rename and must agree with the path.
    body_name = supplied.pop("name", None)
    if body_name is not None and body_name != name:
        raise HTTPException(
            status_code=400,
            detail=(
                f"body name {body_name!r} does not match path {name!r}; "
                "this endpoint cannot rename a source"
            ),
        )
    if not supplied:
        raise HTTPException(
            status_code=400,
            detail="no updatable fields supplied (enabled, idle_ttl_days, notes)",
        )
    if not await svc.update_source(name, supplied):
        raise HTTPException(status_code=404, detail=f"unknown source: {name}")
    row = next(s for s in await svc.list_sources() if s.name == name)
    return SourceInfo(
        name=row.name, enabled=row.enabled,
        idle_ttl_days=row.idle_ttl_days, notes=row.notes,
    )


@router.post("/maintenance/run")
async def run_maintenance(
    svc: MaintenanceService = Depends(get_maintenance_service),
) -> dict[str, int]:
    """Idle-sweep then reap. Intended to be hit by a cron/scheduler."""
    res = await svc.run()
    return {"marked_stale": res.marked_stale, "reaped": res.reaped}


@router.post(
    "/maintenance/sweep-ingestions", response_model=SweepIngestionsResponse
)
async def sweep_ingestions(
    body: SweepIngestionsRequest | None = None,
    sweeper: IngestionSweeper = Depends(get_ingestion_sweeper),
) -> SweepIngestionsResponse:
    """Re-attempt completion of abandoned uploads (pending/uploaded rows older
    than SWEEP_MIN_AGE_MINUTES) through the normal verify+publish pipeline; a
    row that still cannot be verified once it is older than SWEEP_MAX_AGE_HOURS
    is rejected as "Expired - Upload unverifiable". Idempotent, safe to call
    any time; `dry_run` reports what would happen. Driven every 15 min by
    helpers/sweep_ingestions.sh. Deliberately separate from /maintenance/run
    (which reaps OSDF objects and is intentionally unscheduled)."""
    body = body or SweepIngestionsRequest()
    res = await sweeper.run(
        limit=body.limit, dry_run=body.dry_run,
        min_age_minutes=body.min_age_minutes, max_age_hours=body.max_age_hours,
        budget_seconds=body.budget_seconds,
    )
    return SweepIngestionsResponse(**res.as_dict())


@router.post("/maintenance/prune-in-flight", response_model=PruneInFlightResponse)
async def prune_in_flight(
    body: PruneInFlightRequest | None = None,
    svc: InFlightService = Depends(get_in_flight_service),
) -> PruneInFlightResponse:
    """Delete in-flight claims past their expiry. Expired claims are already
    hidden from every read, so this only reclaims rows. Idempotent; `dry_run`
    reports the count without deleting. Driven every 15 min by
    helpers/prune_in_flight.sh."""
    return await svc.prune(dry_run=bool(body and body.dry_run))


@router.get("/in-flight/claims", response_model=list[AdminInFlightClaim])
async def list_in_flight_claims(
    seq_hash: str | None = None,
    include_expired: bool = False,
    limit: int = Query(default=500, gt=0, le=5000),
    svc: InFlightService = Depends(get_in_flight_service),
) -> list[AdminInFlightClaim]:
    """Full claim rows, including the id, requester and job_id that public
    routes never show. Oldest first."""
    return await svc.admin_list(
        seq_hash=seq_hash, include_expired=include_expired, limit=limit
    )


@router.delete("/in-flight/claims/{claim_id}", status_code=204)
async def delete_in_flight_claim(
    claim_id: str,
    svc: InFlightService = Depends(get_in_flight_service),
) -> Response:
    if not await svc.admin_delete(claim_id):
        raise HTTPException(status_code=404, detail="unknown in-flight claim")
    return Response(status_code=204)


@router.post("/maintenance/reclassify")
async def run_reclassify(
    limit: int = 100,
    after_id: int = 0,
    svc: MaintenanceService = Depends(get_maintenance_service),
) -> dict:
    """Re-run the Classifier on entries still marked 'Unclassified' with
    id > after_id. Cron-friendly (single batch, ignore the cursor); for a
    one-time backlog drain, loop calling this with after_id := last_id until
    exhausted=true (deploy/jetstream2/reclassify_drain.sh does this).
    """
    res = await svc.reclassify_unclassified(limit=limit, after_id=after_id)
    return {
        "scanned": res.scanned,
        "updated": res.updated,
        "last_id": res.last_id,
        "exhausted": res.exhausted,
        "limit": limit,
        "after_id": after_id,
    }


@router.post("/reclassify", response_model=ReclassifyResponse)
async def reclassify_from_blast(
    body: ReclassifyRequest,
    svc: MaintenanceService = Depends(get_maintenance_service),
) -> ReclassifyResponse:
    """Single-item classification callback from the external BLAST pipeline.

    NOT the batch sweep — that is POST /v1/admin/maintenance/reclassify, which
    re-runs the local Classifier over 'Unclassified' rows. This endpoint takes
    one externally computed (species, query_name) result and applies it to ALL
    msa_cache_entries for the sequence that still carry 'Pending Classification'
    in both fields (the sentinel the job-upload path writes; see
    IngestionService._resolve_classification). sequence_hash must match the
    stored seq_hash (409 on mismatch — guards against stale/transposed ids).
    Idempotent: a repeat call returns 200 with updated=0.
    """
    updated = await svc.apply_external_classification(
        body.sequence_id, body.sequence_hash, body.species, body.query_name
    )
    return ReclassifyResponse(sequence_id=body.sequence_id, updated=updated)


@router.post("/ingest", response_model=UploadCompleteResponse)
async def admin_ingest(
    body: AdminIngestRequest,
    svc: IngestionService = Depends(get_ingestion_service),
) -> UploadCompleteResponse:
    """Bulk-seed an a3m the caller has on (or is about to put on) the origin.

    Bypasses the community-only upload gate (admin asserts the source). Uses
    body.osdf_uri when given; otherwise mints one from osdf_namespace_template
    against the new msa_ingestions.id — the same id-derived path the job upload
    path produces — and returns it. Runs the same verify+publish pipeline as a
    normal upload-complete — in pelican mode, fetches the object and checks
    sha/size/format + that the a3m's query hashes to the declared sequence; in
    dryrun mode, logs the would-be `pelican object get` and publishes trusting
    the declared metadata. Returns the lifecycle outcome (available / rejected).
    """
    return await svc.admin_ingest(body)
