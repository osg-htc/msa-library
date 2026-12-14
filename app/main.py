"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from app.api import routes_jwks
from app.api.router import api_router
from app.auth.access import AuthRuntime, DeviceFlowRequired, enforce_access
from app.core.auth_config import load_auth_config
from app.core.config import get_settings
from app.core.errors import Unauthenticated, register_exception_handlers
from app.core.logging import configure_logging
from app.services.deps import (
    get_background_verifier,
    get_namespace_registry,
    get_token_issuer,
)
from app.services.token_issuer import JwksProvider


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Shutdown only. Uvicorn stops accepting, finishes the open requests
    (milliseconds now that /complete no longer waits on OSDF), then runs this:
    background verifications get UPLOAD_VERIFY_DRAIN_SECONDS to finish and are
    cancelled after that -- their rows stay 'uploaded' for the sweeper. Keep
    the drain inside docker's stop grace (10s default) or SIGKILL wins."""
    yield
    await get_background_verifier().drain(get_settings().upload_verify_drain_seconds)
    await app.state.auth.aclose()


def create_app() -> FastAPI:
    configure_logging()
    # Fail fast: TOKEN_ISSUER_IMPL=pelican/inprocess cannot mint without a valid
    # namespace registry. Loading here (not lazily on the first upload) turns a
    # bad file into a container that never becomes healthy instead of a 503
    # storm to OSPool jobs. Cached, so get_token_issuer() below reuses it.
    get_namespace_registry()
    # Same reasoning for the access policy: auth.yaml is mandatory, and a
    # missing or invalid file raises here. Identity-provider discovery is NOT
    # done at startup (it is fetched on first use), so a CILogon outage cannot
    # stop the api from restarting.
    auth = AuthRuntime(load_auth_config(get_settings().auth_config_file))
    # One dependency for every route: who is calling, which tier of the
    # route's auth.yaml entry admits them, and that tier's limits.
    app = FastAPI(
        title="af3-cache", version="0.1.0", lifespan=_lifespan,
        dependencies=[Security(enforce_access)],
    )
    app.state.auth = auth
    register_exception_handlers(app)

    @app.exception_handler(DeviceFlowRequired)
    async def _device_flow_unsupported(_: Request, exc: DeviceFlowRequired) -> JSONResponse:
        # Routers built with PolicyRoute catch this and run the login. Reaching
        # this handler means an auth.yaml entry asks for a device login on a
        # route that cannot hold one; answer as "authentication required".
        err = Unauthenticated(
            "Authentication required.", headers={"WWW-Authenticate": "Bearer"}
        )
        return JSONResponse(status_code=401, content=err.body(), headers=err.headers)
    # CORS is owned HERE, not at the edge: the Caddyfile deliberately sets no
    # Access-Control-* headers, because Caddy's `header` directive REPLACES the
    # upstream value and would silently widen this allowlist back to "*".
    # Only the OSG web front-ends need cross-origin access, and only to the
    # unauthenticated reads (/v1/stats, /v1/query). Content-Type is the only
    # header they send — /v1/uploads/* and /v1/admin/* are credentialed and are
    # not browser-facing, so X-API-Key/Authorization stay off this list; a
    # preflight that asks for them is refused. OSPool jobs send no Origin
    # header at all, so none of this touches them.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "https://osg-htc.org",
            "https://www.osg-htc.org",
            "https://opensciencegrid.org",
            "https://www.opensciencegrid.org",
        ],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
        # Readable by the portal pages on anonymous /v1/query answers.
        expose_headers=["X-Access-Hint", "X-Access-Hint-Url", "X-RateLimit-Remaining"],
    )
    # One log line per request (who, credential, tier, limits, cache outcome).
    # Added before MetricsMiddleware so it sits just inside it; both are
    # outside CORS and see every request.
    from app.core.middleware import AccessLogMiddleware

    app.add_middleware(AccessLogMiddleware)
    # Prometheus instrumentation. Added AFTER CORSMiddleware, and Starlette's
    # add_middleware PREPENDS, so this ends up OUTERMOST -- it therefore times
    # the complete request and also sees preflights CORS rejects (those never
    # reach the router, so they are recorded as "<unmatched>").
    #
    # When disabled the middleware is not added to the stack at all and the
    # endpoint is not mounted -- not "present but inert".
    if get_settings().metrics_enabled:
        from prometheus_client import (
            CONTENT_TYPE_LATEST,
            REGISTRY,
            generate_latest,
        )

        from app.core.metrics import DbPoolCollector
        from app.core.middleware import MetricsMiddleware

        app.add_middleware(MetricsMiddleware)
        REGISTRY.register(DbPoolCollector())

        # include_in_schema=False: not part of the public contract, and it keeps
        # /metrics out of /openapi.json and /docs.
        @app.get("/metrics", include_in_schema=False)
        async def metrics() -> Response:
            return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    app.include_router(api_router)
    # Conditional: only publish JWKS when we are the issuer (self-signing).
    if isinstance(get_token_issuer(), JwksProvider):
        app.include_router(routes_jwks.router)
    # After every router is mounted: each route must be covered by an
    # auth.yaml entry and each entry must match a route, or startup fails.
    auth.bind(app)
    return app


app = create_app()
