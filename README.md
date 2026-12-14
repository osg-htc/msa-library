# af3-cache

FastAPI + PostgreSQL API for the **AlphaFold3 MSA alignment cache**.

AF3 on CHTC/OSPool recomputes every protein chain's unpaired MSA from scratch
against ~750 GB of reference databases — hours per job, even for sequences
MSA'd thousands of times before. This service lets OSPool jobs **look up** a
pre-computed `unpairedMsa` by sequence and, on a miss, **contribute** their
freshly computed `.a3m` back into the cache safely.

It is the **server side**. The read-only job-side client is specified
separately in `tutorial-CHTC-AF3/plan.md` (a stdlib helper that talks to
Supabase PostgREST directly). This repo **reuses that schema verbatim** and
**adds the write-back ingestion pipeline** that the client plan deferred:
scoped OSDF write-token issuance, integrity + format verification, and
publishing community-contributed MSAs.

## Architecture

```
OSPool job ──HTTP──> FastAPI (this repo) ──> PostgreSQL 
                          │
                          ├─ TokenIssuer   (pelican token create)
                          ├─ OsdfClient    (pelican CLI)
                          ├─ A3mValidator  (lenient .a3m sniff)
                          └─ SimilarityService (mmseqs2; ephemeral | snapshot targets)
```

- `POST /v1/query` — sequence/hash → cached hits (OSDF URL + metadata) or
  `found:false`. Reads the `msa_cache_lookup` **view**, so contributed entries
  surface identically to OSG/GDM/etc.
- `POST /v2/query` — Functions similarly to `/v1/query`, but allows users to opt-in
  to similarity-based searching on a cache miss by passing `similarity_search = true`.
  **This route is still in development**. 
- `POST /v1/uploads/request` — declared size/sha → refuses oversize **before**
  minting a scoped, time-limited write token; creates a `pending` ingestion.
  507 `namespace_full` when every enabled OSDF namespace is within its
  capacity headroom (not retryable; see "Namespace registry").
- `GET /v1/admin/namespaces` — every configured OSDF namespace with usage,
  capacity, headroom and whether the capacity gate admits new uploads.
- `POST /v1/uploads/{id}/complete` — the job's "object is on the origin"
  callback. Parks the row as `uploaded` and answers **immediately** with
  `status: "uploaded - pending verification"` + `osdf_uri` (HTTP code from
  `UPLOAD_COMPLETE_ASYNC_STATUS_CODE`, 200 until the job wrapper accepts 202).
  A background task then fetches the object from OSDF, re-verifies sha256 +
  size + `.a3m` format + that the a3m's query hashes to the declared sequence,
  and publishes it as source **`Community Contributed - Cached`** (or rejects
  it, reason logged). A verify that cannot complete (OSDF down, no fetch slot
  within `VERIFY_QUEUE_TIMEOUT_SECONDS`, crash, restart) is logged and the row
  stays `uploaded` for the sweeper below — so a burst beyond
  `VERIFY_CONCURRENCY` now surfaces ≥ 30 min later instead of as a 503 the job
  retries. A repeat callback on a verified row returns the stored
  `available`/`rejected` verdict with HTTP 200 (the only poll there is).
- `POST /v1/in-flight/claims` — a job announces "I am about to compute this
  sequence's MSA" **before** it starts. Body `sequence` or `seq_hash` (exactly
  one) + `db_version`, optional `seq_length`, `requester`, `job_id`,
  `expected_duration_seconds`. Always 200 (422 only for a malformed body):
  returns the secret `in_flight_claim_id` (or `null` + a short `reason` when
  the claim could not be recorded) and `others`, the other open claims for the
  same sequence. Duplicates are allowed. See "In-flight claims".
- `POST /v1/in-flight/claims/{id}/heartbeat` — optional liveness ping; extends
  the claim's expiry, may set `status: "running"` /
  `expected_duration_seconds`. Always 200; `active: false` for an unknown or
  expired id.
- `DELETE /v1/in-flight/claims/{id}` — release a claim (job decided to wait, or
  failed). 204 always, also for an unknown id.
