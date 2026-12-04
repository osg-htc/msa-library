"""Device-login companion endpoints for the web portal.

GET  /v1/device/{user_code}        -> state of a device login (pending,
                                      approved, denied, expired, unknown)
POST /v1/device/{user_code}/reject -> cancel a device login that is waiting
                                      for approval

Both are token-less (the visitor has not signed in yet) and rate-limited per
client address in the handler. The status endpoint tells its caller whether a
code exists and how it stands, and nothing else; the reject endpoint below
tells its caller nothing at all.

A token-less request to a route that offers a device login is held open while
the Library waits for the person to approve a user code (app/auth/
device_route.py). The portal's device page shows that code with Approve and
Reject buttons; Reject, pressed before the person has signed in, calls this.

What it can do is deliberately tiny:

* It can only cancel. The waiting request ends with a `login_rejected` error
  and the Library stops polling the identity provider for it. Nothing here
  can approve a login or cause a token to be fetched.
* It reveals nothing. The answer is 204 with an empty body whether or not the
  code belongs to a waiting login, so it cannot be used to find out which
  codes exist.
* It takes no credential (the person has not signed in yet), so it is
  rate-limited per client address, in the handler itself, in every auth mode.

Anyone who knows or guesses a pending code can therefore cancel that login,
and no more than that; the person simply runs their request again.
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from app.auth.access import AuthRuntime, get_auth_runtime
from app.auth.limits import ip_key
from app.core.access_log import note
from app.core.errors import RateLimited

log = logging.getLogger("af3cache.auth.device")

# A plain route on purpose (no PolicyRoute): it must never start a device
# login of its own.
router = APIRouter(prefix="/v1/device", tags=["device"])


@router.post(
    "/{user_code}/reject",
    status_code=204,
    response_class=Response,
    summary="Reject a pending device login",
    responses={
        204: {
            "description": (
                "Always, with an empty body: whether or not `user_code` "
                "belongs to a login that is waiting for approval. The answer "
                "never says which."
            )
        },
        429: {
            "description": (
                "`rate_limited`: too many reject calls from this client "
                "address (`device_flow.rejects_per_minute_per_ip`, default "
                "30 per minute). Decided before the code is looked at."
            )
        },
    },
)
async def reject_device_login(
    user_code: str,
    request: Request,
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> Response:
    """Cancel the device login that is waiting on `user_code`, if any.

    For the portal's device page: called when the person presses Reject,
    before they have signed in, so it takes no token. The code is matched
    case-insensitively.

    Effect when a login is waiting on that code: it is marked rejected, the
    Library stops polling the identity provider for it, and the waiting
    client is told at once, in-band on its held connection, with status 401
    and code `login_rejected` ("The request was rejected."), instead of
    waiting for the code to expire.

    This endpoint can only cancel. It cannot approve a login, and it returns
    nothing about one: the response is the same 204 for a code that is
    waiting, already finished, or was never issued."""
    ip = ip_key(request.client.host if request.client else None)
    limit = runtime.config.device_flow.rejects_per_minute_per_ip
    if not runtime.device_rejects.check(ip, limit).allowed:
        note(request, result="rate_limited", reason="device_rejects")
        raise RateLimited(
            "Too many requests from this address; retry in a minute.",
            extra={"retry_after": 60},
            headers={"Retry-After": "60"},
        )
    if runtime.device.reject(user_code):
        # The code itself is not logged: it is what the person was shown.
        log.info("device login rejected from the approval page (ip=%s)", ip)
        note(request, device="reject")
    return Response(status_code=204)


class DeviceStatus(BaseModel):
    status: Literal["pending", "approved", "denied", "expired", "unknown"] = Field(
        description=(
            "`pending`: waiting for the person to approve. `approved`: "
            "already approved. `denied`: rejected, at the identity provider "
            "or through POST /v1/device/{user_code}/reject. `expired`: the "
            "code can no longer be approved (its lifetime ran out, or the "
            "client that was waiting on it has gone). `unknown`: the Library "
            "has no record of this code."
        )
    )


@router.get(
    "/{user_code}",
    response_model=DeviceStatus,
    summary="State of a device login the Library started",
    responses={
        429: {
            "description": (
                "`rate_limited`: too many status checks from this client "
                "address (`device_flow.status_checks_per_minute_per_ip`, "
                "default 60 per minute). Decided before the code is looked at."
            )
        },
    },
)
async def device_login_status(
    user_code: str,
    request: Request,
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> DeviceStatus:
    """Where a device login stands, so the portal's device page can refuse a
    code that can no longer be approved. Takes no token: the visitor has not
    signed in yet. The code is matched case-insensitively.

    Always 200 with `{"status": ...}` and nothing else about the request: no
    client, no user, no times. A finished login keeps its final state for
    about an hour (`device_flow.status_retention_seconds`) and is `unknown`
    after that, as is a code the Library never issued. States are kept in
    memory, so a restart of the service also makes every code `unknown`.

    Unlike the reject endpoint, this one does answer whether a code exists.
    That is why it is rate-limited per client address, in every auth mode."""
    ip = ip_key(request.client.host if request.client else None)
    cfg = runtime.config.device_flow
    if not runtime.device_status_checks.check(ip, cfg.status_checks_per_minute_per_ip).allowed:
        note(request, result="rate_limited", reason="device_status")
        raise RateLimited(
            "Too many requests from this address; retry in a minute.",
            extra={"retry_after": 60},
            headers={"Retry-After": "60"},
        )
    return DeviceStatus(
        status=runtime.device.status(
            user_code, runtime.monotonic(), cfg.status_retention_seconds
        )
    )
