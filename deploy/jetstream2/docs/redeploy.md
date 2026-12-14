# Redeploying af3-cache on a new VM

End-to-end procedure for standing up another instance of this service from this
repo. Written against the live deployment on `af3-caching` (Jetstream2, floating
IP 149.165.170.71) and validated while building `af3-dev`.

`README.md` (phase 1) and `README-phase2.md` describe how the *original* VM was
built and still carry some stale details. **This file supersedes them for new
deployments** — differences are called out in [Corrections](#corrections-to-the-phase-12-runbooks).

---

## Phase 0 — Two decisions before you start

**1. Does the clone need production's data?** A fresh instance runs
`alembic upgrade head` and starts empty. A copy of production restores a
`pg_dump`. **You do one or the other, never both** — see Phase 6.

**2. Which OSDF mode?**

> **Do not point a second instance at the `af3-msa-library` namespace in
> `pelican` mode.** The maintenance reaper runs a real `pelican object rm` on
> entries it judges stale. A clone restored from production's dump references
> the *same* `osdf://` objects, so its reaper will delete production's `.a3m`
> files. Either stay on `dryrun` (the full lifecycle runs, the pelican commands
> are logged instead of executed), or obtain a separate namespace and issuer
> credential first.

Dev and staging instances should be `dryrun` / `dryrun` / `noop`.

---

## Phase 1 — Provision (Exosphere)

1. **Instance** — Ubuntu 22.04 featured image, `m3.medium` (`m3.small` is enough
   for a PoC). Paste `deploy/jetstream2/cloud-init.yaml` into
   *Advanced → Boot Script*; it installs Docker and enables it on boot.
2. **Security group** — inbound **TCP 22, 80, 443 only**. No 5432, and delete
   any "expose all incoming ports" rule. Postgres binds 127.0.0.1 and stays
   private.
3. **Floating IP** — assign one.
4. **Volume** — create and attach one, and **name it in Exosphere for the path
   you want**: Exosphere formats it and mounts it at `/media/volume/<name>`, so
   the volume name *is* the mount path. Production uses 20 GB (5.5 GB in use);
   100 GB+ gives room for on-volume dumps at ~356 MB each.

## Phase 2 — Data volume

The stack reaches Postgres data through `/mnt/pgdata`, which is a **symlink** to
the Exosphere mount — not a mountpoint of its own, and not an `/etc/fstab` entry.

```bash
findmnt -no SOURCE,TARGET /media/volume/<name>     # confirm Exosphere mounted it
sudo ln -s /media/volume/<name> /mnt/pgdata        # symlink FIRST
sudo mkdir -p /mnt/pgdata/data /mnt/pgdata/backups # then create dirs THROUGH it
sudo chown "$USER" /mnt/pgdata/backups
```

**Order matters.** If `/mnt/pgdata` already exists as a real directory, `ln -s`
silently creates the link *inside* it (`/mnt/pgdata/<name>`) instead of failing,
and every later `mkdir` lands on the root disk. Verify with the two commands that
actually prove it:

```bash
ls -ld /mnt/pgdata                                 # must print: lrwxrwxrwx ... -> /media/volume/<name>
df -h /mnt/pgdata                                  # must show the VOLUME, not /dev/sda1
```

If `/mnt/pgdata` is already a directory, remove it with `rmdir` (which refuses to
delete anything non-empty, so it cannot destroy a cluster you forgot about) and
then symlink:

```bash
ls -la /mnt/pgdata                                 # look before removing
sudo rm -f /mnt/pgdata/<name>                      # a stray symlink from a failed attempt
sudo rmdir /mnt/pgdata/data /mnt/pgdata/backups /mnt/pgdata
sudo ln -s /media/volume/<name> /mnt/pgdata
```

### Guard against a silent empty-volume start

Because the mount is not in `/etc/fstab`, if Docker starts before the volume is
mounted, Docker creates the missing bind path as an empty directory **on the root
disk** and Postgres initdbs a fresh empty cluster there. You get a healthy-looking
API with no data. Before bringing up `db`, and after any reboot:

```bash
findmnt -no SOURCE,TARGET /mnt/pgdata || echo "VOLUME NOT MOUNTED"
```

(Use `|| exit 1` only inside a script — in an interactive shell it logs you out.)

Optional hardening, if the volume carries a filesystem label:

```bash
echo 'LABEL=<label> /media/volume/<name> ext4 defaults,nofail 0 2' | sudo tee -a /etc/fstab
sudo mount -a && findmnt -no SOURCE,TARGET /media/volume/<name>
```

`nofail` keeps a missing volume from blocking boot, and it is idempotent with
Exosphere's own mount.

## Phase 3 — Clone the repo

The repo is private, so the VM needs its own **read-only deploy key** — do not
copy another host's personal key.

```bash
ssh-keygen -t ed25519 -C "af3-cache@$(hostname)" -f ~/.ssh/id_ed25519 -N ""
cat ~/.ssh/id_ed25519.pub
```

Add that key under **repo → Settings → Deploy keys → Add deploy key**, leaving
*Allow write access* **unchecked**. Then:

```bash
ssh -T git@github.com                              # expect "successfully authenticated"
sudo mkdir -p /opt/af3-cache && sudo chown "$USER" /opt/af3-cache
git clone <repo-ssh-url> /opt/af3-cache
chmod +x /opt/af3-cache/deploy/jetstream2/helpers/reclassify*.sh \
         /opt/af3-cache/deploy/jetstream2/helpers/similarity_*.sh   # no exec bit in git
```

## Phase 4 — Configuration

Both env files are generated from the committed templates and never leave the VM
(they are gitignored, mode 600).

```bash
cd /opt/af3-cache/deploy/jetstream2

cp .env.prod.example .env.prod
PW=$(openssl rand -base64 32 | tr -d '/+=' | cut -c1-32)
sed -i "s#CHANGE_ME_use_openssl_rand#${PW}#g" .env.prod
chmod 600 .env.prod

cp .env.api.example .env.api
IP=$(curl -s ifconfig.me)
sed -i "s#CHANGE_ME.sslip.io#${IP}.sslip.io#" .env.api
sed -i "s#CHANGE_ME_same_as_POSTGRES_PASSWORD#${PW}#" .env.api
sed -i "0,/CHANGE_ME_openssl_rand_hex_32/s##$(openssl rand -hex 32)#" .env.api   # API_KEYS
sed -i "0,/CHANGE_ME_openssl_rand_hex_32/s##$(openssl rand -hex 32)#" .env.api   # ADMIN_API_KEY
sed -i "s#CHANGE_ME_openssl_rand_hex_16#$(openssl rand -hex 16)#" .env.api
chmod 600 .env.api
```

For a dev/staging instance, switch it off the live OSDF path (see Phase 0):

```bash
sed -i 's#^TOKEN_ISSUER_IMPL=.*#TOKEN_ISSUER_IMPL=dryrun#; \
        s#^OSDF_CLIENT_IMPL=.*#OSDF_CLIENT_IMPL=dryrun#; \
        s#^CLASSIFIER_IMPL=.*#CLASSIFIER_IMPL=noop#' .env.api
```

Record the keys — nothing else stores them:

```bash
grep -E '^(PUBLIC_HOST|API_KEYS|ADMIN_API_KEY|PGWEB_AUTH_PASS)=' .env.api
```

`API_KEYS` is a comma-separated set, so rotation is: append the new key, restart
`api`, hand it out, drop the old one later.

The **access policy** is the third config file: who may call which route, with
which credential, at what rate (CILogon identity, COmanage groups, API keys as
a credential type). It is **mandatory** — the api refuses to start without a
valid file, whatever mode it selects:

```bash
cp auth.yaml.example auth.yaml && chmod 600 auth.yaml
```

The example ships with `enabled: false`, which gives the key-only behaviour
the rest of this runbook assumes (query routes public, `/v1/uploads/*` behind
`API_KEYS`, `/v1/admin/*` behind `ADMIN_API_KEY`) and needs no CILogon client.
Leave it that way until the instance is up; turning the policy on is Phase 11.
Reference: `auth.md`.

The **namespace registry** is the other config file: every OSDF namespace
uploads may land in, with its token issuer, private-key path and capacity.
`.env.api` points at it (`PELICAN_NAMESPACES_FILE=/etc/af3cache/namespaces.yaml`,
the in-container path of the bind mount below):

```bash
cp namespaces.yaml.example namespaces.yaml && chmod 600 namespaces.yaml
$EDITOR namespaces.yaml     # issuer URL, /keys/... path, capacity_tb per namespace
```

The api validates it at startup — in `inprocess` / `pelican` mode a
missing/invalid file, or an unreadable key, means the container never becomes
healthy (by design: a 503 storm to OSPool jobs is worse); `inprocess` also
refuses a key it cannot parse or that is not EC P-256 / RSA. `dryrun`
tolerates an absent file.

**Token issuer flip / rollback.** `inprocess` (sign in process with the
registry key) and `pelican` (shell out to `pelican token create`, which waits
on the OSDF director first) produce the same token; both impls and the pelican
CLI are in every image, so switching is one env line, no rebuild:

```bash
sed -i 's#^TOKEN_ISSUER_IMPL=.*#TOKEN_ISSUER_IMPL=inprocess#' .env.api   # or =pelican to roll back
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml up -d api
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml logs api | grep "inprocess issuer"
# kid=… must match a key in <issuer>/.well-known/issuer.jwks
```

## Phase 5 — Host assets the repo cannot carry

`docker-compose.api.yml` bind-mounts eight host paths. **All must exist**, or
Docker creates empty directories over them (which, for the two key files, then
breaks ssh with "not a regular file", and for `namespaces.yaml` and
`auth.yaml` makes the api refuse to start with "is a directory").

```bash
sudo mkdir -p /opt/diamond          # required even for CLASSIFIER_IMPL=noop
sudo mkdir -p /mnt/pgdata/similarity && sudo chown "$USER" /mnt/pgdata/similarity
ssh-keygen -t ed25519 -N "" -C "af3cache-api reclass $(hostname)" -f ~/.ssh/reclass_ed25519
ssh-keyscan -t ed25519 149.165.171.231 > ~/.ssh/reclass_known_hosts
ls -l ~/private-key.pem ~/.config/pelican ~/.ssh/reclass_ed25519 ~/.ssh/reclass_known_hosts \
      /opt/af3-cache/deploy/jetstream2/namespaces.yaml \
      /opt/af3-cache/deploy/jetstream2/auth.yaml
```

- **`auth.yaml`** (repo-relative, Phase 4) — mounted at
  `/etc/af3cache/auth.yaml`, the default of `AUTH_CONFIG_FILE`. Mandatory in
  every mode. Editing it later needs `up -d --no-build --force-recreate api`
  (same inode caveat); check the file first, see Phase 11.

- **`namespaces.yaml`** (repo-relative, Phase 4) — mounted at
  `/etc/af3cache/namespaces.yaml`. Every `private_key` it names must ALSO be
  mounted at that in-container path (one `volumes:` line per namespace key).
  Editing it later needs `up -d --force-recreate api` (same inode caveat as
  the Caddyfile).

- **`/mnt/pgdata/similarity`** — `SIMILARITY_DB_ROOT` for the MMseqs2 snapshot
  mode (nightly/delta generations + symlinks). Empty is fine; unused while
  `SIMILARITY_DB_MODE=ephemeral`. Must be on the data volume (Phase 2), not
  the root disk.
- **`~/.ssh/reclass_ed25519` + `~/.ssh/reclass_known_hosts`** — the api's
  dedicated identity for the NR-BLAST box and that box's pinned host key
  (mounted at `/keys/…`). The public key must be registered on the box; see
  "Reclassification export" for the forced-command hardening.

- **`/opt/diamond`** — empty is fine for `noop`. For `CLASSIFIER_IMPL=diamond`,
  copy the ~3 GB binary + SwissProt DB from an existing instance:
  `rsync -avz /opt/diamond/ <user>@<new-ip>:/tmp/diamond/` then
  `sudo mv /tmp/diamond /opt/diamond`.
- **`~/.config/pelican` and `~/private-key.pem`** — the key is needed whenever
  tokens are minted for real (`TOKEN_ISSUER_IMPL=inprocess` or `pelican`), the
  config dir whenever `OSDF_CLIENT_IMPL=pelican`. Not reproducible; copy from an existing instance
  (`chmod 400` the key, `chmod -R go-rwx` the config dir), or mint a fresh
  issuer keypair and register it with the OSDF origin. If the new VM runs
  `dryrun`, comment out those two `volumes:` lines in `docker-compose.api.yml`
  instead — nothing reads them (the `namespaces.yaml` mount can stay).

Note the host paths in `docker-compose.api.yml` are hardcoded to
`/home/exouser/...`; adjust if the account differs.

## Phase 6 — Database

Start Postgres:

```bash
cd /opt/af3-cache/deploy/jetstream2
findmnt -no SOURCE,TARGET /mnt/pgdata || echo "VOLUME NOT MOUNTED"   # last chance
docker compose -f docker-compose.prod.yml up -d db
docker compose -f docker-compose.prod.yml ps                          # wait for healthy
```

> **Pick A or B. Never both.** Running `migrate` and *then* restoring a dump
> produces a broken database — see [Pitfalls](#pitfalls).

### A. Fresh instance — apply migrations

```bash
docker compose -f docker-compose.prod.yml --profile tools run --rm migrate
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic current' migrate            # -> 0021 (head)
```

`migrate` builds the app image, which downloads the pinned pelican release, so
the VM needs outbound internet.

### B. Copy of production — restore a dump into an EMPTY database

Copy the dump over first:

```bash
scp <user>@<source-vm>:/mnt/pgdata/backups/af3cache_<stamp>.sql.gz /mnt/pgdata/backups/
```

Then restore, naming the file explicitly — a `af3cache_*.sql.gz` glob would
concatenate every dump in the directory:

```bash
DUMP=/mnt/pgdata/backups/af3cache_<stamp>.sql.gz

# only if the DB is not already empty (e.g. `migrate` was run by mistake):
docker compose -f docker-compose.prod.yml exec -T db \
  psql -U af3 -d postgres -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE IF EXISTS af3cache WITH (FORCE);" \
  -c "CREATE DATABASE af3cache OWNER af3;"

gunzip -c "$DUMP" | docker compose -f docker-compose.prod.yml exec -T db \
  psql -U af3 -d af3cache -v ON_ERROR_STOP=1 --single-transaction
```

`ON_ERROR_STOP=1 --single-transaction` makes the restore atomic and loud — a
clean run prints `SET`/`CREATE`/`COPY` lines and **no** `ERROR`. Without it,
psql grinds past failures and leaves a half-loaded database.

The dump carries `alembic_version`, so **do not run `migrate` afterwards.**

Dumps are taken `--no-owner --no-privileges`, so the `anon` role and its grants
from migration 0001 are not in the dump. Roles are cluster-wide and survive
`DROP DATABASE`; if the restore stops on `role "anon" does not exist`, create it
and re-run:

```bash
docker compose -f docker-compose.prod.yml exec -T db \
  psql -U af3 -d postgres -c "CREATE ROLE anon NOLOGIN;"
```

Verify the restore before continuing:

```bash
docker compose -f docker-compose.prod.yml exec -T db psql -U af3 -d af3cache -c "
select 'sequences' t, count(*)::text n from msa_sequences
union all select 'cache_entries', count(*)::text from msa_cache_entries
union all select 'ingestions',    count(*)::text from msa_ingestions
union all select 'sources',       count(*)::text from msa_sources
union all select 'alembic',       max(version_num) from alembic_version;"
```

`cache_entries` must be non-zero (a populated `msa_sequences` with an empty
`msa_cache_entries` means every query returns `found:false`) and `alembic` must
read `0021`.

## Phase 7 — API, DB console, edge

```bash
cd /opt/af3-cache/deploy/jetstream2
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml up -d --build api pgweb caddy
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml ps
```

Expect `af3cache-{db,api,pgweb,caddy}-1`. Only Caddy publishes ports (80/443).

### Edge access logs and client IPs

Caddy writes one json line per request to its container log; it is the only
place the **real client IP** is recorded (`request.client_ip`). `X-Api-Key` is
scrubbed from both the access log and Caddy's own error lines; `Cookie` /
`Authorization` are redacted by Caddy itself.

```bash
# everything the edge saw in the last hour, one line per request
docker logs --since 1h af3cache-caddy-1 2>&1 | grep '"logger":"http.log.access' \
  | jq -r '[(.ts|todate), .request.client_ip, .status, .request.method, .request.uri] | @tsv'
# who is scanning us (non-2xx, by client IP)
docker logs --since 24h af3cache-caddy-1 2>&1 | grep '"logger":"http.log.access' \
  | jq -r 'select(.status>=400) | .request.client_ip' | sort | uniq -c | sort -rn
```

The api's own uvicorn lines show the client IP too, because `FORWARDED_ALLOW_IPS=*`
(docker-compose.api.yml) makes uvicorn trust Caddy's `X-Forwarded-For`. If a
line shows a `172.x` compose address instead, that env var is missing.

## Phase 8 — Verify

```bash
cd /opt/af3-cache/deploy/jetstream2
H=$(grep '^PUBLIC_HOST='   .env.api | cut -d= -f2)
JOB=$(grep '^API_KEYS='    .env.api | cut -d= -f2)
ADM=$(grep '^ADMIN_API_KEY=' .env.api | cut -d= -f2)

curl -sk https://$H/healthz                                              # {"status":"ok"}
curl -sk https://$H/v1/query -H "X-API-Key: $JOB" \
     -H 'content-type: application/json' -d '{"sequence":"MKTAYIAK"}'
curl -sk https://$H/v1/admin/config -H "X-API-Key: $ADM"

docker exec af3cache-api-1 pelican --version                             # pelican mode only
docker exec af3cache-api-1 /opt/diamond/diamond --version                # diamond mode only
docker exec af3cache-api-1 mmseqs version                                # prints the build commit
curl -sk https://$H/v1/admin/similarity/status -H "X-API-Key: $ADM"       # mmseqs_version non-null
curl -sk https://$H/v2/query -H 'content-type: application/json' \
     -d '{"sequence":"MKTAYIAK","similarity_search":true}'               # 200; found:false or match_type:"similar"
df -h /mnt/pgdata                                                        # still the volume
```

These commands are written for `enabled: false` in `auth.yaml`, the state a
new instance starts in, and they stay valid afterwards with two caveats. The
`X-API-Key` calls work in every mode for as long as the route's tiers in
`auth.yaml` list `api_key` / `admin_key` (the shipped example lists them; the
key on `/v1/query` was never required and is harmless). The `/v2/query` call
sends no credential: it answers 200 directly with `enabled: false` and in
monitor mode, but under `enforcement: enforce` it starts a device login and
holds the connection instead. There, send a token
(`-H "Authorization: Bearer $TOKEN"`) or add `?auth=none` to get a plain 401.
The per-mode checks are in Phase 11.

`-k` is required while `CADDY_TLS=tls internal`. Swagger UI is at
`https://$H/docs`; the pgweb console at `https://$H/webdbinterface` (browser
prompts for `PGWEB_AUTH_USER`/`PGWEB_AUTH_PASS`).

## Phase 9 — Cron

All helper scripts now `cd "$HERE/.."` and work correctly from `helpers/`.
(They previously did not — that, plus cron still pointing at the pre-`helpers/`
paths, silently broke both backups for weeks. **Whenever you move or rename a
helper, run it by hand once before trusting cron.**)

```bash
crontab -e
MAILTO=you@example.edu

# Daily dump -> pgdata volume (/dev/sdd), 14-day retention.
15 4 * * *   /opt/af3-cache/deploy/jetstream2/helpers/backup.sh >> /mnt/pgdata/backups/backup.log 2>&1

# Weekly validated dump -> a DIFFERENT physical device (/dev/sdb). -Fc format,
# size floor, and a pg_restore --list integrity check.
0 6 * * 0    ENV_FILE=/opt/af3-cache/deploy/jetstream2/.env.prod BACKUP_DIR=/media/volume/application-backup/af3cache /opt/af3-cache/deploy/jetstream2/helpers/af3cache_backup.sh >> /home/exouser/logs/backup.log 2>&1

# Abandoned-ingestion sweeper: re-attempts every pending/uploaded row older than
# 30 min through verify+publish, expires what is still unverifiable past 24 h
# (idempotent, lockfile-guarded; see "Abandoned-ingestion sweeper" below).
*/15 * * * * /opt/af3-cache/deploy/jetstream2/helpers/sweep_ingestions.sh >> /mnt/pgdata/backups/sweep_ingestions.log 2>&1

# In-flight claim prune: deletes expired rows from msa_in_flight_claims. They
# are already hidden from every read, so this is only the physical cleanup
# (idempotent, lockfile-guarded; see "In-flight claims" below).
*/15 * * * * /opt/af3-cache/deploy/jetstream2/helpers/prune_in_flight.sh >> /mnt/pgdata/backups/prune_in_flight.log 2>&1

# Data-volume mount guard (see Phase 2 warning). Publishes af3cache_pgdata_mounted.
*/5 * * * *  /opt/af3-cache/deploy/jetstream2/helpers/volume_guard.sh

# Monitoring dead-man's switch (Phase 10). Checks Prometheus is scraping FRESH
# data and Grafana is actually EVALUATING rules -- not just that both are alive.
*/5 * * * *  /opt/af3-cache/deploy/jetstream2/helpers/monitoring_watchdog.sh

# 30 * * * *   /opt/af3-cache/deploy/jetstream2/helpers/reclassify.sh >> /mnt/pgdata/backups/reclassify.log 2>&1   # diamond only

# MMseqs2 similarity snapshot builders (see "Similarity search" below). Safe to
# install BEFORE flipping the flags: the API answers 409 and the helpers exit 0
# quietly until SIMILARITY_NIGHTLY_BUILD_ENABLED / SIMILARITY_DELTA_BUILD_ENABLED
# are true in .env.api.
# 20 2 * * *   /opt/af3-cache/deploy/jetstream2/helpers/similarity_nightly.sh >> /mnt/pgdata/backups/similarity_nightly.log 2>&1
# 50 * * * *   /opt/af3-cache/deploy/jetstream2/helpers/similarity_delta.sh   >> /mnt/pgdata/backups/similarity_delta.log 2>&1

# NR-BLAST reclassification (see "Reclassification export" below). The export
# submits a job every night regardless of jobs still running (the box queues
# them); the poller opens an ssh session ONLY while a job is QUEUED/RUNNING.
# 30 0 * * *   /opt/af3-cache/deploy/jetstream2/helpers/reclassify_export.sh >> /mnt/pgdata/backups/reclassify_export.log 2>&1
# */10 * * * * /opt/af3-cache/deploy/jetstream2/helpers/reclassify_poll.sh   >> /mnt/pgdata/backups/reclassify_poll.log 2>&1
```

> **Do NOT schedule `POST /v1/admin/maintenance/run` (the mark-stale + reap job).**
> On a live instance `OSDF_CLIENT_IMPL=pelican`, so `reap()` issues real
> `pelican object rm` calls. `Community Contributed - Cached` has
> `idle_ttl_days=90`, and `last_accessed_at` only advances on a query *hit*, so
> at production query volume almost nothing is ever refreshed — enabling this
> would begin permanently deleting community-contributed `.a3m` objects. It needs
> an explicit retention decision and a `dry_run` mode first.

### Abandoned-ingestion sweeper

Jobs abandon uploads (API outage mid-job, interrupted job, token expired before
the put), leaving `msa_ingestions` rows in `pending`/`uploaded` forever — and
reserving phantom bytes in the namespace capacity gate. `helpers/sweep_ingestions.sh`
calls `POST /v1/admin/maintenance/sweep-ingestions` every 15 min:

- every row older than `SWEEP_MIN_AGE_MINUTES` (30) is re-run through the normal
  verify+publish pipeline — the same pipeline the API runs in the background
  right after a job's `/complete` (the route itself only parks the row as
  `uploaded` and answers; a background verify that fails, times out waiting for
  a fetch slot, or is cut off by a restart leaves the row here for this sweep);
- a row whose attempt still cannot fetch the object AND that is older than
  `SWEEP_MAX_AGE_HOURS` (24) is rejected with `reject_reason =
  "Expired - Upload unverifiable"`. Nothing on OSDF is deleted and
  `msa_cache_entries` is untouched;
- breaker: if every attempt in a run failed with OSDF unavailable (≥ 3
  attempted), expiries are held that run — an OSDF outage must not convert real
  uploads into rejections.

Two `.env.api` knobs belong to the callback side of this: `UPLOAD_COMPLETE_ASYNC_STATUS_CODE`
(HTTP code of the immediate `/complete` answer — 200 until the OSPool job wrapper
is published with 202 handling, then 202; flipping it is a `up -d --no-build
--force-recreate api`, no rebuild) and `UPLOAD_VERIFY_DRAIN_SECONDS` (8: how long
`docker compose stop api` waits for background verifies before cancelling them;
keep it under docker's 10 s stop grace). Expect `stop api` to take up to that
much longer while verifies are in flight; whatever is cancelled shows up in the
log as `verify ingestion=… CANCELLED at shutdown` and is swept later.

It is deliberately separate from `/maintenance/run` (below), which reaps. Before
installing the cron line on a new instance, look first:

```bash
ADM=$(grep '^ADMIN_API_KEY=' .env.api | cut -d= -f2)
curl -sk -X POST https://$H/v1/admin/maintenance/sweep-ingestions -H "X-API-Key: $ADM" \
     -H 'content-type: application/json' -d '{"dry_run": true}' | jq '.items[] | {id, outcome, age_h: (.age_seconds/3600|floor)}'
curl -sk -X POST https://$H/v1/admin/maintenance/sweep-ingestions -H "X-API-Key: $ADM" \
     -H 'content-type: application/json' -d '{"limit": 5}' | jq 'del(.items)'
```

The body may also carry `min_age_minutes`, `max_age_hours` (e.g. widen while
debugging an origin problem) and `budget_seconds`. Log:
`/mnt/pgdata/backups/sweep_ingestions.log`; metrics `af3cache_upload_verify_total{outcome}`
(the live background verifies: published / rejected / unverified / error /
cancelled / not_scheduled, plus `af3cache_upload_verify_seconds` and
`_inflight`), `af3cache_ingestion_sweep_total{outcome}`
and the exporter's `af3cache_inflight_ingestions_count{age}` (alerts
`af3-ingest-sweeper-stalled`, `af3-ingest-sweeper-errors`).

### In-flight claims

A job posts a claim (`POST /v1/in-flight/claims`) before it starts computing an
MSA; query results list the open claims per sequence so other jobs can wait
instead of recomputing; the claim is deleted when the job requests its upload.
Rows live in `public.msa_in_flight_claims` (migration 0021). Not to be confused
with the "in-flight *ingestions*" above (`pending`/`uploaded` rows of
`msa_ingestions`, metric `af3cache_inflight_ingestions_count`) — different
table, different metric (`af3cache_in_flight_claims_count`).

Everything about it is best-effort: its SQL runs in a savepoint under a
statement timeout inside queries and upload requests, and a failure there is
logged and counted, never surfaced to the job.

Two built-in limits, both constants in `app/services/in_flight_service.py`:
after one failed or timed-out lookup the query path skips in-flight lookups for
30 s (`LOOKUP_BREAKER_SECONDS`; logged once as "in-flight lookup disabled for
30s"), so a locked or missing table costs one 500 ms timeout per window, not
one per query; and at most 20 claims per sequence are returned, oldest first
(`MAX_CLAIMS_PER_SEQUENCE`).

Settings (`.env.api`; recreate `api` to apply):

| Setting | Default | |
|---|---|---|
| `IN_FLIGHT_ENABLED` | `true` | the kill switch, see below |
| `IN_FLIGHT_MAX_AGE_HOURS` | `24` | a claim that never heartbeats expires this long after it started |
| `IN_FLIGHT_HEARTBEAT_TIMEOUT_MINUTES` | `60` | each heartbeat sets the expiry to now + this |
| `IN_FLIGHT_STATEMENT_TIMEOUT_MS` | `500` | cap on any in-flight statement run inside a query / upload request |

The two ages are also runtime-adjustable, no restart:
`PUT /v1/admin/config {"in_flight_max_age_hours": 24, "in_flight_heartbeat_timeout_minutes": 60}`
(an `app_settings` row overrides the env value). They apply to claims and
heartbeats made afterwards; existing rows keep the `expires_at` they have.

Look at / clean up claims (admin key; the only place the claim id, `requester`
and `job_id` are visible):

```bash
ADM=$(grep '^ADMIN_API_KEY=' .env.api | cut -d= -f2)
# open claims, full rows; add &seq_hash=<64-hex> to narrow to one sequence
curl -sk "https://$H/v1/admin/in-flight/claims?include_expired=false" -H "X-API-Key: $ADM" | jq
# also the expired ones still waiting for the prune
curl -sk "https://$H/v1/admin/in-flight/claims?include_expired=true" -H "X-API-Key: $ADM" | jq
# delete one claim (204; 404 if unknown) -- e.g. a job known to be dead
curl -sk -X DELETE "https://$H/v1/admin/in-flight/claims/<claim-id>" -H "X-API-Key: $ADM" -o /dev/null -w '%{http_code}\n'
# what the cron does: look first, then for real -> {"dry_run", "expired", "deleted"}
curl -sk -X POST https://$H/v1/admin/maintenance/prune-in-flight -H "X-API-Key: $ADM" \
     -H 'content-type: application/json' -d '{"dry_run": true}'
curl -sk -X POST https://$H/v1/admin/maintenance/prune-in-flight -H "X-API-Key: $ADM" \
     -H 'content-type: application/json' -d '{"dry_run": false}'
PRUNE_DRY_RUN=1 helpers/prune_in_flight.sh        # the cron path, by hand
```

The claim id is a credential (it authorises heartbeat / release / close-out);
do not paste ids from the admin list into tickets or chat. Application logs
carry only its first 8 characters.

**Kill switch.** `IN_FLIGHT_ENABLED=false` in `.env.api`, then
`docker compose -f docker-compose.prod.yml -f docker-compose.api.yml up -d --no-build --force-recreate api`.
Queries stop reading the table (`in_flight: []`), upload requests skip the
close-out, and claim POSTs answer 200 with `in_flight_claim_id: null` + a
`reason`, which clients treat as "carry on". No schema change, nothing to
undo; the cron line can stay (it only deletes expired rows).

**Postgres crash.** The table is `UNLOGGED`: after a crash or an immediate
shutdown (not a clean restart) it comes back **empty** — by design, no WAL for
rows that live minutes to hours. The cost is some duplicate computation until
jobs re-claim; nothing needs repairing. Jobs still holding an id get
`active: false` on heartbeat and their upload request ignores the unknown id.

Check it is healthy (Prometheus / Grafana Explore):

```
af3cache_in_flight_claims_count                         # exporter gauge, by {status, state}
sum(af3cache_in_flight_claims_count{state="expired"})   # ~0; stuck above 0 = prune cron not running
rate(af3cache_in_flight_errors_total[5m])               # by {op}; should be 0 -- non-zero = swallowed failures
sum by (event) (rate(af3cache_in_flight_claims_total[5m]))   # created / heartbeat / released / closed / pruned
```

`af3cache_in_flight_claims_count` is absent whenever the query returns no rows:
normally because there are no claims at all, but also when the exporter cannot
read the table (the Phase 10 grant + policy below). To tell the two apart,
compare with the admin list above. Log:
`/mnt/pgdata/backups/prune_in_flight.log`.

### Dead-man's switches (healthchecks.io)

Every other alert works by *sending* something, which cannot cover the case where
the sender itself is broken: a deleted cron line, a moved script, a powered-off
VM, or a wedged Prometheus all produce **silence**, which is indistinguishable
from "all is well". Four free healthchecks.io checks invert that — they alert when
pings *stop*:

| Check | Period / grace | Pinged by |
|---|---|---|
| `af3cache-backup-daily` | 1d / 4h | `helpers/backup.sh` |
| `af3cache-backup-weekly` | 7d / 12h | `helpers/af3cache_backup.sh` |
| `af3cache-volume-guard` | 10m / 20m | `helpers/volume_guard.sh` |
| `af3cache-monitoring-watchdog` | 10m / 20m | `helpers/monitoring_watchdog.sh` |

Ping URLs go in `deploy/jetstream2/.af3cache-monitoring.env` (from
`.af3cache-monitoring.env.example`, mode 600, gitignored) as
`HC_BACKUP_DAILY_URL`, `HC_BACKUP_WEEKLY_URL`, `HC_VOLUME_URL`,
`HC_WATCHDOG_URL`. The helper scripts locate it relative to their own directory,
so a clone at a different prefix works unchanged. Scripts skip the ping silently
when a URL is unset — which is exactly why the trap below matters.

> **Ordering trap, learned the hard way.** Source the env file **before** reading
> the variable out of it. Getting this backwards leaves the ping URL empty, and
> the script still exits 0 with a correct-looking log — the dead-man's switch just
> quietly does nothing, which you would only discover during a real outage.
> Verify with `bash -x <script>` and confirm a `curl` to hc-ping.com actually
> appears; do not trust the exit code.

### Mail transport

`MAILTO` only works if a mail transport is installed — `postfix` is **masked** on
the Exosphere base image, so cron mail is silently discarded until you set this
up. On one instance a failed-backup notification sat in the masked MTA's queue
for two months.

```bash
sudo apt-get install -y msmtp msmtp-mta      # msmtp-mta diverts /usr/sbin/sendmail
cp .msmtprc.example .msmtprc && chmod 600 .msmtprc   # fill in the relay creds
ln -sfn /opt/af3-cache/deploy/jetstream2/.msmtprc ~/.msmtprc
```

> **The symlink is required, not cosmetic.** msmtp reads only `~/.msmtprc` or
> `/etc/msmtprc` (`msmtp --version` lists both). When cron's `MAILTO` delivers it
> execs `/usr/sbin/sendmail` with no opportunity to pass `-C`, so the home path
> must resolve. `/etc/msmtprc` is the wrong fix: it would need to be
> world-readable for cron-as-`exouser`, leaking the relay password to every local
> account. Keep the real file mode `600` — msmtp refuses a group/world-readable
> config.

Use a dedicated throwaway account with an app password, never a personal or
NetID credential. **Verify with a deliberate failure** — an unverified alert path
is the same as no alert path:

```bash
MIN_DUMP_BYTES=999999999999 helpers/backup.sh   # must produce an email
```

On-volume dumps only protect against logical errors — also take Exosphere volume
snapshots and copy dumps off-VM. The weekly job above writes to `/dev/sdb`
specifically so the two copies do not share a device.

---

## Phase 10 — Monitoring stack

Six containers: `prometheus`, `grafana`, `node-exporter`, `cadvisor`,
`postgres-exporter`, `blackbox-exporter`. All are `expose:`-only; Grafana is
reached through Caddy at `/grafana` behind `basic_auth`.

> **The compose invocation now takes THREE `-f` files.** A two-file
> `up -d --remove-orphans` will **silently delete the entire monitoring stack**,
> because those services are not in the merged config it computes.

```bash
cd /opt/af3-cache/deploy/jetstream2
docker compose -f docker-compose.prod.yml \
               -f docker-compose.api.yml \
               -f docker-compose.monitoring.yml up -d
```

Setup, once per instance:

1. `cp .env.monitoring.example .env.monitoring && chmod 600 .env.monitoring`,
   then fill in every `CHANGE_ME`.
2. Create the read-only exporter role. **Two traps here:**
   - Role names starting with `pg_` are **reserved** by Postgres — use `af3_exporter`.
   - RLS is enabled on `msa_cache_entries`, `msa_ingestions`, `msa_sources`,
     `query_metrics` and `msa_in_flight_claims`, and the existing policies only
     target the `anon` role (`msa_in_flight_claims` has no policy at all). The
     app's `af3` role is superuser with `BYPASSRLS` so it never noticed. A plain
     `GRANT SELECT` is **not enough** — the exporter reads **zero rows**, which
     makes `af3cache_entries_total` report 0, i.e. exactly the signature of the
     empty-cluster boot race it exists to detect. Add an explicit SELECT policy
     per table (preferred over granting `BYPASSRLS`).
   ```sql
   CREATE ROLE af3_exporter LOGIN PASSWORD '<openssl rand -hex 24>';
   GRANT pg_monitor TO af3_exporter;
   GRANT CONNECT ON DATABASE af3cache TO af3_exporter;
   GRANT USAGE ON SCHEMA public TO af3_exporter;
   GRANT SELECT ON public.msa_cache_entries, public.msa_ingestions,
                   public.msa_sources, public.query_metrics,
                   public.reclass_jobs, public.msa_in_flight_claims TO af3_exporter;
   CREATE POLICY exporter_read_cache_entries ON public.msa_cache_entries
     FOR SELECT TO af3_exporter USING (true);
   -- ...repeat for msa_ingestions, msa_sources, query_metrics, reclass_jobs,
   --    msa_in_flight_claims
   ```
   Every new RLS-enabled table the exporter reads needs BOTH lines again. When
   `reclass_jobs` (migration 0015) was added to an existing instance the pair was:
   ```sql
   GRANT SELECT ON public.reclass_jobs TO af3_exporter;
   CREATE POLICY exporter_read_reclass_jobs ON public.reclass_jobs
     FOR SELECT TO af3_exporter USING (true);
   ```
   and for `msa_in_flight_claims` (migration 0021; the
   `af3cache_in_flight_claims` query — without the pair the
   `af3cache_in_flight_claims_count` series is simply absent). Run it after the
   migration, before recreating the exporter:
   ```sql
   GRANT SELECT ON public.msa_in_flight_claims TO af3_exporter;
   CREATE POLICY exporter_read_msa_in_flight_claims ON public.msa_in_flight_claims
     FOR SELECT TO af3_exporter USING (true);
   ```
   `monitoring/postgres_queries.yaml` is read once at exporter start: after
   editing it, recreate only the exporter (same three compose files as the
   stack, `--no-deps` so db/api are not touched):
   ```bash
   docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
                  up -d --no-deps --force-recreate postgres-exporter
   ```
   Grafana re-reads `monitoring/grafana/dashboards/*.json` every 30 s
   (`updateIntervalSeconds`), so dashboard edits need no restart -- but they
   **overwrite any change made in the Grafana UI** to that dashboard
   (`allowUiUpdates: true` only lets you save; the file wins on the next change).
3. Add `GRAFANA_PROXY_USER` / `GRAFANA_PROXY_HASH` to `.env.api`
   (`docker run --rm caddy:2 caddy hash-password --plaintext '<pw>'`), then
   **recreate Caddy** — see the warning below.

> **Caddy `basic_auth` does NOT strip the `Authorization` header.** Without
> `header_up -Authorization` in the `/grafana` reverse_proxy block, Grafana
> receives the *Caddy* credentials, fails to log in on every single request, and
> trips its brute-force lockout — locking the real admin out with
> *"too many consecutive incorrect login attempts"*. The login page still
> renders, so this looks like it works until you try to sign in.

> **Caddyfile changes need a RECREATE, not a reload.** It is a single-file bind
> mount and the running container holds a stale inode, so `caddy reload` re-reads
> the old file:
> `docker compose -f ... -f ... -f ... up -d --force-recreate caddy` (~4s downtime).

Alert thresholds worth knowing: while `CADDY_TLS=tls internal`, Caddy's internal
CA issues **12-hour** leaf certificates, so the cert-expiry alert is set to
**1 hour**, not the usual 30 days — a 30-day rule would fire on every evaluation.
After the real-cert cutover, raise it to 21 days and switch the blackbox module
from `http_2xx_insecure` to `http_2xx`.

### Application metrics (`/metrics`)

The app exposes Prometheus metrics at `/metrics`, scraped directly at
`api:8000` over the compose network. **The Caddyfile 404s `/metrics` and
`/readyz` at the edge** — without that block the catch-all would proxy them
straight through, i.e. world-readable the moment the endpoint exists.
`METRICS_ENABLED=false` in `.env.api` removes the middleware from the stack and
unmounts the endpoint entirely (restart, no rebuild) — the kill switch.

What it adds beyond the DB-shaped metrics from postgres-exporter:

| Metric | Answers |
|---|---|
| `af3cache_query_{sequences,hits}_total` | **cache hit ratio** — the table's `count` is per-REQUEST while `hit_count` is per-SEQUENCE, so those two columns cannot form a ratio |
| `af3cache_http_request_duration_seconds` | p95 latency per route |
| `af3cache_app_errors_total{code}` | `AppError`s, which were previously counted and logged NOWHERE |
| `af3cache_osdf_verify_inflight` | the only signal for a hung `pelican object get` (the timeout covers the queue wait, not the fetch) |
| `af3cache_token_issue_total{result}` | `pelican token create` failing = no job can upload, while `/healthz` stays green |
| `af3cache_classify_total{result}` | separates a genuine no-hit from diamond being broken — it returns UNCLASSIFIED on every failure path and never raises |
| `af3cache_db_pool_checked_out` | vs 60 (pool_size 20 + max_overflow 40) |
| `af3cache_similarity_total{result}` | `/v2/query` similarity outcomes: `hit`/`no_hit` are answers; `binary_missing`/`timeout`/`nonzero_exit`/`queue_timeout`/`db_missing` mean the deployment is broken. Exact-hit ratio above deliberately excludes these |
| `af3cache_similarity_stage_seconds{stage}` | where an ephemeral request spends its time (`dump`, `createdb`, `createindex`, `search`) — the number that decides `SIMILARITY_EPHEMERAL_INDEX` and the move to snapshot mode |
| `af3cache_similarity_inflight` | pinned at `SIMILARITY_MAX_CONCURRENT` = a hung mmseqs (the queue timeout covers the wait, not the search) |
| `af3cache_similarity_build_total{build_type,result}` | nightly/delta builds by outcome once snapshot mode is enabled |
| `af3cache_auth_total{method,result}` | which credential types are still in use (`bearer`, `device`, `api_key`, `admin_key`, `none`) and how the checks end — the number that decides when a key type can be dropped from a tier. `would_reject` = monitor mode |
| `af3cache_access_tier_total{route,tier}` | which tier of the route's `auth.yaml` entry admitted the request (`tier` is the zero-based index) — members vs anonymous on `/v1/query` |
| `af3cache_rate_limit_total{route,tier,result}` | `allowed` / `limited`, and `would_limit` in monitor mode: what enforcing the configured limits would do to current traffic |
| `af3cache_concurrency_reject_total{route,tier}` | requests refused by a concurrency cap (monitor mode: that would be) |
| `af3cache_token_cache_total{result}` | inbound token cache: `hit` is the no-network path; `aud_mismatch` = `accepted_audiences` is missing the client ID job tokens carry; `unavailable` / `stale_served` = CILogon unreachable |
| `af3cache_token_cache_entries` | cache size vs `token_cache.max_entries` |
| `af3cache_idp_requests_total{endpoint,result}` | outbound calls to CILogon. `userinfo` should run at about one per live token per minute; nothing caps it, so a flood of unknown tokens shows up here and nowhere else |
| `af3cache_device_flow_total{result}`, `af3cache_device_flow_pending` | server-run device logins by outcome, and how many connections are currently held waiting for a human |
| `af3cache_in_flight_claims_total{event}` | in-flight claim traffic: `created` / `heartbeat` / `released` / `closed` / `pruned` — is the job client using claims, and do they end at an upload (`closed`) or by expiry (`pruned`) |
| `af3cache_in_flight_errors_total{op}` | in-flight failures that were swallowed so the query / upload could proceed — the ONLY place they show, by design |
| `af3cache_in_flight_claim_age_at_close_seconds` | histogram: how long a claim was open when its upload request closed it, i.e. real compute time per MSA |

The auth series only move once `auth.yaml` has `enabled: true`; label values
and the queries to watch during monitor mode are in `auth.md`, "Metrics".
Device-login responses are counted as requests but excluded from
`af3cache_http_request_duration_seconds`, so the human wait does not distort
the p95 panels.

> **Label cardinality is load-bearing.** Requests are labelled by route TEMPLATE
> (`/v1/uploads/{ingestion_id}/complete`), never the raw path — there are 423k+
> ingestion ids. Anything unrouted collapses to the literal `<unmatched>`, so
> internet background noise against a public IP cannot mint one permanent series
> per junk URL. If you add middleware, keep it OUTSIDE the router or
> `scope["route"]` will not be populated.

### Running the test suite

`tests/conftest.py` defaults to `postgresql://af3:af3@localhost:5432`, which **on a
deployed VM is the production database** (the password differs, so it fails
rather than connects — but do not rely on that). Two safe options.

**Option A — throwaway Postgres on another port** (fastest; runs the suite with
the host's `uv`). `AF3_TEST_PG_HOST` / `AF3_TEST_PG_PORT` redirect the harness;
production on 5432 is never addressed:

```bash
docker run -d --name af3cache-test-pg -p 127.0.0.1:5433:5432 \
  -e POSTGRES_USER=af3 -e POSTGRES_PASSWORD=af3 -e POSTGRES_DB=af3cache postgres:16
AF3_TEST_PG_PORT=5433 uv run pytest -q
# the real-mmseqs integration tests are skipped unless a binary is reachable:
SIMILARITY_MMSEQS_BINARY=$(docker run --rm --entrypoint sh af3cache-api -c 'command -v mmseqs') # inside the image
SIMILARITY_MMSEQS_BINARY=/path/to/mmseqs AF3_TEST_PG_PORT=5433 uv run pytest -q tests/test_similarity_integration.py
docker rm -f af3cache-test-pg
```

**Option B — everything inside a container network namespace:**

```bash
docker run -d --name af3-pgtest -e POSTGRES_USER=af3 -e POSTGRES_PASSWORD=af3 \
           -e POSTGRES_DB=postgres postgres:16
docker run --rm --network container:af3-pgtest -v /opt/af3-cache:/w -w /w \
  -e PYTHONPATH=/w -e HOME=/tmp --entrypoint sh af3cache-api -c \
  '/bin/uv pip install -q pytest pytest-asyncio && python -m pytest -q'
docker rm -f af3-pgtest
```

`--network container:` makes `localhost` inside the test container resolve to the
throwaway, so production is unreachable by construction. Afterwards remove the
root-owned `__pycache__` the container leaves behind:
`sudo find /opt/af3-cache -name __pycache__ -type d -exec rm -rf {} +`

> The three long-standing "no credential" failures (a log format string that
> the redaction filter mangled in `app/core/security.py`) are gone: that module
> was replaced by `app/auth/access.py`. The suite is expected to pass in full.

The `af3cache_reap_exposure` metric is **read-only**. It counts what the
maintenance/reap job *would* delete. That job is deliberately not scheduled — see
the Phase 9 warning.

---

## Phase 11 — Inbound auth (CILogon / `auth.yaml`)

Gates the API on CILogon identity and COmanage group membership, with every
route's policy in `deploy/jetstream2/auth.yaml`. What the file can express,
the client-facing responses and the token cache rules are in `auth.md`; this
phase is the procedure: bring an instance onto the feature, turn it on in
stages, verify, roll back.

A **new** instance already has `auth.yaml` (Phase 4) and migration 0018
(Phase 6) and starts at "Staged rollout" below. An **existing** instance that
predates the feature starts at the top.

### Prerequisites

Needed before stage 2 (not for the first deploy, which runs with
`enabled: false`):

- The COmanage-registered **CILogon client**: device grant enabled, scopes
  `openid profile email org.cilogon.userinfo`, `isMemberOf` released. Its
  client ID and client secret go into `auth.yaml` (`issuers.cilogon.client_id`
  / `client_secret`).
- The **client ID that credmon's job tokens carry in `aud`**, if credmon uses
  a different CILogon client than the one above. It goes into
  `accepted_audiences`. Without it every job token is rejected with 401; in
  monitor mode this shows as `af3cache_token_cache_total{result="aud_mismatch"}`.
- The exact COmanage group strings for members and admins, as they appear in
  `isMemberOf` (`groups:` in `auth.yaml`).
- The job wrapper sends `Authorization: Bearer` from
  `$_CONDOR_CREDS/<service>.use` and follows the response contract in
  `auth.md`. Needed before stage 4, not before stage 2: keys keep working
  until then.

To see what CILogon actually returns for this client before enabling the
policy, run one device login with the probe. It prints the login link, then
the claim names, the values the policy uses (`iss`, `aud`, `nbf`, `sub`, the
requester claims, `isMemberOf`), which configured groups match and whether
the audience would be accepted. It never prints the token.

```bash
cd /opt/af3-cache && uv run python scripts/auth_probe.py deploy/jetstream2/auth.yaml
```

### Before deploying: take the rollback points

Do this **before** `git pull`, while the tree and the image are still the old
ones. The full rollback below depends on all four.

```bash
cd /opt/af3-cache/deploy/jetstream2
docker tag af3cache-api:latest af3cache-api:pre-oidc
cp -p docker-compose.api.yml docker-compose.api.yml.pre-oidc
cp -p Caddyfile              Caddyfile.pre-oidc
cp -p .env.api               .env.api.pre-oidc
docker image ls af3cache-api                        # both tags, same IMAGE ID
```

If the tree already carries the change (it was pulled, or edited in place),
the two tracked files can still be recovered from the last commit before it:

```bash
git -C /opt/af3-cache show <commit-before>:deploy/jetstream2/docker-compose.api.yml > docker-compose.api.yml.pre-oidc
git -C /opt/af3-cache show <commit-before>:deploy/jetstream2/Caddyfile              > Caddyfile.pre-oidc
```

The image tag cannot be recovered that way: once the new image is built,
`latest` is the new code. Tag first.

### Create `auth.yaml`

```bash
cd /opt/af3-cache && git pull
cd /opt/af3-cache/deploy/jetstream2
cp auth.yaml.example auth.yaml && chmod 600 auth.yaml
grep -n '^enabled:' auth.yaml                       # enabled: false
$EDITOR auth.yaml     # client_id, client_secret, accepted_audiences, group strings
```

Keep `enabled: false` for the first deploy. The client ID and secret can stay
at `CHANGE-ME` until stage 2 (they must be non-empty, nothing more, while the
policy is disabled).

Build the new image without starting it, then check the file with it:

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml build api
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml run --rm --no-deps \
  --entrypoint 'python -m app.core.auth_config /etc/af3cache/auth.yaml' api
```

`OK: /etc/af3cache/auth.yaml` followed by one line per route entry means the
file is valid; `INVALID: ...` names the problem and exits 1. The check uses
the compose mount, so it also proves the mount is in place. Run the same
command before **every** later recreate of `api` that follows an `auth.yaml`
edit. It does not check that every route of the app is covered — only startup
does — so also read the api log after each recreate.

From the moment `build api` finishes, `af3cache-api:latest` is the new code
while the old container keeps running. Do not leave the instance in this
state: anything that recreates `api` now would start the new image against
the old schema. Go straight on.

### First deploy (migration 0018)

> **`auth.yaml` and the compose mount must both be in place before the new
> image starts.** The file is mandatory in every mode. Without it the api
> exits at startup (`auth config '/etc/af3cache/auth.yaml' not found`, or
> `is a directory` when the host file was missing and Docker created a
> directory for the mount) and the healthcheck never passes.

> **From migration 0018 on, API-key uploads stop publishing as
> OSG-Generated — at once, and regardless of `enabled`.** 0018 replaces the
> requester-name patterns of 0017 (`msa_sources.authorized_requesters`) with
> a `publish_source` the api sets from the caller's *verified* identity.
> Uploads that today match a name pattern under the shared API key publish as
> community-contributed from this step until those jobs send a CILogon token
> whose holder is in the admins group **and** the policy is enabled. Uploads
> still in flight when the migration runs publish as community-contributed
> too. Rows already published are not touched. If that gap is not acceptable
> yet, do not deploy.

The migration adds a nullable column, replaces one function and updates one
row. Run it with the api stopped, as for 0017:

```bash
cd /opt/af3-cache/deploy/jetstream2
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml stop api
docker compose -f docker-compose.prod.yml --profile tools run --rm --build migrate
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic current' migrate            # -> 0018 (head)
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
               up -d --no-build --force-recreate api
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml ps      # api healthy
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml logs --tail=100 api | grep 'auth: loaded'
# auth: loaded /etc/af3cache/auth.yaml: enabled=False enforcement=monitor issuer=https://cilogon.org groups=... routes=8
```

`caddy` is not recreated: the Caddyfile changed only in a comment. The device
login stream needs no proxy setting (Caddy flushes a response of unknown
length immediately), and `flush_interval -1` must not be added, because it
stops Caddy cancelling the upstream request when a client disconnects. The outage is the window
between `stop api` and the api turning healthy.

If the api does not become healthy, read `logs --tail=50 api`: an `auth.yaml`
problem is reported in one line that names it, including
`route(s) not covered by any routes: entry` when the app mounts a route the
file has no entry for.

### Staged rollout

Each stage is an `auth.yaml` edit, a check, and a recreate of `api` only. Each
is reversed by undoing the edit and recreating again.

```bash
cd /opt/af3-cache/deploy/jetstream2
$EDITOR auth.yaml
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml run --rm --no-deps \
  --entrypoint 'python -m app.core.auth_config /etc/af3cache/auth.yaml' api
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
               up -d --no-build --force-recreate api
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml logs --tail=100 api | grep 'auth: loaded'
```

Recreating `api` empties the inbound token cache and resets rate-limit
counters and pending device logins; with the policy on, expect one CILogon
userinfo call per live token right after each recreate.

| Stage | `auth.yaml` | Behaviour | Watch before moving on |
|---|---|---|---|
| 1. Disabled | `enabled: false` | As before the feature: query public and unlimited, uploads behind `API_KEYS`, admin behind `ADMIN_API_KEY`. Proves the build, the mount and the config load. The only change is the OSG-Generated note above. | api healthy; `auth: loaded` in the log; the Phase 8 curls; cron helpers (`sweep_ingestions.log`) still succeeding; 5xx alert quiet |
| 2. Monitor | `enabled: true`, `enforcement: monitor`, real client ID / secret, `api_key` / `admin_key` listed on every gated tier | Uploads and admin need a valid credential: the key, or a token that satisfies the tier. Query stays open and unlimited. Group failures on query routes, limits, concurrency caps and device-flow requirements are counted and logged only. | see below |
| 3. Enforce | `enforcement: enforce` — on the dev instance first, then production | Everything in the file applies: anonymous `/v1/query` is rate-limited per IP, token-less `/v2/query`, uploads and admin calls get a device login instead of an answer. | `af3cache_rate_limit_total{result="limited"}`, `af3cache_app_errors_total{code=~"unauthenticated\|forbidden\|rate_limited\|idp_unavailable"}`, `af3cache_device_flow_pending`, cron logs |
| 4. Remove keys, per tier | drop `api_key` from the uploads tier (and the `/v1/query` member tier); later `admin_key` from the admin tier | That route accepts tokens and device logins only. | `af3cache_auth_total{method="api_key"}` flat at zero **before** the edit |

What to watch in stage 2, which should run long enough to cover a normal
week of job traffic:

- **Job tokens are accepted.** `af3cache_auth_total{method="bearer",result="ok"}`
  rises once the wrapper sends tokens;
  `af3cache_token_cache_total{result="aud_mismatch"}` stays at zero (if not,
  add credmon's client ID to `accepted_audiences`).
- **What enforcing would do to anonymous `/v1/query`.**
  `af3cache_rate_limit_total{route="/v1/query",result="would_limit"}`. OSPool
  jobs behind one NAT address share a bucket; find the heavy addresses in the
  Caddy access log (`auth.md`, "Metrics") and size the anonymous limit, or get
  those jobs onto tokens, before stage 3.
- **Who would be refused.** `af3cache_auth_total{result="would_reject"}`.
- **Load on CILogon.** `af3cache_idp_requests_total{endpoint="userinfo"}` at
  about one call per live token per minute, `result="unavailable"` near zero.
- **Token-less `/v2/query` callers.** Scripts that call `/v2/query` without a
  credential keep working in monitor mode and break at stage 3 (they get a
  held stream instead of JSON). Give them a token or `?auth=none` first.

In monitor mode a key is accepted on uploads and admin only while the tier
lists its type, so do not remove `api_key` / `admin_key` from a gated tier
before stage 3. A request with no credential to those routes still gets the
old immediate 401 (`{"detail": ...}`), not a device prompt.

Stage 4 has one hard dependency: `admin_key` can be removed only once cron,
the maintenance helpers and the NR-BLAST box (which posts results with the
admin key) have a non-interactive token credential. How they get one is not
decided (`auth.md`, "Open items"); until then `admin_key` stays on the admin
tier.

### Verification

Run through the public hostname (through Caddy), not against `api:8000`: the
streaming and the aborted-connection behaviour depend on the edge.

```bash
cd /opt/af3-cache/deploy/jetstream2
H=$(grep '^PUBLIC_HOST='   .env.api | cut -d= -f2)
JOB=$(grep '^API_KEYS='    .env.api | cut -d= -f2)
ADM=$(grep '^ADMIN_API_KEY=' .env.api | cut -d= -f2)
TOKEN=...       # CILogon access token of an account in the users group, e.g. the
                # content of $_CONDOR_CREDS/<service>.use from a running job
ADMTOKEN=...    # same, for an account in the admins group
Q='{"sequence":"MKTAYIAK"}'
metric() { docker exec af3cache-api-1 python -c \
  "import urllib.request;print(urllib.request.urlopen('http://localhost:8000/metrics').read().decode())" \
  | grep "^$1"; }
```

**Public routes** (every mode):

```bash
curl -sk https://$H/healthz                                              # {"status":"ok"}
curl -sk -o /dev/null -w '%{http_code}\n' https://$H/v1/stats            # 200
curl -sk -o /dev/null -w '%{http_code}\n' https://$H/metrics             # 404 (blocked at the edge)
```

**`/v1/query`** (anonymous tier, hint, limit; enforce):

```bash
# anonymous: 200, hint headers, "notice" in the body
curl -sk -D - https://$H/v1/query -H 'content-type: application/json' -d "$Q" \
  | grep -i -E '^HTTP|x-access-hint|x-ratelimit-remaining|notice'
# loop past the anonymous limit: 200s, then 429 with Retry-After
for i in $(seq 1 120); do curl -sk -o /dev/null -w '%{http_code}\n' https://$H/v1/query \
  -H 'content-type: application/json' -d "$Q"; done | sort | uniq -c
curl -sk -D - -o /dev/null https://$H/v1/query -H 'content-type: application/json' -d "$Q" \
  | grep -i -E '^HTTP|retry-after'
# same loop with a member token: all 200, no hint
for i in $(seq 1 120); do curl -sk -o /dev/null -w '%{http_code}\n' https://$H/v1/query \
  -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' -d "$Q"; done | sort | uniq -c
```

**`/v2/query`** (token, bad token, device login; enforce):

```bash
curl -sk https://$H/v2/query -H "Authorization: Bearer $TOKEN" \
     -H 'content-type: application/json' -d "$Q"                         # plain JSON, 200
curl -sk -o /dev/null -w '%{http_code}\n' https://$H/v2/query -H 'Authorization: Bearer not-a-token' \
     -H 'content-type: application/json' -d "$Q"                         # 401
curl -sk -o /dev/null -w '%{http_code}\n' "https://$H/v2/query?auth=none" \
     -H 'content-type: application/json' -d "$Q"                         # 401, no stream
# no credential: prints https://cilogon.org/device/?user_code=..., waits; approve it
# in a browser -> "Authenticated." and the JSON result as the last line
curl -Nk -X POST https://$H/v2/query -H 'content-type: application/json' -d "$Q"; echo "curl exit=$?"
# same, as JSON events
curl -Nk -X POST https://$H/v2/query -H 'Accept: application/x-ndjson' \
     -H 'content-type: application/json' -d "$Q"
```

Repeat the token-less call three more times: approve with an account outside
the group (last line is the 403 body with the enrollment URL and message),
deny it at CILogon, and let it time out (set `device_flow.max_wait_seconds`
low on the dev instance). In all three the last line is the error body and
`curl exit=` is non-zero (18, or 92 over HTTP/2) although the HTTP status was
200. No token text may appear in the output or in `docker logs af3cache-api-1`.

**Uploads** (requester from the token, publish source; monitor or enforce):

```bash
SHA=$(printf x | sha256sum | cut -d' ' -f1)
# token caller with a spoofed body requester
curl -sk https://$H/v1/uploads/request -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d "{\"sequence\":\"MKTAYIAKQRW\",\"db_version\":\"auth-test\",\"declared_size_bytes\":321,\
\"declared_sha256\":\"$SHA\",\"requester\":\"someone-else\"}"
# key caller: still accepted while the uploads tier lists api_key
curl -sk https://$H/v1/uploads/request -H "X-API-Key: $JOB" \
  -H 'content-type: application/json' \
  -d "{\"sequence\":\"MKTAYIAKQRY\",\"db_version\":\"auth-test\",\"declared_size_bytes\":321,\
\"declared_sha256\":\"$SHA\",\"requester\":\"someone-else\"}"
# repeat the first call with $ADMTOKEN and a third sequence, then:
docker compose -f docker-compose.prod.yml exec -T db psql -U af3 -d af3cache -c "
select created_at, requester, publish_source, status from msa_ingestions
where db_version = 'auth-test' order by created_at;"
```

Expected: the token rows carry the token's identity (`eppn`, else `email`,
else `sub`) in `requester`, not `someone-else`; the key row carries
`someone-else`; `publish_source` is `OSG-Generated` only on the `$ADMTOKEN`
row and NULL on the others. To confirm the publish itself, upload and complete
one object as an admins-group member (the entry is published as
`OSG-Generated`) and one as a users-only member or with the API key
(community-contributed). The test rows above are never completed and are
expired by the sweeper after 24 h.

**Admin** (tier, enrollment pointer, keys, cron):

```bash
curl -sk https://$H/v1/admin/config -H "X-API-Key: $ADM"                  # 200 while admin_key is listed
curl -sk https://$H/v1/admin/config -H "Authorization: Bearer $ADMTOKEN"  # 200
curl -sk https://$H/v1/admin/config -H "Authorization: Bearer $TOKEN"     # 403, enrollment url + message
curl -sk https://$H/v1/admin/auth/cache -H "X-API-Key: $ADM"              # cache counts, no tokens or claims
helpers/sweep_ingestions.sh && tail -2 /mnt/pgdata/backups/sweep_ingestions.log
```

**Token cache** (one upstream call per token per window):

```bash
metric af3cache_idp_requests_total | grep userinfo
# 50 parallel requests with one token the cache has not seen (a freshly issued
# one, or flush first: curl -sk -X POST https://$H/v1/admin/auth/cache/flush -H "X-API-Key: $ADM")
seq 1 50 | xargs -P 50 -I{} curl -sk -o /dev/null https://$H/v1/query \
  -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' -d "$Q"
metric af3cache_idp_requests_total | grep userinfo      # result="ok" rose by exactly 1
# again within 60 s: no rise
```

**CILogon outage** (dev instance only): point `issuers.cilogon.issuer` at a
dead host, or block egress to cilogon.org briefly, with a token already in the
cache. The cached token still uploads, `/v1/admin/config` with a token
answers 503 `idp_unavailable`, `/v1/query` with an unseen token answers
through the anonymous tier, and the admin key still works.

**Config is live** — edit a tier's `per_minute`, check, recreate `api`, and
confirm with the loop above that the new limit applies.

**Prometheus / Grafana** — the auth, tier, limit and device-flow counters
move; the 5xx alert stays quiet (401, 403 and 429 are not 5xx; a burst of 503
`idp_unavailable` during a CILogon outage is).

### Rollback

Three levels. Use the lowest one that fixes the problem.

**1. Fast: switch the policy off.** Behaviour returns to public query routes
and API keys. No rebuild, no schema change; the token cache and limits simply
stop being consulted.

```bash
cd /opt/af3-cache/deploy/jetstream2
sed -i 's/^enabled:.*/enabled: false/' auth.yaml && grep -n '^enabled:' auth.yaml
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
               up -d --no-build --force-recreate api
```

Going back one stage instead (enforce to monitor) is the same command with
`s/^enforcement:.*/enforcement: monitor/`. Neither brings back the
OSG-Generated flip for API-key uploads; that is level 3.

**2. Full: previous image and config.** Needs the rollback points taken before
deploying.

```bash
cd /opt/af3-cache/deploy/jetstream2
cp -p docker-compose.api.yml.pre-oidc docker-compose.api.yml
cp -p Caddyfile.pre-oidc              Caddyfile
cp -p .env.api.pre-oidc               .env.api
docker tag af3cache-api:pre-oidc af3cache-api:latest
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
               up -d --no-build --force-recreate api caddy
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml ps
```

`--no-build` is what makes this a rollback: the source tree still holds the
new code, so any `up --build` / `build api` from it would put the new image
back under `latest`. Check out the previous commit before the next rebuild.
The previous image runs unchanged against the 0018 schema (it ignores the new
column), so no downgrade is needed for it to work. `auth.yaml` can stay where
it is; nothing mounts it any more.

**3. Optional: migration downgrade.** Only needed to bring the requester-name
pattern flip back (API-key uploads matching `authorized_requesters` publish as
OSG-Generated again). The downgrade restores the 0017 function and the two
seeded patterns. Run it with the api stopped and **only together with level
2**: the new image must never run against the 0017 schema.

```bash
cd /opt/af3-cache/deploy/jetstream2
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml stop api
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic downgrade 0017' migrate
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic current' migrate            # -> 0017
# then level 2 (restore files, retag, up -d --no-build --force-recreate api caddy)
```

No `--build` here either: the downgrade needs the `migrate` image built
during the deploy, which contains migration 0018. Run it before checking out
older source. Requester values written while the policy was enabled stay as
written.

---

## Migration 0019 (entry visibility and ownership)

Deploy and rollback steps, and what changes for hand-written SQL, are in
[private-entries.md](private-entries.md#deploying-migration-0019).

---

## Migration 0021 (in-flight claims)

Additive (one `UNLOGGED` table, one nullable column on `msa_ingestions`), so
it can be applied with the api up. The api needs a `/v1/in-flight/**` entry
in its `auth.yaml` (copy it from `auth.yaml.example`): without one it refuses
to start, as for any route the policy does not cover.

### Re-stamping a database that ran in-flight claims as 0018

In-flight claims were first deployed, from their own branch, as revision
`0018`. That number now belongs to the publish-source migration, and in-flight
claims are `0021`. A database from that deployment says `0018` in
`alembic_version` while holding the *wrong* 0018: a plain `migrate` would skip
the real 0018 and run 0019 against a schema that lacks
`msa_ingestions.publish_source`.

Tell which database you have:

```sql
select version_num from alembic_version;
select to_regclass('public.msa_in_flight_claims') is not null as has_claims,
       exists (select 1 from information_schema.columns
               where table_name = 'msa_ingestions'
                 and column_name = 'publish_source') as has_publish_source;
```

`has_publish_source = true`: nothing to do, run `migrate` as usual.
`0018` with `has_claims = true` and `has_publish_source = false`: re-stamp
**before** the first `migrate` with the new image, api stopped, after a backup
(`helpers/backup.sh`):

```bash
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic stamp 0017' migrate
docker compose -f docker-compose.prod.yml --profile tools run --rm migrate
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic current' migrate            # -> 0021 (head)
```

`migrate` then applies 0018 to 0020 for real; 0021 is written with
`if not exists` and leaves the existing table, its open claims and the column
untouched. 0018 changes who publishes as OSG-Generated: read
[First deploy (migration 0018)](#first-deploy-migration-0018) first.

---

## Updating an instance afterwards

```bash
cd /opt/af3-cache
git pull
docker compose -f deploy/jetstream2/docker-compose.prod.yml \
               -f deploy/jetstream2/docker-compose.api.yml up -d --build api
```

`.env.api` / `.env.prod` / `namespaces.yaml` / `auth.yaml` sit inside the tree
but are gitignored, so a pull never touches them. A pull can add a route that
`auth.yaml` has no entry for; the new image then refuses to start until the
file covers it (Phase 11, `auth.md` "Startup validation"), so read the api log
after every update. Do not rsync over a git working tree.

If the update carries a migration (a new file under `migrations/versions/`),
run it BEFORE starting the new image — new code may insert into columns the
old schema lacks. For a migration that rewrites a big table (0016 backfills
`msa_ingestions.namespace` and builds an index: seconds, but it blocks writes
to that table meanwhile) stop the api first so the whole outage is one window:

```bash
docker compose -f deploy/jetstream2/docker-compose.prod.yml \
               -f deploy/jetstream2/docker-compose.api.yml stop api
docker compose -f deploy/jetstream2/docker-compose.prod.yml --profile tools run --rm migrate
docker compose -f deploy/jetstream2/docker-compose.prod.yml \
               -f deploy/jetstream2/docker-compose.api.yml up -d --build api
docker exec af3cache-db-1 psql -U af3 -d af3cache -c 'vacuum analyze public.msa_ingestions'
```

## Adding a second OSDF namespace

1. Get the namespace's issuer URL (`https://<origin>:<port>/api/v1.0/issuer/ns/<namespace>`)
   and the private key that mints for it; put the key on the host and add a
   `volumes:` line in `docker-compose.api.yml` mounting it read-only under
   `/keys/`.
2. Add the entry to `namespaces.yaml` (`namespace`, `issuer`, `private_key`
   = the in-container path, `capacity_tb`; keep `enabled: false` until the
   origin has been proven with a manual `pelican token create ... --issuer
   ... --scope-path ...` + `pelican object put` from inside the container).
3. `docker compose -f ... -f ... -f ... up -d --force-recreate api`; the
   startup log lists the loaded namespaces.
4. Make the template spread writes: the live `osdf_namespace_template`
   hardcodes `af3-msa-library`, so nothing lands in the new store until it
   contains `{namespace}` —
   `PUT /v1/admin/config {"osdf_namespace_template": "osdf:///{namespace}/community-contributed/{ingestion_id}.a3m"}`
   (the validator also wants `{seq_hash}` and `{source_slug}`; any layout
   that keeps `{ingestion_id}` unique per object is fine).
5. Flip `enabled: true`, recreate `api` again, then watch
   `GET /v1/admin/namespaces` and the "af3-cache namespaces" dashboard: new
   objects should appear under both stores, headroom alerts stay Normal.

Draining a store is the reverse: `enabled: false` + recreate. Its rows keep
re-requesting tokens; it just receives nothing new. Never delete an entry
that still has `msa_ingestions` rows.

## Pitfalls

Each of these was hit for real while building `af3-dev`.

| Symptom | Cause | Fix |
|---|---|---|
| `df -h /mnt/pgdata` shows `/dev/sda1` | `/mnt/pgdata` is a real directory on the root disk; Postgres would initdb there and ignore the volume | Phase 2 — `rmdir` it, then symlink, then `mkdir` through the link |
| `ln: failed to create symbolic link '/mnt/pgdata/<name>': File exists` | `ln -s` was pointed at an existing *directory*, so it created the link inside it | Remove the stray inner symlink, `rmdir` the directory, re-link |
| Restore prints dozens of `already exists` errors, then FK violations on `msa_cache_entries` / `msa_ingestions` | `migrate` ran before the restore, so the FKs were enforced *during* `COPY` instead of being added after it; the affected tables end up **empty** | Phase 6 B — `DROP DATABASE ... WITH (FORCE)`, recreate, restore with `ON_ERROR_STOP=1 --single-transaction` |
| Restore appears to work but the API returns `found:false` for everything | `msa_sequences` loaded, `msa_cache_entries` did not | Same as above; verify with the row-count query |
| `api` container starts but classification/token issuance misbehaves | a bind-mounted host path did not exist, so Docker created an empty directory over it | Phase 5 |
| `api` restarts in a loop, log says `auth config ... not found` / `is a directory` / `invalid:` / `route(s) not covered` | `auth.yaml` is missing, was missing when the container was created (Docker made a directory for the mount), fails validation, or lacks an entry for a route the app mounts | Phase 4 / Phase 11 — create or fix the file, check it, `up -d --no-build --force-recreate api` |
| Cron backup silently stops producing dumps | helper scripts resolve `./.env.prod` and the compose file relative to `helpers/` | Phase 9 |

## Corrections to the phase-1/2 runbooks

`README.md` and `README-phase2.md` predate the current deployment; where they
disagree with this file, this file is right.

- **Volume**: they describe `mkfs.ext4` + a `LABEL=pgdata /mnt/pgdata` fstab
  entry. That is not how `af3-caching` is set up — there is no such fstab line;
  Exosphere mounts the volume at `/media/volume/<name>` and `/mnt/pgdata` is a
  symlink to it. `restart_procedures.md`'s claim that `/mnt/pgdata` is
  "`/etc/fstab`-mounted" is likewise wrong.
- **Alembic head** is `0021`, not `0008`.
- **Code delivery**: `README-phase2.md` §1 documents an rsync from a Mac. That
  predates the git repo; use `git clone` / `git pull`.
- **`osdf_namespace_template`**: the code default is
  `osdf:///af3-msa-library/community-contributed/{ingestion_id}.a3m`, not the
  `pelican://{namespace}/...` form the phase-1 doc quotes.
- **Helper scripts** moved into `helpers/` and the docs into `docs/`; paths in
  the older files still point at the old locations.

## Similarity search (MMseqs2) — modes and how to switch

`POST /v2/query` with `"similarity_search": true` runs an MMseqs2 search over
every sequence that has an **active** cache entry when the exact lookup misses.
Everything lives under `app/services/similarity/`; the binary is baked into the
image (Dockerfile `mmseqs` stage). Two target strategies, `SIMILARITY_DB_MODE`:

| mode | what a request does | operations |
|---|---|---|
| `ephemeral` (default) | dumps the active table into a private `query_similarity_*` temp dir, `createdb` + `createindex`, searches, deletes the dir | none — but the whole table is rebuilt per request; keep `SIMILARITY_MAX_CONCURRENT=1` and `SIMILARITY_MMSEQS_SPLIT_MEMORY_LIMIT` set, watch `af3cache_similarity_stage_seconds` |
| `snapshot` | searches the indexed nightly generation and the unindexed hot delta under `SIMILARITY_DB_ROOT`, merges, dedups | needs the two builders below on cron |

**Measured on the production table, 2026-09-04** (597k active sequences,
257 MB FASTA; 8-CPU VM; mmseqs 18-8cc5c, 4 threads, `--split-memory-limit 2G`):

| stage | wall | peak RSS |
|---|---|---|
| dump (psql) | 1.8 s | — |
| `createdb` | 2.1 s | 0.27 GB |
| `createindex` | 31.3 s | **1.8 GB** (3.1 GB on disk) |
| `search`, indexed | 0.33 s | 0.25 GB |
| `search`, NO index | 0.31 s | 0.25 GB |

Same 7 hits either way. For a single-query ephemeral search the precomputed
index buys nothing and costs ~31 s plus 1.8 GB RAM per request — more than the
api container's `mem_limit: 2g`. So in ephemeral mode either set
`SIMILARITY_EPHEMERAL_INDEX=false` (request ≈ 5 s, ~0.3 GB) or raise
`mem_limit` before enabling. The index pays off only in snapshot mode, where the
nightly builds it once and every request reuses it.

**Enabling snapshot mode** (all config; no code or schema change):

1. Phase 5: `/mnt/pgdata/similarity` exists and is bind-mounted (`docker-compose.api.yml`).
2. In `.env.api` set `SIMILARITY_NIGHTLY_BUILD_ENABLED=true` and
   `SIMILARITY_DELTA_BUILD_ENABLED=true`; `docker compose -f docker-compose.api.yml up -d api`.
3. Run the nightly ONCE by hand and check it: `helpers/similarity_nightly.sh`,
   then `curl -sk https://$H/v1/admin/similarity/status -H "X-API-Key: $ADM"`
   shows `nightly.generation` and `nightly.indexed: true`.
4. Run `helpers/similarity_delta.sh` once (an empty delta is fine).
5. Uncomment the two cron lines in Phase 9.
6. Set `SIMILARITY_DB_MODE=snapshot` in `.env.api` and restart `api`.
   Flipping back is `SIMILARITY_DB_MODE=ephemeral` + restart.

How the snapshot generations behave: every build writes a NEW immutable dir
(`nightly-build-<ts>-DB/`, `delta-<ts>-DB/`) with `targetDB*` and a
`manifest.json` (Postgres high-water mark + snapshot time captured in the same
repeatable-read transaction as the dump), then atomically swaps the
`nightly-buildDB` / `deltaDB` symlink. A failed build leaves the active symlink
untouched. The delta is always a FULL rebuild of everything newer than the
**active nightly's** manifest (never "since the last delta"), so a new nightly
automatically shrinks the next delta to zero. Old generations are deleted only
after `SIMILARITY_*_RETENTION_MINUTES` (default 60) and never while they are the
active target, so in-flight requests that resolved the old symlink finish
safely. Requests resolve both symlinks once, up front.

Kill switches: `SIMILARITY_SEARCH_ENABLED=false` makes opted-in requests return
409 `similarity_disabled` (exact lookups unaffected); the builders answer 409
`similarity_build_disabled` while their flags are false.

## Reclassification export (NR BLAST)

Job uploads publish cache entries with `species = query_name = 'Pending
Classification'` (the in-app sweep only handles `Unclassified`). Those rows are
labelled by an external pipeline on the NR BLAST box
(`exouser@149.165.171.231`), which POSTs one result per sequence to the existing
`POST /v1/admin/reclassify`. This VM's side is **driven by the API**: the api
container exports the pending set, scp's it to the box and runs the box's
tools over ssh, so the same call works from cron, from a shell with the admin
key, or from anywhere else. The two cron helpers are thin `curl` wrappers.

```
host cron (exouser)              api container                               BLAST box
30 0 * * *  reclassify_export.sh
  POST /v1/admin/classification/jobs/submit
                                 export pending set -> temp FASTA
                                 scp  ────────────────────────────────────▶ /media/volume/mmseq2-data/inbox/pending-<ts>.fa
                                 ssh reclass-submit inbox/<file> ◀──────── job id, returns at once
                                 insert reclass_jobs (QUEUED); 201 {job}
*/10 * * * * reclassify_poll.sh
  POST /v1/admin/classification/jobs/poll
                                 no QUEUED/RUNNING rows -> [] with NO ssh
                                 else per job: ssh reclass-status <job> ◀── JSON
                                               update reclass_jobs; terminal
                                               status stops further polling
                                                                    ◀──── meanwhile the box POSTs
                                                                          /v1/admin/reclassify per sequence
```

Remote contract: `reclass-submit inbox/<file>` prints a job id
(`20260905T071245Z-64839f`); `reclass-status <job>` prints one JSON object with
`status ∈ QUEUED|RUNNING|DONE|FAILED|KILLED|UNKNOWN`, `records`,
`posted_so_far`, `summary {rows, status_200, status_NO_HIT, …}`, timestamps,
`exit_code`, `log_tail`. The box forgets jobs after **15 days** (then
`UNKNOWN`, exit 2); the `reclass_jobs` row here is the durable record. The
box's `reclass.sh` needs OUR admin key to post results: it reads
`~/reclass/.api_key` (mode 600) there.

Endpoints (admin tier of `auth.yaml`: the admin key while the tier lists
`admin_key`, or a token of an admins-group member):

| route | does |
|---|---|
| `POST /v1/admin/classification/jobs/submit` (body `{min_length?, max_length?, limit?}`) | export → scp → `reclass-submit` → record; 201 with the job. 409 `reclass_nothing_pending` when the export is empty, 409 `reclass_submit_in_progress` while another submit runs, 503 `reclass_remote_unavailable` on ssh/scp failure (nothing recorded). Synchronous, ~10–60 s. |
| `POST /v1/admin/classification/jobs/poll` | `reclass-status` for every QUEUED/RUNNING job; `{polled: [{previous_status, job}], failed: [{job_id, error}]}`. No ssh when nothing is active. |
| `POST /v1/admin/classification/jobs/{id}/poll` | poll one job (any status). |
| `GET /v1/admin/classification/pending.fa` (`?min_length=`, `?max_length=`, `?limit=`) | the export on its own (what submit uploads); headers `X-Sequence-Count`, `X-Min-Length`. |
| `GET /jobs[?active=true]`, `GET /jobs/{id}`, `POST /jobs`, `PUT /jobs/{id}/status` | job records; the last two exist for out-of-band submissions. |

Settings (`.env.api`): `RECLASS_EXPORT_MIN_LENGTH` (30), `RECLASS_REMOTE`,
`RECLASS_REMOTE_DATA_DIR`, `RECLASS_REMOTE_SUBMIT` / `RECLASS_REMOTE_STATUS`
(absolute paths: `~/.local/bin` is not on a non-interactive ssh PATH),
`RECLASS_SSH_KEY_FILE`, `RECLASS_KNOWN_HOSTS_FILE`. Helper env: `MIN_LENGTH`,
`MAX_LENGTH`, `LIMIT` (request body), e.g. `LIMIT=50 helpers/reclassify_export.sh`.

### One-time setup: the container's ssh identity

The api container carries `openssh-client` (Dockerfile) but **no key**. Give it
a dedicated key and a pinned host key, both bind-mounted read-only
(`docker-compose.api.yml` → `/keys/reclass_ed25519`, `/keys/reclass_known_hosts`).
Never reuse a personal key: this one can be revoked on the box alone.

```bash
# on this VM
ssh-keygen -t ed25519 -N "" -C "af3cache-api reclass $(hostname)" -f ~/.ssh/reclass_ed25519
ssh-keyscan -t ed25519 149.165.171.231 > ~/.ssh/reclass_known_hosts   # pin the host key
cat ~/.ssh/reclass_ed25519.pub                                          # -> authorized_keys on the box
```

On the BLAST box, add that public key to `~/.ssh/authorized_keys`. Plain is
fine to start; the hardened form restricts the key to exactly what the api
does (upload into the inbox, submit, status) via a forced-command wrapper:

```
restrict,command="/home/exouser/reclass/api-gate" ssh-ed25519 AAAA... af3cache-api reclass
```
```bash
#!/usr/bin/env bash   # /home/exouser/reclass/api-gate  (chmod 755)
set -euo pipefail
case "${SSH_ORIGINAL_COMMAND:-}" in
  "scp -t /media/volume/mmseq2-data/inbox/"*)         exec $SSH_ORIGINAL_COMMAND ;;   # legacy scp
  "/home/exouser/.local/bin/reclass-submit inbox/"*)  exec $SSH_ORIGINAL_COMMAND ;;
  "/home/exouser/.local/bin/reclass-status "*)        exec $SSH_ORIGINAL_COMMAND ;;
  *) echo "api-gate: refused: ${SSH_ORIGINAL_COMMAND:-<none>}" >&2; exit 126 ;;