- `GET /v1/admin/in-flight/claims[?seq_hash=&include_expired=true]`,
  `DELETE /v1/admin/in-flight/claims/{id}` (204; 404 if unknown),
  `POST /v1/admin/maintenance/prune-in-flight` (body `{"dry_run": bool}` →
  `{dry_run, expired, deleted}`; cron, 15 min) — operator view of the claims
  table with every column, and the physical delete of expired claims.
- `GET /v1/stats` — public snapshot counts (entries, sequences, queries), no
  auth.
- `GET /.well-known/jwks.json` — public keys, mounted **only** while we
  self-sign (gone once the origin's OAuth2 issuer is used).
- `GET|PUT /v1/admin/config` — hot-adjustable max upload size, token TTL, OSDF
  namespace template, reap grace hours, in-flight claim max age / heartbeat
  timeout. Never returns/accepts API keys.
- `GET|PUT /v1/admin/sources` — list / toggle `msa_sources.enabled`
  (query visibility; the community source's flag also gates job uploads).
- `POST /v1/admin/maintenance/sweep-ingestions` — abandoned-upload sweeper
  (cron, 15 min): re-attempts every `pending`/`uploaded` ingestion older than
  30 min through verify+publish — also the retry path for background
  verifications that did not complete; still unverifiable past 24 h →
  `rejected` with reason `Expired - Upload unverifiable`. `dry_run` reports
  without acting.
- `POST /v1/admin/maintenance/run` — idle sweep + reaper (cron/scheduler hits
  this). Admin tier.
- `POST /v2/query` — **experimental**: `/v1/query` plus an opt-in
  `"similarity_search": true`. On an exact miss it runs an MMseqs2 search over
  every sequence with an active cache entry and returns near-identical
  neighbours (identity ≥ 90 %, query AND target coverage ≥ 0.9 by default)
  through the same metadata path. Similar results carry `match_type:
  "similar"` and a per-hit `similarity` block (`percent_identity` 0–100,
  `query_coverage`/`target_coverage` 0–1, alignment/query/target lengths,
  bitscore, evalue); `hit.seq_hash` is the neighbour's, `result.seq_hash` the
  query's. Exact hits gain only `match_type: "exact"`; misses are byte-identical
  to v1. Batch `seq_hashes` + the flag → 422. Merged back into v1 once proven.
- `GET /v1/admin/similarity/status`, `POST /v1/admin/similarity/nightly-build`,
  `POST /v1/admin/similarity/delta-refresh` — snapshot-mode target builders
  (indexed nightly generation + hot delta, atomic symlink promotion, retention).
  Implemented but **disabled** until `SIMILARITY_*_BUILD_ENABLED=true`; host
  cron drives them (`deploy/jetstream2/helpers/similarity_*.sh`). The default
  `SIMILARITY_DB_MODE=ephemeral` rebuilds the target per request instead.
- `POST /v1/admin/classification/jobs/submit` — NR-BLAST reclassification
  hand-off, on demand or from cron: exports every sequence with an active entry
  still marked `Pending Classification` (≥ `RECLASS_EXPORT_MIN_LENGTH` aa;
  body `{min_length?, max_length?, limit?}`), scp's it to the BLAST box, runs
  `reclass-submit` there over ssh and records the job. `POST …/jobs/poll`
  stores `reclass-status` for every QUEUED/RUNNING job (no ssh when none is
  active); `GET …/jobs[?active=true]` lists them;
  `GET …/pending.fa` is the export alone (`>{sequence_id}|{seq_hash}`).
  Results come back per sequence through `POST /v1/admin/reclassify`. The
  container needs the dedicated deploy key + pinned known_hosts mounts from
  `docker-compose.api.yml`; `helpers/reclassify_{export,poll}.sh` are curl
  wrappers for cron.
- `GET /v1/admin/auth/cache`, `POST /v1/admin/auth/cache/flush`,
  `POST /v1/admin/auth/cache/evict` — inspect, clear, or evict one identity
  from the in-memory inbound token cache (see "Access control").
- `GET /v1/entries` — browse and text-search entries, newest first,
  cursor-paginated: `q` (substring of name or species, or a hash prefix),
  `species`, `source`, `visibility`, `classified`. Same access as
  `/v1/query`; a signed-in caller also sees their own private entries.
  See `deploy/jetstream2/docs/private-entries.md`, "Browsing".
- `GET /v1/device/{user_code}` — state of a device login for the portal's
  device page: `{"status": "pending|approved|denied|expired|unknown"}`. No
  token, rate-limited per address, finished logins remembered for an hour.
- `POST /v1/device/{user_code}/reject` — the portal's device page cancels a
  device login that is waiting for approval. No token, always 204, can only
  cancel, rate-limited per address. With `device_flow.portal_base_url` set,
  device logins point people at `<portal>/device?code=<user_code>` first
  (`deploy/jetstream2/docs/auth.md`, "Interactive device login").
- `GET /healthz` — DB ping, no auth. `GET /v1/stats` is public too.

### Visibility

An entry is `public` (default) or `private`. `POST /v1/uploads/request` takes
an optional `visibility`; omitted means public, so existing clients are
unaffected. A private entry is returned only to its owner, the CILogon
identity (`sub`) that requested the upload; every other caller gets the
answer they would get if it did not exist, on exact queries, similarity
search and `/v1/stats`. The owner also gets their private entries as similar
hits (searched from a per-request target, never from the shared similarity
databases). Query hits carry `visibility` and an opaque
`entry_id`. The owner can make a private entry public with
`PATCH /v1/entries/{entry_id}` (`{"visibility": "public"}`, one-way).
`GET /v1/uploads/{ingestion_id}` reads an upload's status without changing
it (uploader and admins only).
`GET /v1/user` tells a signed-in caller who the Library takes them to be
(`sub`, policy `groups`, `can_upload`, `is_admin`,
`can_use_similarity_search`, the `enrollment` flow when they cannot upload,
and counts of their own uploads).
`GET /v1/user/contributions` lists the caller's own uploads (pending,
rejected and published), cursor-paginated.
`POST /v1/entries/{entry_id}/read-token` (a read-only token for one object) is
built but disabled (`409 read_tokens_disabled`) until private objects have a
protected OSDF namespace; today the file itself is publicly readable. Details, decisions and the 0019 deploy/rollback steps:
`deploy/jetstream2/docs/private-entries.md`.

### Retention & identity

A cached entry is identified by `(sequence, source, db_version)`, plus the
owner for a private entry — the job
declares the reference-DB bundle version it used; two db_versions of the same
seq+source coexist and `db_version` is returned in every hit (the job picks).
Retention is **access-based**: an entry not *queried* within its source's
`idle_ttl_days` (NULL = never cull) is swept to `stale` (immediately hidden
from queries); the reaper deletes the OSDF object only after `REAP_GRACE_HOURS`
of staleness (mid-read safety). Query hits refresh `last_accessed_at` with a
coarsened bump (≤1 write/day per hot entry). Upload-request refuses a
`(seq, source, db_version)` that already has a live entry with HTTP 409
`already_cached` (carrying the existing `osdf_uri`) so the job uses the cache
instead of recomputing; once stale it's contributable again. Objects are
immutable & uniquely named (`…/{seq_hash}/{source_slug}/{ingestion_id}.a3m`).

### Access control

Who may call which route is defined in one policy file, `auth.yaml`
(`AUTH_CONFIG_FILE`, template `deploy/jetstream2/auth.yaml.example`), read at
startup. The file is mandatory: the app refuses to start without a valid one,
or when a route has no entry in it.

- **Identity** is a CILogon access token (`Authorization: Bearer <token>`;
  OSPool jobs read it from `$_CONDOR_CREDS/<service>.use`). Tokens are opaque
  and are validated at CILogon's userinfo endpoint, with an in-memory cache.
  **Authorization** is COmanage group membership from the `isMemberOf` claim.
- **Static API keys** (`X-API-Key`, from `API_KEYS` / `ADMIN_API_KEY`) remain
  accepted on every route tier that still lists them.
- A request **without a credential** gets, per route, an anonymous
  rate-limited answer, an interactive device login run by the server on the
  held connection, or a 401.

With the shipped policy in `enforce` mode:

| Routes | Access |
|---|---|
| `/healthz`, `/v1/stats` | public |
| `POST /v1/query` | members unlimited; everyone else anonymous, rate-limited per IP |
| `POST /v2/query` | members (token or device login) |
| `/v1/uploads/*` | members (token, device login, or the API key during migration) |
| `/v1/in-flight/*` | same as `/v1/uploads/*`, but no device login: a request without a credential gets a 401 |
| `/v1/admin/*` | admins group (token or device login), or the admin key |

`enabled: false` in the file restores the previous behaviour (query routes
public, uploads behind `API_KEYS`, admin behind `ADMIN_API_KEY`).
`enforcement: monitor` keeps those key gates, also accepts tokens there, and
only counts what the policy would refuse or limit elsewhere. For token
callers the upload `requester` is taken from the token, and uploads by admins
publish as `OSG-Generated`. Errors are 401 `unauthenticated`, 403 `forbidden`
(with an enrollment pointer), 429 `rate_limited` and 503 `idp_unavailable`.
Full reference, client contract and worked examples:
[`deploy/jetstream2/docs/auth.md`](deploy/jetstream2/docs/auth.md); rollout
and rollback: `deploy/jetstream2/docs/redeploy.md`, Phase 11.

### In-flight claims

`/v1/query` only knows "cached" or "not cached"; a `pending` ingestion row
appears only after the `.a3m` is finished. So a combinatoric run can launch the
same multi-hour MSA many times over. An **in-flight claim** is a note a job
posts *before* it starts computing; every query result then lists the open
claims for that sequence, and the client makes the **wait-or-compute**
decision itself:

- each element of `results` in `/v1/query` and `/v2/query` carries
  `in_flight: [...]` (empty when nobody is computing). `found` still means
  cached hits only; v2 similarity matches carry no in-flight data.
- an item is `{status, db_version, seq_length, expected_duration_seconds,
  started_at, last_heartbeat_at, expires_at, age_seconds}` — enough to judge
  "someone started 20 min ago and expects 2 h, on my `db_version`" against
  "compute it myself". The server never blocks or deduplicates: two jobs may
  both claim and both compute.

Lifecycle: **claim** (`POST /v1/in-flight/claims`, `status: "claimed"`) →
optional **heartbeat** (extends the expiry, can move it to `running`) → closed
by the job's own **upload request** (add `"in_flight_claim_id": "<uuid>"` to
the `POST /v1/uploads/request` body; the claim is deleted when that request
succeeds or answers 409 `already_cached`), or **released** with `DELETE` when
the job decides to wait or fails. Any other upload-request failure (oversize,
`namespace_full`, token mint) leaves the claim in place while the job retries.

