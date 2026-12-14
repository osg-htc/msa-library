"""Prometheus metrics.

SINGLE-PROCESS ASSUMPTION
------------------------
The Dockerfile CMD is `uvicorn app.main:app` with NO `--workers`, so there is
exactly one process and the default global REGISTRY is correct. If anyone ever
adds `--workers N`, /metrics silently starts returning ONE RANDOM WORKER'S view
of the world -- counters will appear to jump backwards and rates will be wrong.
Fixing that needs PROMETHEUS_MULTIPROC_DIR + multiprocess.MultiProcessCollector.

NAMING
------
Everything is prefixed `af3cache_` to match what postgres-exporter already emits
(af3cache_entries_count, af3cache_a3m_bytes, ...), so `{__name__=~"af3cache_.*"}`
finds the whole system. Renaming a metric orphans its history -- don't.

WHAT LIVES WHERE
----------------
DB-shaped facts (row counts, storage totals) come from postgres-exporter's
custom queries, NOT from here: GET /v1/stats is 8 scalar subqueries over a
465k-row table and must never run on a scrape. This module holds only
request-shaped and subprocess-shaped facts the app alone can see.

CONTRACT
--------
Every recorder below is best-effort and swallows its own exceptions.
Instrumentation must never be able to fail a request. This mirrors the existing
house style -- see the SAVEPOINT-wrapped query_metrics bump in
app/api/routes_query.py, which the comment there explains at length.
"""

from __future__ import annotations

import logging

from prometheus_client import Counter, Gauge, Histogram

log = logging.getLogger("af3cache.metrics")

# Buckets run out to 120s on purpose: the long tail is the admin surface
# (/v1/admin/ingest verifying inline, the sweeper run), not ordinary API
# latency. /v1/uploads/{id}/complete answers in milliseconds now; the
# `pelican object get` time it used to carry lives in
# af3cache_upload_verify_seconds.
_REQ_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)
# OSDF fetches are whole-object downloads; seconds-to-minutes is normal.
_FETCH_BUCKETS = (0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600)

# --- HTTP -------------------------------------------------------------------
# `route` is ALWAYS a route TEMPLATE ("/v1/uploads/{ingestion_id}/complete"),
# never a raw path. There are 423k+ ingestion ids; one series each would dwarf
# the entire rest of the stack. Unrouted requests collapse to "<unmatched>" so
# internet background noise (/wp-login.php, /.env, ...) cannot mint series.
HTTP_REQUESTS = Counter(
    "af3cache_http_requests_total",
    "HTTP requests by method, route template and status code.",
    ["method", "route", "status"],
)
HTTP_DURATION = Histogram(
    "af3cache_http_request_duration_seconds",
    "HTTP request duration by method and route template.",
    ["method", "route"],
    buckets=_REQ_BUCKETS,
)

# --- application errors -----------------------------------------------------
# Labelled by AppError.code, which already exists as a closed set:
# osdf_unavailable, token_issuance_failed, upload_too_large, source_not_enabled,
# ingestion_not_found, already_cached. Before this, AppErrors were logged
# NOWHERE -- a 503 storm was completely invisible.
APP_ERRORS = Counter(
    "af3cache_app_errors_total",
    "Typed application errors by AppError.code.",
    ["code"],
)

# --- cache effectiveness ----------------------------------------------------
QUERY_SEQUENCES = Counter(
    "af3cache_query_sequences_total",
    "Sequences looked up across all /v1/query requests (hit-ratio denominator).",
)
QUERY_HITS = Counter(
    "af3cache_query_hits_total",
    "Sequences that returned at least one hit (hit-ratio numerator).",
)
# /v1/query has no DB row/status like an ingestion -- it's one read + a
# best-effort metrics bump. This is the only signal for "requests currently
# being handled" (vs. HTTP_DURATION, which only reports after a request ends).
QUERY_INFLIGHT = Gauge(
    "af3cache_query_inflight",
    "Requests to /v1/query currently being handled.",
)

# --- OSDF verify ------------------------------------------------------------
OSDF_FETCH = Counter(
    "af3cache_osdf_fetch_total",
    "OSDF object fetches by outcome.",
    ["result"],  # ok | error | too_large | queue_timeout | cli_missing
)
OSDF_FETCH_SECONDS = Histogram(
    "af3cache_osdf_fetch_seconds",
    "Duration of `pelican object get`.",
    buckets=_FETCH_BUCKETS,
)
# THE POINT OF THESE TWO: asyncio.timeout() in OsdfClient.fetch covers only the
# semaphore acquire, NOT the fetch itself. A hung `pelican object get` holds a
# slot forever. inflight pinned at verify_concurrency with a zero fetch rate is
# the exact signature of that bug, and is otherwise completely unobservable.
OSDF_INFLIGHT = Gauge(
    "af3cache_osdf_verify_inflight",
    "Fetches currently running (compare against verify_concurrency).",
)
OSDF_WAITING = Gauge(
    "af3cache_osdf_verify_waiting",
    "Callers queued waiting for a verify slot.",
)

