"""The caller's own view of the Library: /v1/user/*.

Everything here is about the signed-in caller and nobody else, keyed by the
CILogon identity (issuer + sub) of the token on the request.

GET /v1/user/contributions -> the caller's uploads, newest first
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import CurrentPrincipal
from app.auth.device_route import PolicyRoute
from app.core.errors import Unauthenticated
from app.db.session import get_session
from app.schemas.user import ContributionsResponse
from app.services.contributions_service import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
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