Expiry: a claim that never heartbeats expires `IN_FLIGHT_MAX_AGE_HOURS` (24)
after it started; each heartbeat instead sets the expiry to *now* +
`IN_FLIGHT_HEARTBEAT_TIMEOUT_MINUTES` (60), so a job that starts heartbeating
and then dies drops out within the hour. Expired claims vanish from every read
at once; the prune cron deletes the rows.

**Best effort, by design.** Claims are informational and must never cost a
query, an upload or a job: in-flight SQL inside a query or upload request runs
in its own savepoint under a 500 ms statement timeout
(`IN_FLIGHT_STATEMENT_TIMEOUT_MS`), and on any failure the query simply
returns `in_flight: []` and the upload proceeds. The claim endpoints
soft-fail the same way (200 with a null id, `active: false`, 204), and an
unknown or malformed `in_flight_claim_id` on an upload request is ignored.
Clients must likewise treat any failure of these calls as non-fatal and carry
on. The table is `UNLOGGED` (migration 0018): a Postgres crash empties it, at
the price of some duplicate computation. `IN_FLIGHT_ENABLED=false` switches
the whole feature off.

**Privacy / ownership.** The claim id is a secret returned only by the claim
POST; holding it is what authorises heartbeat, release and close-out, so jobs
must not share it. Query results and `others` never contain an id, `requester`
or `job_id` — those are visible only through the admin-key endpoints.

