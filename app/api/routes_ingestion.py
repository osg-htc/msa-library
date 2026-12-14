"""Upload endpoints. Access policy (CILogon token, device login, API key)
is set per route in auth.yaml and enforced app-wide (app/auth/access.py).

POST /v1/uploads/request  -> scoped write token + target (413 if oversize)
GET  /v1/uploads/{id}          -> where the upload stands; changes nothing
POST /v1/uploads/{id}/complete -> callback: row parked 'uploaded', answered at
                                  once; verify+publish runs in the background
                                  (BackgroundVerifier), the sweeper retries
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Response

from app.auth.access import (
    AuthRuntime,
    CurrentPrincipal,
    get_auth_runtime,
    is_admin_caller,
    verified_upload_identity,
)
from app.auth.device_route import PolicyRoute
from app.auth.principal import API_KEY
from app.core.config import Settings, get_settings
from app.schemas.ingestion import (
    PENDING_VERIFICATION_STATUS,
    UploadCompleteRequest,
    UploadCompleteResponse,
    UploadRequest,
    UploadRequestResponse,
)
from app.services.deps import get_background_verifier, get_ingestion_service
from app.services.entry_access import Viewer
from app.services.ingestion_service import IngestionService
from app.services.upload_verifier import BackgroundVerifier

router = APIRouter(prefix="/v1/uploads", tags=["uploads"], route_class=PolicyRoute)


@router.post("/request", response_model=UploadRequestResponse)
async def request_upload(
    req: UploadRequest,
    principal: CurrentPrincipal,
    svc: IngestionService = Depends(get_ingestion_service),
    auth: AuthRuntime = Depends(get_auth_runtime),
) -> UploadRequestResponse:
    """Ask for a write token for one alignment.

    `visibility` is optional and defaults to `public`. `private` publishes an
    entry only the uploader can see; it needs a CILogon token (400
    private_requires_identity otherwise). 409 already_cached is answered only
    for an entry the caller can see, and carries its `visibility` and
    `entry_id`.
    """
    # Token callers: the requester is who CILogon says they are (a body
    # `requester` is ignored), and their group membership decides the source
    # the entry publishes under. Key callers: the body value, as before.
    # The token's (issuer, sub) is recorded as the upload's owner; a
    # `visibility: private` upload is readable by that owner only.
    requester, publish_source = verified_upload_identity(principal, auth.config)
    return await svc.request_upload(
        req,
        verified_requester=requester,
        publish_source=publish_source,
        owner=Viewer.from_principal(principal),
    )


@router.post("/{ingestion_id}/complete", response_model=UploadCompleteResponse)
async def complete_upload(
    ingestion_id: str,
    response: Response,
    principal: CurrentPrincipal,
    body: UploadCompleteRequest | None = None,
    svc: IngestionService = Depends(get_ingestion_service),
    verifier: BackgroundVerifier = Depends(get_background_verifier),
    settings: Settings = Depends(get_settings),
    auth: AuthRuntime = Depends(get_auth_runtime),
) -> UploadCompleteResponse:
    """Accept the job's "object is on the origin" callback.

    First callback: the row is committed as 'uploaded', the answer goes out
    with status "uploaded - pending verification" (HTTP code from
    UPLOAD_COMPLETE_ASYNC_STATUS_CODE), and the fetch/verify/publish runs in
    the background. A callback on an already-verified row returns the stored
    'available' / 'rejected' verdict with HTTP 200 -- that is how a caller can
    poll. This route never blocks on OSDF and never answers 503 for it.

    A private upload answers its uploader (and admins) only: any other
    caller gets 404 ingestion_not_found, the same as for an unknown id.
    """
    out = await svc.accept_upload(
        ingestion_id,
        requester=principal.requester
        if principal.is_oidc
        else (body.requester if body else None),
        viewer=Viewer.from_principal(principal),
        admin=is_admin_caller(principal, auth.config),
    )
    if out.status == PENDING_VERIFICATION_STATUS:
        # Set on the injected sub-response so response_model serialisation
        # (and the OpenAPI schema) still apply.
        response.status_code = settings.upload_complete_async_status_code
        await verifier.submit(ingestion_id, svc)
    return out


@router.get(
    "/{ingestion_id}",
    response_model=UploadCompleteResponse,
    summary="Status of an upload (read-only)",
    responses={
        404: {
            "description": (
                "`ingestion_not_found`: no upload has this id, or the caller "
                "is neither its uploader nor an admin. The two cases are "
                "deliberately indistinguishable."
            )
        }
    },
)
async def upload_status(
    ingestion_id: UUID,
    principal: CurrentPrincipal,
    svc: IngestionService = Depends(get_ingestion_service),
    auth: AuthRuntime = Depends(get_auth_runtime),
) -> UploadCompleteResponse:
    """Where an upload stands, without changing anything. The body is the
    one `POST /v1/uploads/{id}/complete` answers with, so this replaces
    re-POSTing to that route as the way to poll.

    `status` is `pending` (token issued, completion not yet reported),
    `uploaded - pending verification`, `available` or `rejected` (with
    `reject_reason`). `osdf_uri` is the upload's object, null once rejected.

    Readable by the uploader and by admins only. For an upload made with a
    CILogon token the uploader is that identity; for one made with an API
    key it is any API-key caller."""
    return await svc.upload_status(
        str(ingestion_id),
        viewer=Viewer.from_principal(principal),
        admin=is_admin_caller(principal, auth.config),
        key_caller=principal.method == API_KEY,
    )
