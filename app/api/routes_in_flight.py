"""In-flight claim endpoints. Access policy is the `/v1/in-flight/**` entry in
auth.yaml (same callers as /v1/uploads/*, but never a device login).

POST   /v1/in-flight/claims                 -> in_flight_claim_id (+ other open claims)
POST   /v1/in-flight/claims/{id}/heartbeat  -> extend the claim's expiry
DELETE /v1/in-flight/claims/{id}            -> release (job waits instead, or failed)

Best-effort and informational: these routes soft-fail. A server-side problem
is answered 200 with a null id / `active: false` (204 for release), never a
5xx, so no job can be broken by them. The claim is normally closed by passing
`in_flight_claim_id` on POST /v1/uploads/request.

The claim id is the claimant's secret: it is returned only here and is the
sole proof of ownership for heartbeat / release / close-out. Admins manage
claims under /v1/admin/in-flight/*.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response

from app.auth.device_route import PolicyRoute
from app.schemas.in_flight import (
    ClaimRequest,
    ClaimResponse,
    HeartbeatRequest,
    HeartbeatResponse,
)
from app.services.deps import get_in_flight_service
from app.services.in_flight_service import InFlightService

router = APIRouter(prefix="/v1/in-flight", tags=["in-flight"], route_class=PolicyRoute)


@router.post("/claims", response_model=ClaimResponse)
async def create_claim(
    req: ClaimRequest,
    svc: InFlightService = Depends(get_in_flight_service),
) -> ClaimResponse:
    return await svc.claim(req)


@router.post("/claims/{claim_id}/heartbeat", response_model=HeartbeatResponse)
async def heartbeat(
    claim_id: str,
    body: HeartbeatRequest | None = None,
    svc: InFlightService = Depends(get_in_flight_service),
) -> HeartbeatResponse:
    return await svc.heartbeat(claim_id, body)


@router.delete("/claims/{claim_id}", status_code=204)
async def release(
    claim_id: str,
    svc: InFlightService = Depends(get_in_flight_service),
) -> Response:
    await svc.release(claim_id)
    return Response(status_code=204)