## Token issuance

`TokenIssuer` is the swap boundary (`TOKEN_ISSUER_IMPL`) — issuer-agnostic
schema (`token_ref` / `token_claim_jti` / observed `token_expires_at`):

- **`inprocess`** (production): on upload approval the app signs the WLCG
  write token itself with PyJWT — `iss`, private key and scope path from the
  **namespace registry** (below), `kid` = the RFC 7638 thumbprint of the key
  (exactly what pelican emits, so the origin's JWKS already lists it),
  `scope = storage.create:<path-sans-namespace>`, `sub = pelican_client`.
  In use due to poor OSDF director performance. Token minting skips the namespace
  validation via director. Keys are parsed at startup; rotating a key needs a restart.
- **`pelican`** (fallback): the same token via `pelican token create <osdf-uri>
  --write --issuer <issuer> --scope-path <path-sans-namespace> -k <key>
  --lifetime <token_ttl_seconds>`; stdout is the token. pelican still queries
  the OSDF director before signing (10 s cap) — the flags only make a director
  failure non-fatal — so a slow director costs seconds per mint. Every failure
  path of both impls is counted in `af3cache_token_issue_total`.

### Namespace registry + capacity gate

`PELICAN_NAMESPACES_FILE` (default `/etc/af3cache/namespaces.yaml`, template
`deploy/jetstream2/namespaces.yaml.example`) lists every OSDF namespace
uploads may land in — `namespace`, `issuer`, `private_key`, `capacity_tb`,
optional `min_headroom_pct` / `enabled`. It is validated when the app starts
(pelican mode refuses to start without it). A fresh upload picks one store at
random among the *enabled* namespaces that still have capacity headroom:
usage = published objects (observed bytes, reaped ones excluded) + in-flight
rows at their declared size, cached 60 s. A namespace at or below its headroom
(default 10 %) takes no new uploads; when every enabled namespace is full,
`POST /v1/uploads/request` answers **507 `namespace_full`** (terminal — space
does not free within a retry window). Re-requests for existing rows are never
refused, and `enabled: false` drains a store without breaking them.
`GET /v1/admin/namespaces` shows the live numbers; Grafana has a per-namespace
dashboard and alerts at 20 % (warning) and 10 % (critical) headroom.
`msa_ingestions.namespace` records where each object lives.

Object URLs come from `OSDF_NAMESPACE_TEMPLATE`, live value
`osdf:///af3-msa-library/community-contributed/{ingestion_id}.a3m`, stored and
returned to jobs as-is. A template may interpolate `{namespace}` (the picked
store), `{seq_hash}`, `{source_slug}` and `{ingestion_id}`; note that a
`pelican://<host>/…` URL resolves `<host>` as a *federation hostname*, so a
bare namespace name belongs in the path, as the `osdf:///` form does.

## Deployment

Runs on a **Jetstream2** cloud VM (NSF/ACCESS academic cloud, OpenStack /
Exosphere). Everything is Docker (compose project `af3cache`); only Caddy is
public.

```
OSPool/CHTC job
   │  HTTPS  →  https://149.165.170.71.sslip.io
   ▼
Jetstream2 VM  (floating IP 149.165.170.71, attached volume for DB data)
   Caddy  (:80 / :443 — the only public service)
     ├─ /webdbinterface*  → pgweb:8081   (admin DB console, basic-auth)
     └─ /*                → api:8000      (FastAPI / uvicorn, ASGI)
                                 └─ db:5432  (Postgres 16, 127.0.0.1-only, on the volume)
```

- **Jetstream2** — the host: one Ubuntu VM with a floating public IP and an
  attached volume holding Postgres data + alignment staging. Postgres binds to
  localhost only.
- **Caddy** — the public edge, and the only container publishing ports
  (80/443). It terminates HTTPS and reverse-proxies to the internal API
  (`api:8000`) and the DB console (`/webdbinterface` → pgweb). Jobs only ever
  talk to Caddy.
- **sslip.io** — DNS without owning a domain: `<ip>.sslip.io` resolves to
  `<ip>`, so `149.165.170.71.sslip.io` points at the VM's floating IP — a
  hostname for TLS/URLs with zero DNS setup.

TLS is currently Caddy's **internal CA** (self-signed): sslip.io is a shared
domain that Let's Encrypt rate-limits, so clients pass `curl -k` / trust the
local CA. A real domain flips Caddy to automatic Let's Encrypt via `PUBLIC_HOST`
+ `CADDY_TLS` with no other change. Full runbook + cutover steps:
`deploy/jetstream2/README-phase2.md`.

## Quick start (local)

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh        # if needed
docker compose up -d                                    # Postgres 16
cp .env.example .env                                    # tweak as needed
cp deploy/jetstream2/auth.yaml.example auth.yaml        # mandatory access policy (enabled: false)
uv sync
uv run alembic upgrade head                             # migrations 0001..0018
uv run uvicorn app.main:app --reload
```

```bash
KEY=dev-key-change-me
# no-hit
curl -s localhost:8000/v1/query -H "X-API-Key: $KEY" \
  -d '{"sequence":"MKTAYIAK"}' | jq         # -> found:false
# upload-request -> scoped token + osdf target (413 if declared size too big)
curl -s localhost:8000/v1/uploads/request -H "X-API-Key: $KEY" \
  -d '{"sequence":"MKTAYIAKQR","declared_size_bytes":500,
       "declared_sha256":"<64-hex>"}' | jq
