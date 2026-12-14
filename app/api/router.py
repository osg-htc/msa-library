"""Top-level router aggregation.

Routers are added per build phase. JWKS is mounted conditionally by the app
factory (only when the active TokenIssuer publishes a key set).
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api import (
    routes_admin,
    routes_auth_admin,
    routes_classification_admin,
    routes_device,
    routes_entries,
    routes_health,
    routes_in_flight,
    routes_ingestion,
    routes_query,
    routes_query_v2,
    routes_similarity_admin,
    routes_stats,
    routes_user,
)

api_router = APIRouter()
api_router.include_router(routes_health.router)
api_router.include_router(routes_stats.router)  # public, no auth
api_router.include_router(routes_query.router)
api_router.include_router(routes_query_v2.router)  # public; v1 + similarity opt-in
api_router.include_router(routes_ingestion.router)
api_router.include_router(routes_in_flight.router)  # best-effort claims
api_router.include_router(routes_device.router)  # token-less, rate-limited by IP
api_router.include_router(routes_entries.router)
api_router.include_router(routes_user.router)
api_router.include_router(routes_admin.router)
api_router.include_router(routes_auth_admin.router)
api_router.include_router(routes_similarity_admin.router)
api_router.include_router(routes_classification_admin.router)