# --- token issuance ---------------------------------------------------------
# If minting stops succeeding, no OSPool job can upload anything -- and
# /healthz still reports ok. Shared by the pelican issuer (`pelican token
# create`: no timeout, no retry) and the inprocess issuer (PyJWT signing).
TOKEN_ISSUE = Counter(
    "af3cache_token_issue_total",
    "Write-token issuance attempts by outcome.",
    # ok | not_configured | cli_missing | nonzero_exit | empty_output (pelican)
    # | sign_error (inprocess)
    ["result"],
)
TOKEN_ISSUE_SECONDS = Histogram(
    "af3cache_token_issue_seconds",
    "Duration of one write-token mint (pelican token create or in-process signing).",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)

# --- namespace capacity gate ------------------------------------------------
# Static facts from the namespace registry (YAML) plus the gate's own verdict.
# Bytes actually used per namespace come from postgres-exporter
# (af3cache_namespace_used_bytes, deploy/jetstream2/monitoring/postgres_queries.yaml)
# per the DB-shaped-facts rule above; Grafana joins the two on `namespace`.
NAMESPACE_CAPACITY_BYTES = Gauge(
    "af3cache_namespace_capacity_bytes",
    "Configured capacity of the OSDF namespace (decimal TB * 1e12).",
    ["namespace"],
)
NAMESPACE_MIN_HEADROOM_PCT = Gauge(
    "af3cache_namespace_min_headroom_pct",
    "Headroom percentage at or below which the namespace stops accepting new uploads.",
    ["namespace"],
)
NAMESPACE_ENABLED = Gauge(
    "af3cache_namespace_enabled",
    "1 if the namespace is enabled for new uploads in the registry, else 0.",
    ["namespace"],
)
NAMESPACE_ACCEPTING = Gauge(
    "af3cache_namespace_accepting",
    "1 if the capacity gate currently lets new uploads into the namespace, else 0.",
    ["namespace"],
)

# --- background upload verify ------------------------------------------------
# POST /v1/uploads/{id}/complete answers at once; the fetch+verify+publish runs
# as an asyncio task afterwards (app/services/upload_verifier.py). Outcomes:
# published | rejected | unverified (OSDF unavailable / queue timeout, row left
# 'uploaded' for the sweeper) | error (unexpected exception, same) | cancelled
# (shutdown drain) | not_scheduled (task could not be created). The HTTP
# histogram no longer sees any of this time, so it gets its own series.
UPLOAD_VERIFY = Counter(
    "af3cache_upload_verify_total",
    "Background verifications after an upload-complete callback, by outcome.",
    ["outcome"],
)
UPLOAD_VERIFY_SECONDS = Histogram(
    "af3cache_upload_verify_seconds",
    "Wall time of one background verification (fetch through publish).",
    buckets=_FETCH_BUCKETS,
)
UPLOAD_VERIFY_INFLIGHT = Gauge(
    "af3cache_upload_verify_inflight",
    "Background verifications currently running or queued for a fetch slot.",
)

# --- abandoned-ingestion sweeper -------------------------------------------
# Cron-driven (POST /v1/admin/maintenance/sweep-ingestions). Outcomes per row:
# published | rejected_verify | unverified | expired | expiries_held | error.
INGESTION_SWEEP = Counter(
    "af3cache_ingestion_sweep_total",
    "Abandoned-ingestion sweeper outcomes per row.",
    ["outcome"],
)
INGESTION_SWEEP_RUN_SECONDS = Histogram(
    "af3cache_ingestion_sweep_run_seconds",
    "Wall time of one sweeper run.",
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200),
)

# --- classifier -------------------------------------------------------------
# DiamondClassifier returns UNCLASSIFIED on EVERY failure path and never raises,
# so a broken diamond is invisible over HTTP. This separates "no hit" (a real
# answer) from "binary missing / timed out / crashed" (a broken deployment).
CLASSIFY = Counter(
    "af3cache_classify_total",
    "Classification attempts by outcome.",
    ["result"],  # hit | unclassified | empty_input | binary_missing | timeout
                 # | nonzero_exit
)
CLASSIFY_SECONDS = Histogram(
    "af3cache_classify_seconds",
    "Duration of `diamond blastp`.",
    buckets=(0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 60),
)

