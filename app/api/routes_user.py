"""The caller's own view of the Library: /v1/user/*.

Everything here is about the signed-in caller and nobody else, keyed by the
CILogon identity (issuer + sub) of the token on the request.

GET /v1/user               -> who the Library takes the caller to be
GET /v1/user/contributions -> the caller's uploads, newest first
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import (
    AuthRuntime,
    CurrentPrincipal,
    get_auth_runtime,
    is_admin_caller,
    may_upload,
    may_use_option,
    upload_enrollment,
)
from app.auth.device_route import PolicyRoute
from app.core.errors import Unauthenticated
from app.db.session import get_session
from app.schemas.user import ContributionsResponse, UserResponse
from app.services.contributions_service import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    count_contributions,
    list_contributions,
)
from app.services.entry_access import Viewer

router = APIRouter(prefix="/v1/user", tags=["user"], route_class=PolicyRoute)


def require_viewer(principal: CurrentPrincipal) -> Viewer:
    """The caller's identity, or 401. These routes describe one user, so a
    caller without a user identity (anonymous, API key, or anyone while token
    auth is disabled) has nothing to ask about."""
    viewer = Viewer.from_principal(principal)
    if not viewer.identified:
        raise Unauthenticated(
            "this route needs a signed-in user",
            extra={"remedy": "Send a CILogon access token as "
                             "'Authorization: Bearer <token>'."},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return viewer


@router.get(
    "",
    response_model=UserResponse,
    summary="Who the Library takes the caller to be",
    responses={401: {"description": "`unauthenticated`: no signed-in user."}},
)
async def whoami(
    principal: CurrentPrincipal,
    viewer: Viewer = Depends(require_viewer),
    auth: AuthRuntime = Depends(get_auth_runtime),
    session: AsyncSession = Depends(get_session),
) -> UserResponse:
    """The caller's identity and what the access policy grants them.

    `can_upload`, `is_admin` and `can_use_similarity_search` are computed by
    running the policy of the upload route, the admin routes and the
    `/v2/query` similarity option for this caller, so they are what those
    routes would decide, not a separate reading of group membership. A client
    should use them instead of interpreting COmanage groups itself.

    When `can_upload` is false, `enrollment` is the flow the policy points
    this caller at (the one a 403 from the upload route carries).
    `contributions` counts the caller's own uploads by status.

    Any valid CILogon token is answered, including one whose holder is not
    (or no longer) an active member: that caller gets `can_upload: false`."""
    can_upload = may_upload(principal, auth.config)
    return UserResponse(
        sub=viewer.sub or "",
        issuer=viewer.issuer or "",
        requester=principal.requester,
        credential=principal.method,
        groups=sorted(principal.groups),
        can_upload=can_upload,
        is_admin=is_admin_caller(principal, auth.config),
        can_use_similarity_search=may_use_option(
            principal, auth.config, "/v2/query", "POST", "similarity_search"
        ),
        enrollment=None if can_upload else upload_enrollment(principal, auth.config),
        contributions=await count_contributions(session, viewer),
    )


@router.get(
    "/contributions",
    response_model=ContributionsResponse,
    summary="The caller's own uploads, newest first",
    responses={
        400: {"description": "`invalid_cursor`: `cursor` was not issued by this API."},
        401: {"description": "`unauthenticated`: no signed-in user."},
    },
)
async def contributions(
    viewer: Viewer = Depends(require_viewer),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Page size."),
    cursor: str | None = Query(
        None, description="`next_cursor` of the previous page; omit for the first."
    ),
    session: AsyncSession = Depends(get_session),
) -> ContributionsResponse:
    """Every upload the caller requested with their CILogon identity, public
    and private, including ones still being verified (`pending`, `uploaded`)
    and rejected ones (with `reject_reason`).

    Entry fields (`entry_id`, `osdf_uri`, `species`, `query_name`,
    `a3m_size_bytes`, `n_sequences`) are null until the upload is `available`.
    They are also null if the published entry no longer holds this upload's
    file (it was evicted, or replaced by a newer upload of the same sequence).

    Not listed: uploads made with an API key, and uploads made before the
    Library recorded owners; those have no owner."""
    return await list_contributions(session, viewer, limit=limit, cursor=cursor)
