"""Application settings.

Env vars are the floor/default. Operationally-tuned values (max upload size,
token TTL, namespace template, enabled sources) can be overridden at runtime by
`app_settings` rows via SettingsService. API keys live ONLY here (env), never in
the DB, never logged.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Database (Supabase service-role / direct Postgres DSN; bypasses RLS by design)
    database_url: str = "postgresql+asyncpg://af3:af3@localhost:5432/af3cache"

    # Job auth: comma-separated set of accepted API keys (rotation-friendly).
    # Kept during the JWT migration window — /v1/uploads/* accepts EITHER a
    # valid API key OR a valid WLCG bearer token. Torn down once jobs migrate.
    api_keys: str = "dev-key-change-me"
    admin_api_key: str | None = None

    # Inbound WLCG-profile JWT (SciToken) auth for /v1/uploads/* (see
    # app/core/scitokens.py). Static pinned key, no issuer discovery.
    #   trusted_issuers            comma-separated `iss` allowlist (empty = deny)
    #   token_bearer_audience      required `aud` value the token must carry
    #   upload_required_scope      WLCG <action>:<path> the token must grant
    #   jwt_allowed_algs           signature alg allowlist (ES256 only for now)
    #   jwt_public_key_file        PEM or JWKS file; unset/unreadable = JWT off
    #   jwt_clock_skew_seconds     symmetric drift tolerance (nbf/iat/exp)
    #   jwt_allowed_past_exp_seconds  one-sided grace ACCEPTING tokens N seconds
    #                              past a genuine exp (default 0 = strict)
    trusted_issuers: str = ""
    token_bearer_audience: str = "https://af3-library.osg-htc.org"
    upload_required_scope: str = "write:/community-contributed"
    jwt_allowed_algs: str = "ES256"
    jwt_public_key_file: str | None = None
    jwt_clock_skew_seconds: int = 60
    jwt_allowed_past_exp_seconds: int = 0

    # Token issuer: inprocess (prod: sign the WLCG JWT in process with the
    # registry key) | pelican (prod fallback: `pelican token create`) | local
    # (self-sign, dev) | stub (tests) | dryrun | oauth2 (v0.2)
    token_issuer_impl: str = "pelican"
    token_issuer_url: str = "https://af3-cache.local/"
    token_audience: str = "https://osdf-origin.example/"
    token_kid: str = "af3-cache-v1"
    token_signing_key: str | None = None
    token_signing_key_file: str | None = None
    pelican_token_binary: str = "pelican"
    # `pelican` issuer (TOKEN_ISSUER_IMPL=pelican): per upload the API runs
    #   pelican token create <object_uri> --write --issuer <issuer>
    #       --scope-path <path-sans-namespace> -k <private_key> --lifetime <ttl>
    # issuer / key / capacity come from the namespace registry below, one entry
    # per OSDF namespace (store). pelican still queries the OSDF director before
    # signing (10 s cap); --issuer + --scope-path only make a director failure
    # non-fatal. `inprocess` signs the identical token from the same registry
    # entry with no network at all.
    #
    # Namespace registry (YAML). REQUIRED when TOKEN_ISSUER_IMPL is pelican or
    # inprocess and validated at app construction (a bad file, or for inprocess
    # an unparseable / non-P-256 key, stops the container). Optional
    # otherwise: dryrun logs the same argv from it when present, and the
    # {namespace} pick for uploads uses its enabled entries.
    # Format: deploy/jetstream2/namespaces.yaml.example
    pelican_namespaces_file: str = "/etc/af3cache/namespaces.yaml"
    # How long the per-namespace usage snapshot (bytes on each store, for the
    # capacity gate) is cached in-process before it is re-queried.
    namespace_usage_ttl_seconds: int = 60

    # OSDF client (upload-complete fetch+verify, reaper object rm).
    osdf_client_impl: str = "pelican"  # pelican | dryrun | stub
    # pelican CLI used for `object get`/`object rm` (needs OSDF read creds, and
    # write/delete creds for the reaper). Usually the same binary as
    # pelican_token_binary; both must exist INSIDE the api container.
    osdf_pelican_binary: str = "pelican"
    # Cap on concurrent pelican `object get` subprocesses (directread is heavy
    # on the origin and each verify holds CPU + a /tmp file). Verification runs
    # in the background after a /complete callback; excess verifies queue at
    # the semaphore, and one that waits longer than verify_queue_timeout_seconds
    # is logged and left 'uploaded' for the abandoned-ingestion sweeper to
    # retry (the job already got its answer).
    verify_concurrency: int = 4
    verify_queue_timeout_seconds: float = 60.0
    # HTTP status of the immediate /complete answer. 202 is the honest code
    # for "accepted, verifying in the background"; it stays 200 until the
    # out-of-repo OSPool job wrapper is published with 202 handling.
    upload_complete_async_status_code: int = 200
    # On shutdown the lifespan hook waits this long for in-flight background
    # verifications before cancelling them (rows stay 'uploaded'; the sweeper
    # finishes them). Must fit inside docker's stop grace (default 10s) together
    # with uvicorn's own request drain.
    upload_verify_drain_seconds: float = 8.0

    @field_validator("upload_complete_async_status_code")
    @classmethod
    def _accepted_status_code(cls, v: int) -> int:
        # Fail fast at startup: anything else would silently change the
        # contract every OSPool job wrapper is coded against.
        if v not in (200, 202):
            raise ValueError("UPLOAD_COMPLETE_ASYNC_STATUS_CODE must be 200 or 202")
        return v

    # Sequence classifier (verify pipeline adds species + query_name):
    # `noop` (default; everything Unclassified — keeps the pipeline working
    # without diamond installed), `stub` (tests), `diamond` (real blastp).
    classifier_impl: str = "noop"
    diamond_binary: str = "diamond"
    diamond_db: str | None = None
    diamond_timeout_seconds: float = 60.0
    # Match the DiamondClassifier command — diamond enforces id+coverage at
    # the source; we re-check evalue strictly less than the threshold.
    diamond_id_threshold: float = 99.99
    diamond_query_cover: float = 100.0
    diamond_evalue_threshold: float = 0.0005

    # --- MMseqs2 similarity search (POST /v2/query similarity_search=true) ---
    # Opt-in neighbour lookup after an exact miss. All env-only (no
    # app_settings override). See app/services/similarity/.
    similarity_search_enabled: bool = True
    # ephemeral: dump msa_sequences + build + index + search per request, then
    #            delete the workspace (active by default).
    # snapshot:  search the indexed nightly generation + the unindexed hot delta
    #            under similarity_db_root (built by the admin build endpoints).
    similarity_db_mode: str = "ephemeral"
    similarity_db_root: str = "/var/lib/af3cache/similarity"
    # Parent for per-request ephemeral workspaces; None = system temp dir.
    similarity_tmp_root: str | None = None
    # Run `mmseqs createindex` on the per-request ephemeral target. Spec
    # default; flip to false if benchmarks show search-time indexing is cheaper
    # at the current table size.
    similarity_ephemeral_index: bool = True
    similarity_mmseqs_binary: str = "mmseqs"
    similarity_mmseqs_threads: int = 4
    similarity_mmseqs_prefilter_mode: int = 1
    similarity_mmseqs_alignment_mode: int = 3
    similarity_mmseqs_max_candidates: int = 300  # --max-seqs
    # Passed to createindex + search when set (e.g. "1G"); bounds mmseqs RAM
    # inside the container's mem_limit.
    similarity_mmseqs_split_memory_limit: str | None = None
    similarity_mmseqs_timeout_seconds: float = 300.0  # per step, request path
    similarity_build_timeout_seconds: float = 3600.0  # per step, builders
    # Thresholds a hit must meet. Identity is 0-100, coverages are 0-1 and are
    # enforced SEPARATELY (query->target and target->query).
    similarity_min_percent_identity: float = 90.0
    similarity_min_query_coverage: float = 0.9
    similarity_min_target_coverage: float = 0.9
    similarity_max_hits: int = 5
    # Bounded concurrency for similarity searches (each ephemeral search dumps
    # the whole active table and runs mmseqs). A semaphore, not a lock:
    # workspaces stay independent. Excess callers wait up to the queue timeout
    # then get 503 similarity_unavailable. 0 = unlimited.
    similarity_max_concurrent: int = 4
    similarity_queue_timeout_seconds: float = 30.0
    # Snapshot-mode builders. Both DISABLED by default; the admin endpoints
    # return 409 similarity_build_disabled until these are true.
    similarity_nightly_build_enabled: bool = False
    similarity_nightly_retention_minutes: int = 60
    similarity_delta_build_enabled: bool = False
    similarity_delta_refresh_minutes: int = 60  # cron cadence; reported by /status
    similarity_delta_retention_minutes: int = 60

    # --- NR BLAST reclassification export ---------------------------------
    # GET /v1/admin/classification/pending.fa never exports sequences shorter
    # than this (aa); peptides below it get no meaningful NR hit. Overridable
    # per request with ?min_length=.
    reclass_export_min_length: int = 30
    # Remote NR-BLAST box the api talks to over ssh/scp for
    # POST /v1/admin/classification/jobs/submit and .../poll. The container
    # needs openssh-client (in the image) plus a dedicated key and a pinned
    # known_hosts file mounted read-only (docker-compose.api.yml). Tool paths
    # are absolute because ~/.local/bin is not on a non-interactive ssh PATH.
    reclass_remote: str = "exouser@149.165.171.231"
    reclass_remote_data_dir: str = "/media/volume/mmseq2-data"
    reclass_remote_submit: str = "/home/exouser/.local/bin/reclass-submit"
    reclass_remote_status: str = "/home/exouser/.local/bin/reclass-status"
    reclass_ssh_binary: str = "ssh"
    reclass_scp_binary: str = "scp"
    reclass_ssh_key_file: str | None = None  # None = ssh's default identities
    reclass_known_hosts_file: str | None = None  # None = accept-new into the default file
    reclass_ssh_timeout_seconds: float = 120.0
    reclass_scp_timeout_seconds: float = 600.0
    reclass_tmp_root: str | None = None  # where the export is staged before scp

    # Adjustable operational defaults (overridable via app_settings)
    max_upload_size_bytes: int = 104_857_600
    token_ttl_seconds: int = 1200
    # {namespace} is picked at random from the registry's enabled entries that
    # still have capacity headroom. The default hardcodes the single live store;
    # switch to osdf:///{namespace}/... once a second namespace exists.
    osdf_namespace_template: str = (
        "osdf:///af3-msa-library/community-contributed/{ingestion_id}.a3m"
    )
    reap_grace_hours: int = 12
    # Abandoned-ingestion sweeper (POST /v1/admin/maintenance/sweep-ingestions,
    # driven by helpers/sweep_ingestions.sh from cron). Every run re-attempts
    # completion of each pending/uploaded row older than sweep_min_age_minutes;
    # a row whose attempt does not complete it AND is older than
    # sweep_max_age_hours is rejected as "Expired - Upload unverifiable". All
    # four are per-call overridable in the request body.
    sweep_min_age_minutes: int = 30
    sweep_max_age_hours: int = 24
    sweep_default_limit: int = 50
    sweep_budget_seconds: int = 600
    # In-flight alignment claims (app/services/in_flight_service.py). Best
    # effort and informational: nothing else depends on them.
    #   in_flight_enabled               kill switch. False => queries skip the
    #                                   lookup, uploads skip the close-out and
    #                                   claim POSTs answer "not recorded".
    #   in_flight_max_age_hours         a claim that never heartbeats expires
    #                                   this long after it starts.
    #   in_flight_heartbeat_timeout_minutes
    #                                   each heartbeat moves the expiry to
    #                                   now + this.
    #   in_flight_statement_timeout_ms  cap on any in-flight SQL statement that
    #                                   runs inside a query/upload/claim request;
    #                                   on timeout the in-flight part is dropped
    #                                   and the main operation continues.
    # The two age settings are overridable via app_settings (PUT /v1/admin/config).
    in_flight_enabled: bool = True
    in_flight_max_age_hours: int = Field(default=24, gt=0, le=8760)
    in_flight_heartbeat_timeout_minutes: int = Field(default=60, gt=0, le=525_600)
    in_flight_statement_timeout_ms: int = Field(default=500, gt=0, le=60_000)
    # Coarsen the read-side last_accessed_at bump: only update when the stored
    # value is older than this, bounding write amplification on hot sequences.
    access_bump_granularity_seconds: int = 86_400

    # v0.2 OAuth2 client issuer (unused while token_issuer_impl=local)
    oauth2_token_url: str | None = None
    oauth2_client_id: str | None = None
    oauth2_client_secret: str | None = None
    oauth2_audience: str | None = None
    oauth2_scope_template: str = "storage.create:/{path} storage.modify:/{path}"

    # Prometheus /metrics. Blocked at the edge (the Caddyfile 404s /metrics and
    # /readyz); Prometheus scrapes api:8000 directly over the compose network.
    # Setting this false removes the middleware from the stack entirely and
    # unmounts the endpoint -- an instant kill switch that needs only a restart,
    # not a rebuild.
    metrics_enabled: bool = True

    app_name: str = Field(default="af3-cache", exclude=True)

    @property
    def api_key_set(self) -> set[str]:
        return {k.strip() for k in self.api_keys.split(",") if k.strip()}

    @property
    def admin_key(self) -> str:
        if self.admin_api_key:
            return self.admin_api_key
        return next(iter(self.api_key_set), "")

    @property
    def trusted_issuer_set(self) -> set[str]:
        return {i.strip() for i in self.trusted_issuers.split(",") if i.strip()}

    @property
    def jwt_allowed_alg_set(self) -> set[str]:
        return {a.strip() for a in self.jwt_allowed_algs.split(",") if a.strip()}



@lru_cache
def get_settings() -> Settings:
    return Settings()