# --- similarity search (mmseqs2) --------------------------------------------
# The exact-match hit ratio above deliberately does NOT count similarity hits;
# this is where they show up. `result` separates a genuine no-neighbour answer
# from a broken deployment (binary missing / timeout / queue full).
SIMILARITY = Counter(
    "af3cache_similarity_total",
    "Similarity searches by outcome.",
    ["result"],  # hit | no_hit | empty_targets | disabled | queue_timeout
                 # | binary_missing | timeout | nonzero_exit | parse_error
                 # | db_missing
)
SIMILARITY_SECONDS = Histogram(
    "af3cache_similarity_seconds",
    "End-to-end duration of one similarity search (incl. ephemeral build).",
    buckets=_FETCH_BUCKETS,
)
SIMILARITY_STAGE_SECONDS = Histogram(
    "af3cache_similarity_stage_seconds",
    "Duration of one mmseqs/dump stage inside a similarity search or build.",
    ["stage"],  # dump | createdb | createindex | search | convertalis | version
    buckets=_FETCH_BUCKETS,
)
# Same rationale as OSDF_INFLIGHT/OSDF_WAITING: the queue timeout covers only
# the semaphore acquire, so a hung mmseqs pins inflight at max_concurrent.
SIMILARITY_INFLIGHT = Gauge(
    "af3cache_similarity_inflight",
    "Similarity searches currently running (compare against max_concurrent).",
)
SIMILARITY_WAITING = Gauge(
    "af3cache_similarity_waiting",
    "Callers queued waiting for a similarity slot.",
)
SIMILARITY_BUILD = Counter(
    "af3cache_similarity_build_total",
    "Nightly/delta similarity database builds by outcome.",
    ["build_type", "result"],  # ok | failed | disabled | in_progress
)
SIMILARITY_BUILD_SECONDS = Histogram(
    "af3cache_similarity_build_seconds",
    "Duration of a nightly/delta similarity database build.",
    ["build_type"],
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600),
)

# --- inbound auth (CILogon / auth.yaml) ---------------------------------------
# `route` is the route TEMPLATE; `tier` is the tier's index within its entry
# (or "none"). Never label by sub, requester, IP or token hash: unbounded.
AUTH = Counter(
    "af3cache_auth_total",
    "Credential checks by credential type and outcome.",
    # method: bearer | device | api_key | admin_key | none
    # result: ok | rejected | forbidden | idp_unavailable | would_reject
    ["method", "result"],
)
ACCESS_TIER = Counter(
    "af3cache_access_tier_total",
    "Requests admitted, by route template and the tier that admitted them.",
    ["route", "tier"],
)
RATE_LIMIT = Counter(
    "af3cache_rate_limit_total",
    "Rate-limit decisions by route template, tier and outcome.",
    ["route", "tier", "result"],  # allowed | limited | would_limit (monitor mode)
)
CONCURRENCY_REJECT = Counter(
    "af3cache_concurrency_reject_total",
    "Requests refused (or, in monitor mode, that would be) by a concurrency cap.",
    ["route", "tier"],
)
TOKEN_CACHE = Counter(
    "af3cache_token_cache_total",
    "Inbound token cache lookups by outcome.",
    # hit | miss | revalidated | rejected | negative_hit | stale_served
    # | expired | unavailable | aud_mismatch | iss_mismatch
    ["result"],
)
TOKEN_CACHE_ENTRIES = Gauge(
    "af3cache_token_cache_entries",
    "Entries currently held in the inbound token cache (negative ones included).",
)
IDP_REQUESTS = Counter(
    "af3cache_idp_requests_total",
    "Outbound requests to the identity provider by endpoint and outcome.",
    # endpoint: discovery | userinfo | device_authorization | token
    # result:   ok | rejected | unavailable
    ["endpoint", "result"],
)
DEVICE_FLOW = Counter(
    "af3cache_device_flow_total",
    "Server-run device logins by outcome.",
    # started | approved | denied | expired | timeout | disconnected
    # | capped | idp_unavailable | idp_rejected (our client was refused)
    ["result"],
)
DEVICE_FLOW_PENDING = Gauge(
    "af3cache_device_flow_pending",
    "Device logins currently waiting for a human (held connections).",
)