esac
```
(Newer OpenSSH `scp` uses the SFTP protocol; if uploads fail with the gate in
place, either allow `internal-sftp` there or pass `-O` to scp via
`RECLASS_SCP_BINARY` wrapper. Test with `LIMIT=5` before relying on it.)

Then, on this VM: set `RECLASS_SSH_KEY_FILE=/keys/reclass_ed25519` and
`RECLASS_KNOWN_HOSTS_FILE=/keys/reclass_known_hosts` in `.env.api`, rebuild
`api` (the image gained openssh-client), and smoke-test:

```bash
cd /opt/af3-cache/deploy/jetstream2
H=$(grep '^PUBLIC_HOST=' .env.api | cut -d= -f2); ADM=$(grep '^ADMIN_API_KEY=' .env.api | cut -d= -f2)
docker exec af3cache-api-1 ssh -i /keys/reclass_ed25519 -o IdentitiesOnly=yes \
  -o UserKnownHostsFile=/keys/reclass_known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes \
  exouser@149.165.171.231 /home/exouser/.local/bin/reclass-status nosuchjob   # UNKNOWN JSON, exit 2
curl -sk -X POST "https://$H/v1/admin/classification/jobs/submit" -H "X-API-Key: $ADM" \
     -H 'content-type: application/json' -d '{"limit": 50}' | python3 -m json.tool      # 201, job_id
curl -sk -X POST "https://$H/v1/admin/classification/jobs/poll" -H "X-API-Key: $ADM" | python3 -m json.tool
LIMIT=50 helpers/reclassify_export.sh && helpers/reclassify_poll.sh              # the cron path
```

Then install the two cron lines in Phase 9. Logs:
`/mnt/pgdata/backups/reclassify_export.log`, `…/reclassify_poll.log`, the api's
`af3cache.reclass*` / `af3cache.classification_export` lines in
`docker logs af3cache-api-1`, and the remote per-job log the box keeps.
Consecutive nightly exports overlap while a multi-day job is still running;
that is by design (the box queues, the callback only touches rows still
pending). Re-ingesting a sequence resets it to pending, so it simply appears in
a later export. `/mnt/pgdata/reclass` (Phase 5) is no longer written by the
API-driven path; the box retains each job's input (`input_retained`) instead.

Grafana's "Classification (NR-BLAST reclassification)" row shows the
classified / pending / unclassified split of ACTIVE entries (percent and count)
and the active / failed job counts, from the `af3cache_classification_count`
and `af3cache_reclass_jobs_count` gauges in `monitoring/postgres_queries.yaml`
(both need the Phase 10 exporter grants).
