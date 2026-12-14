"""ASGI middleware.

Pure ASGI (`async def __call__(scope, receive, send)`) rather than Starlette's
BaseHTTPMiddleware, for three concrete reasons:

  1. `scope` is a plain dict shared down the whole stack, so after the router has
     run we can read `scope["route"]` -- the matched route TEMPLATE. That is what
     keeps metric cardinality bounded.
  2. Wrapping `send` lets us observe the real status code, including responses
     produced by exception handlers.
  3. It never touches the response body. The classic middleware bug is buffering
     the body to measure it, which breaks streaming and inflates memory on large
     responses. Here body messages pass straight through.
"""

from __future__ import annotations

import json
import logging
import time

from app.core.access_log import STATE_KEY
from app.core.metrics import record_request

log = logging.getLogger("af3cache.metrics")
access_log = logging.getLogger("af3cache.access")

# Requests that never matched a route (404s, and anything CORSMiddleware rejects
# before routing) all collapse to this single label value. Without it, internet
# background noise against a public IP -- /wp-login.php, /.env, /.git/config --
# would mint a new permanent time series per unique junk URL: unbounded,
# attacker-controlled cardinality.
UNMATCHED = "<unmatched>"


def _route_label(scope) -> str:  # noqa: ANN001
    """Return a BOUNDED label for the matched route.

    FastAPI's APIRoute puts itself in scope["route"], whose .path is the template
    ("/v1/uploads/{ingestion_id}/complete") rather than the concrete path -- that
    is the case that matters, since ingestion ids are unbounded.

    But FastAPI's own built-in endpoints (/openapi.json, /docs, /redoc,
    /docs/oauth2-redirect) are plain Starlette Routes, which set "endpoint" in
    scope but NOT "route". Without the fallback below they all collapse into
    "<unmatched>" alongside genuine 404s, which hides doc scraping in with
    internet noise.

    The `not scope.get("path_params")` guard is what keeps that fallback safe: a
    match that consumed no path parameters means the raw path IS its own template,
    so it cannot be unbounded. Anything that DID consume path params but somehow
    lacks a route object falls through to "<unmatched>" rather than risking
    per-request cardinality.
    """
    route = scope.get("route")
    template = getattr(route, "path", None)
    if template:
        return template
    if scope.get("endpoint") is not None and not scope.get("path_params"):
        return scope.get("path") or UNMATCHED
    return UNMATCHED


class MetricsMiddleware:
    """Record method/route/status/duration for every HTTP request."""

    def __init__(self, app):  # noqa: ANN001 - ASGI app callable
        self.app = app

    async def __call__(self, scope, receive, send):  # noqa: ANN001
        # lifespan and websocket scopes pass through untouched.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        # If the app raises before sending anything, no http.response.start ever
        # arrives. Defaulting to 500 records it as the error it is, rather than
        # dropping it silently.
        status = 500

        async def send_wrapper(message):  # noqa: ANN001
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # `finally` (not `except`) so this runs on both success and failure,
            # and does NOT swallow: unhandled exceptions still propagate to
            # Starlette's ServerErrorMiddleware exactly as before.
            try:
                template = _route_label(scope)
                record_request(
                    scope.get("method", "UNKNOWN"),
                    template,
                    status,
                    time.perf_counter() - start,
                    # set by app/auth/device_route.py (literal, to keep this
                    # module import-free of the auth package)
                    observe_duration=not scope.get("af3cache.device_flow"),
                )
            except Exception:  # noqa: BLE001 - metrics must never break a request
                log.warning("metrics: middleware record failed", exc_info=True)


# Scraped or probed every few seconds by Prometheus / the healthcheck: pure
# noise in a log meant for reading traffic.
ACCESS_LOG_QUIET_ROUTES = frozenset({"/metrics", "/healthz"})

# Notes (app/core/access_log.py) in the order they are printed; anything else
# follows alphabetically.
_NOTE_ORDER = (
    "auth", "result", "reason", "who", "sub", "groups", "tier", "stale", "key",
    "token_cache", "option", "device", "query", "seqs", "hits", "match",
)
_MAX_VALUE = 200


def _fmt(value) -> str:  # noqa: ANN001
    """One log-safe token. Paths and claim values are caller-influenced, so
    anything that could break `key=value` parsing or start a new line (spaces,
    quotes, control or non-ASCII characters) is JSON-quoted and escaped."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (frozenset, set, list, tuple)):
        value = ",".join(sorted(str(v) for v in value))
    text = str(value)
    if len(text) > _MAX_VALUE:
        text = text[:_MAX_VALUE] + "..."
    if text and text.isascii() and text.isprintable() and not any(c in text for c in ' "'):
        return text
    return json.dumps(text)


# Path parameters that are secrets and must not be logged whole. An in-flight
# claim id is the claimant's only proof of ownership (app/services/
# in_flight_service.py), so the line carries the same 8-character prefix the
# service logs: enough to follow one claim, not enough to act on it.
_SECRET_PATH_PARAMS = ("claim_id",)
_SECRET_PREFIX_CHARS = 8


def _logged_path(scope) -> str:  # noqa: ANN001
    path = scope.get("path") or "-"
    params = scope.get("path_params")
    if isinstance(params, dict):
        for name in _SECRET_PATH_PARAMS:
            value = params.get(name)
            if isinstance(value, str) and len(value) > _SECRET_PREFIX_CHARS:
                path = path.replace(value, value[:_SECRET_PREFIX_CHARS])
    return path


def access_line(scope, status: int, seconds: float) -> str | None:  # noqa: ANN001
    """The access log line for a finished request, or None for a quiet route."""
    route = _route_label(scope)
    if route in ACCESS_LOG_QUIET_ROUTES:
        return None
    client = scope.get("client")
    parts = [
        _fmt(scope.get("method", "UNKNOWN")),
        _fmt(_logged_path(scope)),  # never the query string, never a claim id
        f"route={_fmt(route)}",
        f"status={status}",
        f"ms={seconds * 1000:.1f}",
        f"ip={_fmt(client[0]) if client else '-'}",
    ]
    state = scope.get("state")
    notes = state.get(STATE_KEY) if isinstance(state, dict) else None
    if isinstance(notes, dict):
        for k in (*_NOTE_ORDER, *sorted(set(notes) - set(_NOTE_ORDER))):
            v = notes.get(k)
            # Absent, False and empty are left out; 0 is a value (tier=0).
            if v is None or v is False or (not isinstance(v, (int, float)) and not v):
                continue
            parts.append(f"{k}={_fmt(v)}")
    return " ".join(parts)


class AccessLogMiddleware:
    """One `af3cache.access` line per HTTP request: method, path, route,
    status, duration, client address, plus whatever the layers below noted
    about who called and what happened (see app/core/access_log.py and
    docs/auth.md "Access log"). Replaces uvicorn's own access lines."""

    def __init__(self, app):  # noqa: ANN001 - ASGI app callable
        self.app = app

    async def __call__(self, scope, receive, send):  # noqa: ANN001
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        status = 500  # nothing sent before an exception: see MetricsMiddleware

        async def send_wrapper(message):  # noqa: ANN001
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            try:
                line = access_line(scope, status, time.perf_counter() - start)
                if line is not None:
                    access_log.info("%s", line)
            except Exception:  # noqa: BLE001 - logging must never break a request
                log.warning("access log: middleware failed", exc_info=True)
