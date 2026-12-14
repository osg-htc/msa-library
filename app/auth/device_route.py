"""Server-run CILogon device login on a held connection.

`PolicyRoute` is the `route_class` of the API routers. When `enforce_access`
decides a token-less request should be offered a login it raises
`DeviceFlowRequired`; the route catches it here and answers with a stream:

    To continue, open this link and approve the request:

      https://cilogon.org/device/?user_code=ABC-DEF-GHI

    Waiting for authentication (expires in 10 min) ...
    Authenticated.
    {"found": true, ...}            <- the route's normal body, last line

The server is the OIDC client. It polls the token endpoint, asks userinfo who
logged in, and then re-runs the original handler with those claims, so tier
selection, limits and policy go through exactly the same `enforce_access` path
as a bearer token. The access token lives only in this coroutine's memory: it
is never written to the stream, a log, or the database, and no session is
kept, so each token-less request needs its own login.

The HTTP status line (200) is on the wire before the outcome is known. A
failure is therefore reported in-band: the last line is the standard error
body with a `status` field (401 login denied/failed/expired/timed out, 403 not
authorized, 429 limited), laid out as text for a terminal or as one JSON
event for NDJSON clients, and the response is then deliberately left
INCOMPLETE (no terminating chunk) so the server drops the connection and curl
exits non-zero (18, or 92 over HTTP/2). Clients that send
`Accept: application/x-ndjson` get the same content as one JSON event per line.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.responses import StreamingResponse
from starlette.types import Send

from app.auth.access import AuthRuntime, DeviceFlowRequired
from app.auth.groups import resolve_groups
from app.auth.limits import ip_key
from app.auth.oidc import DeviceAuthorization, IdpError, IdpRejected
from app.auth.principal import derive_requester
from app.core.access_log import note
from app.core.auth_config import RouteEntry
from app.core.errors import (
    AppError,
    IdpUnavailable,
    LoginRejected,
    LoginUnavailable,
    RateLimited,
    Unauthenticated,
)
from app.core.metrics import record_app_error, record_device_flow, record_device_flow_pending

log = logging.getLogger("af3cache.auth.device")

NDJSON = "application/x-ndjson"
# Scope flag read by MetricsMiddleware: a held login is human wait time, not
# request latency, and must stay out of the duration histogram.
DEVICE_FLOW_SCOPE_KEY = "af3cache.device_flow"

Handler = Callable[[Request], Coroutine[Any, Any, Response]]


class _Abort(Exception):
    """Raised by the stream generator after the final error line."""


class AbortableStreamingResponse(StreamingResponse):
    """A StreamingResponse whose body iterator can end the response WITHOUT
    the terminating `more_body: False` message by raising `_Abort`. The ASGI
    server then sees an incomplete response and closes the connection, which
    is the only way to signal failure once a 200 status line has been sent."""

    async def stream_response(self, send: Send) -> None:
        await send({
            "type": "http.response.start",
            "status": self.status_code,
            "headers": self.raw_headers,
        })
        try:
            async for chunk in self.body_iterator:
                if not isinstance(chunk, (bytes, memoryview)):
                    chunk = chunk.encode(self.charset)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
        except _Abort:
            return
        await send({"type": "http.response.body", "body": b"", "more_body": False})


class PolicyRoute(APIRoute):
    def get_route_handler(self) -> Handler:
        original = super().get_route_handler()
        route_path = self.path

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except DeviceFlowRequired as need:
                return await _start(request, original, need.entry, route_path)

        return handler


async def _start(
    request: Request, original: Handler, entry: RouteEntry, route_path: str
) -> Response:
    """Everything that can still fail with a real HTTP status happens here,
    before the stream starts."""
    runtime: AuthRuntime = request.app.state.auth
    cfg = runtime.config.device_flow
    ip = ip_key(request.client.host if request.client else None)

    if not runtime.device_starts.check(ip, cfg.starts_per_minute_per_ip).allowed:
        record_device_flow("capped")
        note(request, result="rate_limited", reason="device_logins", device="capped")
        raise RateLimited(
            "Too many login attempts from this address; retry in a minute.",
            extra={"retry_after": 60}, headers={"Retry-After": "60"},
        )
    if (
        runtime.device.pending_total >= cfg.max_pending_total
        or runtime.device.pending_per_ip.get(ip, 0) >= cfg.max_pending_per_ip
    ):
        record_device_flow("capped")
        note(request, result="rate_limited", reason="device_logins", device="capped")
        raise RateLimited(
            "Too many logins are already waiting for approval; finish or "
            "cancel one and retry.",
            extra={"retry_after": 30}, headers={"Retry-After": "30"},
        )

    # Counted from here, before anything is awaited, so concurrent starts
    # cannot all pass the cap check above. From the moment the stream is
    # returned, its `finally` owns the slot.
    runtime.device.add(ip)
    record_device_flow_pending(1)
    try:
        # Read the body NOW: the handler is re-run after the login, by which
        # time the receive channel belongs to the streaming response.
        # Starlette caches it on the Request object the re-run reuses.
        await request.body()
        try:
            grant = await runtime.oidc.start_device()
        except IdpRejected as e:
            record_device_flow("idp_rejected")
            raise LoginUnavailable(
                "Sign-in is not available: the identity provider refused this "
                f"service's client ({e.error}). This is a configuration problem "
                "on the server, not with your request; please tell the operators."
            ) from e
        except IdpError as e:
            record_device_flow("idp_unavailable")
            raise IdpUnavailable(
                "The identity provider is unreachable, so a login could not be "
                "started; retry shortly.",
                headers={"Retry-After": "30"},
            ) from e
        # The identity provider's own page (what was always printed), and,
        # when a portal is configured, its landing page as the one to open.
        idp_url = runtime.config.device_login_url(entry, grant.user_code, route_path)
        portal_url = runtime.config.portal_device_url(grant.user_code)
        links = _Links(url=portal_url or idp_url, fallback=idp_url if portal_url else None)
        # From here the waiting login can be cancelled by its user code
        # (POST /v1/device/{user_code}/reject) and its state read
        # (GET /v1/device/{user_code}); the stream's `finally` records how
        # it ended.
        rejected = runtime.device.register(grant.user_code)
    except BaseException:
        runtime.device.remove(ip)
        record_device_flow_pending(-1)
        raise

    ndjson = NDJSON in request.headers.get("accept", "").lower()
    request.scope[DEVICE_FLOW_SCOPE_KEY] = True
    record_device_flow("started")
    return AbortableStreamingResponse(
        _stream(request, runtime, original, grant, links, rejected, ip, ndjson=ndjson),
        media_type=NDJSON if ndjson else "text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@dataclass(frozen=True)
class _Links:
    """What the person is told to open. `fallback` is set only when a portal
    is configured: then `url` is the portal's device page and `fallback` the
    identity provider's own."""

    url: str
    fallback: str | None = None