# JWKS (present only with TOKEN_ISSUER_IMPL=local)
curl -s localhost:8000/.well-known/jwks.json | jq
```

## Tests

Run against real Postgres (docker-compose) for constraint/enum/RLS fidelity. A
dedicated `af3cache_test` DB is recreated + migrated once per session; each
test is rolled back.

```bash
docker compose up -d
uv run pytest -q          # 79 tests
uv run ruff check .
```

## Environment

See `.env.example`. Key vars: `DATABASE_URL`, `API_KEYS` (comma-separated set,
rotation-friendly), `ADMIN_API_KEY`, `AUTH_CONFIG_FILE` (the access policy
YAML, mandatory), `TOKEN_ISSUER_IMPL`, `OSDF_CLIENT_IMPL`,
`MAX_UPLOAD_SIZE_BYTES`, `TOKEN_TTL_SECONDS` (1200), `OSDF_NAMESPACE_TEMPLATE`,
`PELICAN_NAMESPACES_FILE` (the namespace registry YAML), `PELICAN_TOKEN_BINARY`,
`REAP_GRACE_HOURS`, `ACCESS_BUMP_GRANULARITY_SECONDS`, the `IN_FLIGHT_*`
group (`IN_FLIGHT_ENABLED`, `IN_FLIGHT_MAX_AGE_HOURS` 24,
`IN_FLIGHT_HEARTBEAT_TIMEOUT_MINUTES` 60, `IN_FLIGHT_STATEMENT_TIMEOUT_MS` 500;
the two ages are also runtime-adjustable via `/v1/admin/config`), and the
`SIMILARITY_*` group (`SIMILARITY_DB_MODE`, thresholds, `SIMILARITY_DB_ROOT`,
`SIMILARITY_MMSEQS_*`, `SIMILARITY_MAX_CONCURRENT`, the two `*_BUILD_ENABLED`
flags) documented in `.env.example`. Source enablement is not
a setting — it's `msa_sources.enabled`, managed via `GET|PUT /v1/admin/sources`
(query honors it; the community source must be enabled for jobs to upload).
Env is the floor; `app_settings` rows (via `/v1/admin/config`)
override the operational values at runtime. API keys are env-only — never in
the DB, never logged (a log filter redacts JWTs/keys).

## Status / open questions

v0.1 PoC: protein chains, single job-contributed source, in-process (or
`pelican token create`) issuance. Unresolved (per plan.md open Q#3): which OSDF origin/stores
host the blobs and the credential authorizing `pelican token create` for the
store namespaces.