# --- in-flight alignment claims ---------------------------------------------
# Best-effort feature (app/services/in_flight_service.py). Open-claim COUNTS are
# DB-shaped and come from postgres-exporter (af3cache_in_flight_claims_count);
# these are the request-shaped facts.
IN_FLIGHT_CLAIMS = Counter(
    "af3cache_in_flight_claims_total",
    "In-flight claim lifecycle events.",
    ["event"],  # created | heartbeat | released | closed | pruned
)
# Any nonzero rate here means in-flight information is being dropped (the
# query / upload it rode on still succeeded). op: lookup | claim | heartbeat
# | release | close.
IN_FLIGHT_ERRORS = Counter(
    "af3cache_in_flight_errors_total",
    "In-flight operations that failed or timed out and were skipped.",
    ["op"],
)
# Claim start -> upload request: how long the alignment took to compute.
IN_FLIGHT_CLOSE_AGE_SECONDS = Histogram(
    "af3cache_in_flight_claim_age_at_close_seconds",
    "Age of an in-flight claim when its upload request closed it.",
    buckets=(60, 300, 900, 1800, 3600, 7200, 14400, 28800, 43200, 86400),
)


def _safe(fn):
    """Wrap a recorder so instrumentation can never raise into a request path."""

    def wrapper(*args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 - deliberate: metrics must not break requests
            log.warning("metrics: %s failed", fn.__name__, exc_info=True)

    wrapper.__name__ = fn.__name__
    return wrapper


@_safe
def record_request(
    method: str, route: str, status: int, seconds: float, *, observe_duration: bool = True
) -> None:
    HTTP_REQUESTS.labels(method=method, route=route, status=str(status)).inc()
    # A held device login is minutes of a human reading a web page, not
    # request latency: it is counted above but kept out of the histogram, or
    # every p95 panel and latency alert would follow login behaviour.
    if observe_duration:
        HTTP_DURATION.labels(method=method, route=route).observe(seconds)


@_safe
def record_app_error(code: str) -> None:
    APP_ERRORS.labels(code=code).inc()


@_safe
def record_query(sequences: int, hits: int) -> None:
    QUERY_SEQUENCES.inc(sequences)
    QUERY_HITS.inc(hits)


@_safe
def record_osdf_fetch(result: str, seconds: float | None = None) -> None:
    OSDF_FETCH.labels(result=result).inc()
    if seconds is not None:
        OSDF_FETCH_SECONDS.observe(seconds)


@_safe
def record_token_issue(result: str, seconds: float | None = None) -> None:
    TOKEN_ISSUE.labels(result=result).inc()
    if seconds is not None:
        TOKEN_ISSUE_SECONDS.observe(seconds)


@_safe
def record_namespace_state(
    namespace: str,
    *,
    capacity_bytes: int,
    min_headroom_pct: float,
    enabled: bool,
    accepting: bool,
) -> None:
    NAMESPACE_CAPACITY_BYTES.labels(namespace=namespace).set(capacity_bytes)
    NAMESPACE_MIN_HEADROOM_PCT.labels(namespace=namespace).set(min_headroom_pct)
    NAMESPACE_ENABLED.labels(namespace=namespace).set(1 if enabled else 0)
    NAMESPACE_ACCEPTING.labels(namespace=namespace).set(1 if accepting else 0)


@_safe
def record_upload_verify(outcome: str, seconds: float | None = None) -> None:
    UPLOAD_VERIFY.labels(outcome=outcome).inc()
    if seconds is not None:
        UPLOAD_VERIFY_SECONDS.observe(seconds)


@_safe
def record_upload_verify_inflight(delta: int) -> None:
    UPLOAD_VERIFY_INFLIGHT.inc(delta)


@_safe
def record_ingestion_sweep(outcome: str, n: int = 1) -> None:
    if n:
        INGESTION_SWEEP.labels(outcome=outcome).inc(n)


@_safe
def record_ingestion_sweep_run(seconds: float) -> None:
    INGESTION_SWEEP_RUN_SECONDS.observe(seconds)


@_safe
def record_in_flight(event: str, n: int = 1) -> None:
    if n:
        IN_FLIGHT_CLAIMS.labels(event=event).inc(n)


@_safe
def record_in_flight_error(op: str) -> None:
    IN_FLIGHT_ERRORS.labels(op=op).inc()


@_safe
def record_in_flight_close_age(seconds: float) -> None:
    IN_FLIGHT_CLOSE_AGE_SECONDS.observe(max(seconds, 0.0))


@_safe
def record_classify(result: str, seconds: float | None = None) -> None:
    CLASSIFY.labels(result=result).inc()
    if seconds is not None:
        CLASSIFY_SECONDS.observe(seconds)


@_safe
def record_similarity(result: str, seconds: float | None = None) -> None:
    SIMILARITY.labels(result=result).inc()
    if seconds is not None:
        SIMILARITY_SECONDS.observe(seconds)


@_safe
def record_similarity_stage(stage: str, seconds: float) -> None:
    SIMILARITY_STAGE_SECONDS.labels(stage=stage).observe(seconds)


@_safe
def record_similarity_build(
    build_type: str, result: str, seconds: float | None = None
) -> None:
    SIMILARITY_BUILD.labels(build_type=build_type, result=result).inc()
    if seconds is not None:
        SIMILARITY_BUILD_SECONDS.labels(build_type=build_type).observe(seconds)


@_safe
def record_auth(method: str, result: str) -> None:
    AUTH.labels(method=method, result=result).inc()


@_safe
def record_access_tier(route: str, tier: int | None) -> None:
    ACCESS_TIER.labels(route=route, tier="none" if tier is None else str(tier)).inc()


@_safe
def record_rate_limit(route: str, tier: int | None, result: str) -> None:
    RATE_LIMIT.labels(
        route=route, tier="none" if tier is None else str(tier), result=result
    ).inc()


@_safe
def record_concurrency_reject(route: str, tier: int | None) -> None:
    CONCURRENCY_REJECT.labels(route=route, tier="none" if tier is None else str(tier)).inc()


@_safe
def record_token_cache(result: str) -> None:
    TOKEN_CACHE.labels(result=result).inc()


@_safe
def set_token_cache_entries(n: int) -> None:
    TOKEN_CACHE_ENTRIES.set(n)


@_safe
def record_idp_request(endpoint: str, result: str) -> None:
    IDP_REQUESTS.labels(endpoint=endpoint, result=result).inc()


@_safe
def record_device_flow(result: str) -> None:
    DEVICE_FLOW.labels(result=result).inc()


@_safe
def record_device_flow_pending(delta: int) -> None:
    DEVICE_FLOW_PENDING.inc(delta)


class DbPoolCollector:
    """Reports SQLAlchemy pool occupancy at scrape time.

    A collector rather than a Gauge-with-callbacks because the pool is authoritative
    and there is nothing to update on a schedule -- we just read it when asked.

    Deliberately does NOT call get_engine(): that would CREATE the engine on the
    first scrape, defeating the lazy construction in app/db/base.py and opening a
    connection pool on a box that might only be serving /metrics. If no request has
    built the engine yet, this reports nothing, which is the honest answer.

    Compare af3cache_db_pool_checked_out against size + overflow: the pool is
    configured pool_size=20, max_overflow=40, so saturation is 60.
    """

    def collect(self):  # noqa: ANN201 - prometheus_client protocol
        from prometheus_client.core import GaugeMetricFamily

        try:
            from app.db import base as _base

            engine = _base._engine  # noqa: SLF001 - intentional: do not instantiate
            if engine is None:
                return
            pool = engine.sync_engine.pool
            checked_out = pool.checkedout()
            size = pool.size()
            overflow = pool.overflow()
        except Exception:  # noqa: BLE001 - a scrape must never raise
            log.warning("metrics: DbPoolCollector failed", exc_info=True)
            return

        g = GaugeMetricFamily(
            "af3cache_db_pool_checked_out",
            "Connections currently checked out of the SQLAlchemy pool.",
        )
        g.add_metric([], checked_out)
        yield g
        g = GaugeMetricFamily(
            "af3cache_db_pool_size", "Configured pool size (excludes overflow)."
        )
        g.add_metric([], size)
        yield g
        # CAREFUL: SQLAlchemy initialises _overflow to (0 - pool_size) and
        # increments it per connection CREATED, so overflow() is
        # (connections_created - pool_size). It is NEGATIVE until the pool has
        # grown to pool_size -- e.g. -19 with pool_size=20 means ONE connection
        # exists, not "negative nineteen overflow". Only values above 0 are
        # genuine overflow connections.
        g = GaugeMetricFamily(
            "af3cache_db_pool_overflow",
            "SQLAlchemy overflow counter: connections created minus pool_size. "
            "Negative until the pool has grown to pool_size; >0 means true overflow.",
        )
        g.add_metric([], overflow)
        yield g
        # The number most people actually want: connections currently open.
        g = GaugeMetricFamily(
            "af3cache_db_pool_connections",
            "Connections currently open (pool_size + overflow counter). "
            "Saturation is pool_size + max_overflow = 60.",
        )
        g.add_metric([], size + overflow)
        yield g