async def _sleep_unless_rejected(
    sleep: Callable[[float], Any], seconds: float, rejected: asyncio.Event
) -> None:
    """Wait `seconds`, or until the login is rejected, whichever is first."""
    if rejected.is_set():
        return
    pause = asyncio.ensure_future(sleep(seconds))
    signal = asyncio.ensure_future(rejected.wait())
    try:
        await asyncio.wait({pause, signal}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (pause, signal):
            if not task.done():
                task.cancel()
        # Let the cancellations land, and surface a failure of `sleep` itself.
        await asyncio.gather(pause, signal, return_exceptions=True)
    if pause.done() and not pause.cancelled() and pause.exception() is not None:
        raise pause.exception()


def _event(obj: dict[str, Any]) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode()


def _error_line(
    status: int, body: dict[str, Any], *, ndjson: bool, who: str | None = None
) -> bytes:
    """A failure, in-band: the standard error envelope with the would-be HTTP
    status added as one NDJSON event, or laid out as text for a terminal."""
    err = dict(body.get("error") or {}) if isinstance(body.get("error"), dict) else {}
    if err:
        err = {"code": err.get("code"), "status": status,
               **{k: v for k, v in err.items() if k != "code"}}
        payload: dict[str, Any] = {"error": err}
    else:
        payload = {"error": {"code": "error", "status": status, **body}}
    if ndjson:
        return _event({"event": "error", "status": status, **payload})
    return _error_text(status, payload["error"], who).encode()


def _error_text(status: int, err: dict[str, Any], who: str | None) -> str:
    """The same failure for a person reading a terminal, laid out like the
    login prompt. Scripts should ask for NDJSON instead of parsing this."""
    if status == 403:
        signed_in = f"You are signed in as {who}, but your" if who else "Your"
        out = f"\nNot authorized. {signed_in} account does not have access to this route.\n"
        enrollment = err.get("enrollment")
        if isinstance(enrollment, dict) and enrollment.get("url"):
            out += f"\n  {enrollment.get('message', '')}\n\n  {enrollment['url']}\n"
        elif not isinstance(enrollment, dict) and err.get("message"):
            out += f"\n  {err['message']}\n"
        return out + "\n"
    if status == 401:
        return f"\nSign-in was not completed. {err.get('message', '')}\n\n"
    if status == 429:
        return f"\nToo many requests. {err.get('message', '')}\n\n"
    detail = err.get("message")
    if not detail:
        rest = {k: v for k, v in err.items() if k not in ("code", "status")}
        detail = json.dumps(rest.get("detail", rest), separators=(",", ":"))
    return f"\nThe request failed (HTTP {status}). {detail}\n\n"


async def _stream(
    request: Request,
    runtime: AuthRuntime,
    original: Handler,
    grant: DeviceAuthorization,
    links: _Links,
    rejected: asyncio.Event,
    ip: str,
    *,
    ndjson: bool,
) -> AsyncIterator[bytes]:
    cfg = runtime.config.device_flow
    sleep = runtime.sleep or asyncio.sleep
    wait = min(cfg.max_wait_seconds, grant.expires_in) if grant.expires_in > 0 else (
        cfg.max_wait_seconds
    )
    outcome = "disconnected"
    try:
        if ndjson:
            event: dict[str, Any] = {"event": "auth_required", "url": links.url}
            if links.fallback is not None:
                event["fallback_url"] = links.fallback
            yield _event({**event, "user_code": grant.user_code, "expires_in": int(wait)})
        else:
            minutes = max(1, round(wait / 60))
            fallback = (
                "If that page is unavailable, use the identity provider directly:\n\n"
                f"  {links.fallback}\n\n"
                if links.fallback is not None
                else ""
            )
            yield (
                "To continue, open this link and approve the request:\n\n"
                f"  {links.url}\n\n"
                f"{fallback}"
                f"Waiting for authentication (expires in {minutes} min) "
            ).encode()

        deadline = runtime.monotonic() + wait
        # Never faster than once a second, whatever the provider says: an
        # `interval: 0` would otherwise be a busy loop against it.
        interval = max(1.0, grant.interval)
        access_token: str | None = None
        failure = "timeout"
        while runtime.monotonic() < deadline:
            await _sleep_unless_rejected(sleep, interval, rejected)
            if rejected.is_set():
                # Rejected on the approval page: stop here. The identity
                # provider is not polled again, so no token is ever fetched
                # for this login even if the code is approved there later.
                failure = "rejected"
                break
            poll = await runtime.oidc.poll_device(grant.device_code)
            if poll.status == "approved" and poll.access_token:
                access_token = poll.access_token
                break
            if poll.status in ("denied", "expired"):
                failure = poll.status
                break
            if poll.status == "slow_down":
                interval += 5
            # pending / slow_down / unavailable (transient): keep waiting. The
            # keepalive also makes a vanished client surface as a send error.
            yield _event({"event": "waiting"}) if ndjson else b"."

        claims: dict | None = None
        if access_token is not None:
            info = await runtime.oidc.userinfo(access_token)
            del access_token
            if info.status == "ok" and info.claims is not None:
                reason = runtime.tokens.validate_claims(info.claims)
                if reason is None:
                    claims = info.claims
                else:
                    failure = reason
            else:
                failure = "userinfo_" + info.status

        if claims is None:
            outcome = (
                failure if failure in ("denied", "expired", "timeout", "rejected") else "denied"
            )
            message = {
                "denied": "The login was denied.",
                "expired": "The login link expired before it was approved.",
                "timeout": "The login was not approved in time.",
                "rejected": "The request was rejected.",
            }.get(failure, "The login could not be completed.")
            err: AppError = (LoginRejected if failure == "rejected" else Unauthenticated)(
                f"{message} Run the request again to get a new link."
            )
            record_app_error(err.code)
            if not ndjson:
                yield b"\n"
            log.info("device login not completed: %s", failure)
            yield _error_line(err.status_code, err.body(), ndjson=ndjson)
            raise _Abort

        outcome = "approved"
        if not ndjson:
            yield b"\nAuthenticated.\n"
        who = derive_requester(claims, runtime.config.issuer.requester_claims)
        log.info("device login approved sub=%s requester=%s", claims.get("sub"), who)

        status, body = await _rerun(request, original, claims)
        if status >= 400:
            if status == 403:
                # Enough to tell "not a member" from "the claim never
                # arrived", without logging the memberships themselves.
                members = claims.get("isMemberOf")
                log.info(
                    "device login forbidden sub=%s requester=%s groups=%s "
                    "isMemberOf=%s claims=%s",
                    claims.get("sub"), who,
                    ",".join(sorted(resolve_groups(runtime.config.groups, claims))) or "-",
                    f"{len(members)} entries" if isinstance(members, list)
                    else type(members).__name__,
                    ",".join(sorted(claims)),
                )
            yield _error_line(status, body if isinstance(body, dict) else {"detail": body},
                              ndjson=ndjson, who=who)
            raise _Abort
        if ndjson:
            yield _event({"event": "result", "status": status, "body": body})
        elif isinstance(body, str):
            yield body.encode() if body.endswith("\n") else (body + "\n").encode()
        else:
            yield _event(body) if body is not None else b""
    finally:
        runtime.device.finish(grant.user_code, rejected, outcome, runtime.monotonic())
        runtime.device.remove(ip)
        record_device_flow_pending(-1)
        record_device_flow(outcome)
        note(request, device=outcome)


async def _rerun(request: Request, original: Handler, claims: dict) -> tuple[int, Any]:
    """Run the original handler as the logged-in caller and return
    (status, body). The body is parsed JSON when it is JSON, else text."""
    request.state.device_claims = claims
    # The re-run gets its OWN dependency exit stacks (FastAPI keeps them in
    # the scope), closed here rather than when the stream ends, for two
    # reasons. A handler that fails must unwind its dependencies WITH the
    # exception, exactly as on a normal request: `get_session` commits on a
    # clean exit and rolls back on an exception, and this function turns the
    # exception into an in-band error line, so on the shared stack a failed
    # handler's writes would be committed. And on success the commit then
    # happens before the client is told it worked, not after.
    request_stack = AsyncExitStack()
    outer_request_stack = request.scope.get("fastapi_inner_astack")
    request.scope["fastapi_inner_astack"] = request_stack
    try:
        try:
            async with AsyncExitStack() as function_stack:
                request.scope["fastapi_function_astack"] = function_stack
                response = await original(request)
                raw = await _read_body(response)
        except BaseException as e:
            # Unwind with the exception (rollback). Covers cancellation when
            # the client disconnects mid-handler.
            await _unwind(request_stack, e)
            if isinstance(e, AppError):
                record_app_error(e.code)
                return e.status_code, e.body()
            if isinstance(e, RequestValidationError):
                return 422, {"detail": _jsonable(e.errors())}
            if isinstance(e, HTTPException):
                return e.status_code, {"detail": e.detail}
            if isinstance(e, Exception):
                log.exception("device login: handler failed after approval")
                return 500, {"detail": "Internal Server Error"}
            raise
        await request_stack.aclose()  # clean exit: commit
        if response.background is not None:
            await response.background()
    finally:
        request.scope["fastapi_inner_astack"] = outer_request_stack
    text = raw.decode("utf-8", errors="replace")
    ctype = response.headers.get("content-type", "")
    if "json" in ctype:
        try:
            return response.status_code, json.loads(text) if text else None
        except ValueError:
            pass
    return response.status_code, text


async def _unwind(stack: AsyncExitStack, exc: BaseException) -> None:
    """Close `stack` as if `exc` were propagating through it."""
    try:
        await stack.__aexit__(type(exc), exc, exc.__traceback__)
    except BaseException as raised:  # noqa: BLE001 - teardown re-raises `exc`
        if raised is not exc:
            log.warning("device login: dependency teardown failed", exc_info=True)


async def _read_body(response: Response) -> bytes:
    iterator = getattr(response, "body_iterator", None)
    if iterator is None:
        return bytes(response.body)
    chunks: list[bytes] = []
    async for chunk in iterator:
        chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode())
    return b"".join(chunks)


def _jsonable(errors: Any) -> Any:
    try:
        json.dumps(errors)
        return errors
    except TypeError:
        return json.loads(json.dumps(errors, default=str))
