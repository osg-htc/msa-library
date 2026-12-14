# af3-cache on Jetstream2 — API + HTTPS (phase 2)

Adds the public FastAPI service in front of the phase-1 private DB:

```
OSPool job ──HTTPS──> Caddy (:443, auto LE cert) ──> api:8000 ──> db:5432
```

**Simulation mode**: `TOKEN_ISSUER_IMPL=dryrun` + `OSDF_CLIENT_IMPL=dryrun` —
the API runs the full lifecycle but **logs the exact `pelican token create` /
`pelican object get` commands instead of executing them** (the OSG issuer/store
credential isn't ready). Uploads publish trusting the job-declared sha/size.
Swap later to `TOKEN_ISSUER_IMPL=inprocess` (sign in process with the registry
key; `pelican` is the shell-out fallback) and `OSDF_CLIENT_IMPL=pelican` — no
other change.

Prereq: phase-1 DB is up (`docker compose -f docker-compose.prod.yml ps` shows
`db` healthy).

## 1. Re-sync the code (it changed since phase 1)

On your **Mac**:

```bash
cd /Users/damorales4/chtc_resources/af3-cache
rsync -avz --delete \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
  --exclude '.pytest_cache' --exclude '.ruff_cache' \
  --exclude '.env' --exclude '.env.*' --exclude '*.env*' \
  --exclude '.claude' \
  ./ exouser@af3-caching:/opt/af3-cache/
```

(`.env.prod`/`.env.api` on the VM are untouched — they're excluded both ways.)

## 2. Close the security-group gate + open HTTPS

In Exosphere/Horizon → Security Groups, end state **exactly**:

| Dir | Proto | Port | Remote | |
|---|---|---|---|---|
| in | TCP | 22 | 0.0.0.0/0 ::/0 | keep (SSH) |
| in | TCP | **80** | 0.0.0.0/0 | **add** (ACME challenge) |
| in | TCP | **443** | 0.0.0.0/0 | **add** (public API) |
| in | TCP | **Any** | 0.0.0.0/0 | **DELETE** ("expose all incoming ports") |
| in | ICMP / UDP 60000-61000 | | | keep (ping/Mosh, optional) |
| out | any | any | any | keep |

Postgres stays private (127.0.0.1-bound + no 5432 rule). Only 22/80/443 in.

## 3. Write `.env.api` (generated keys)

On the **VM**:

```bash
cd /opt/af3-cache/deploy/jetstream2
IP=$(curl -s ifconfig.me)            # the VM's public/floating IP
JOBKEY=$(openssl rand -hex 32)
ADMKEY=$(openssl rand -hex 32)
cat > .env.api <<EOF
API_KEYS=$JOBKEY
ADMIN_API_KEY=$ADMKEY
TOKEN_ISSUER_IMPL=dryrun
OSDF_CLIENT_IMPL=dryrun
PELICAN_NAMESPACES_FILE=/etc/af3cache/namespaces.yaml
PUBLIC_HOST=${IP}.sslip.io
CADDY_TLS=tls internal
EOF
chmod 600 .env.api
echo "PUBLIC_HOST=${IP}.sslip.io"
echo "JOB  X-API-Key: $JOBKEY"
echo "ADMIN X-API-Key: $ADMKEY"
```

The api also needs the access policy file, or it refuses to start. The example
ships with `enabled: false`, which is the key-only behaviour this runbook
describes (`auth.md` covers the file and the CILogon token model that replaces
the keys):

```bash
cp auth.yaml.example auth.yaml && chmod 600 auth.yaml
```

**Copy those two keys somewhere safe** — they're only in `.env.api` (mode 600,
gitignored). The job key goes to OSPool submitters; the admin key stays with you.

## 4. Bring up the API + Caddy

```bash
cd /opt/af3-cache/deploy/jetstream2
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml \
  up -d --build api caddy
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml ps
```

With `CADDY_TLS=tls internal` (sslip.io), Caddy issues a local cert instantly
— Let's Encrypt **rate-limits the shared `sslip.io` domain**, so a real LE cert
there is unreliable. For a trusted cert (required before real OSPool jobs),
point a domain you control at the floating IP and set `CADDY_TLS=` (empty) in
`.env.api`, then restart caddy. Watch startup:

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml \
  logs --tail=30 caddy
```

## 5. Verify (run from your Mac or anywhere)

```bash
H=<ip>.sslip.io
curl -s https://$H/healthz                       # {"status":"ok"} over real TLS
curl -s https://$H/v1/query -H "X-API-Key: $JOBKEY" \
  -H 'content-type: application/json' \
  -d '{"sequence":"MKTAYIAK"}'                    # {"results":[{"found":false}]}
curl -s https://$H/v1/admin/config -H "X-API-Key: $ADMKEY"
```

Exercise the **simulated** upload + see the logged pelican commands:

```bash
SHA=$(printf x | sha256sum | cut -d' ' -f1)
curl -s https://$H/v1/uploads/request -H "X-API-Key: $JOBKEY" \
  -H 'content-type: application/json' \
  -d "{\"sequence\":\"MKSIMSEQ\",\"db_version\":\"uniref-2026-01\",\
\"declared_size_bytes\":321,\"declared_sha256\":\"$SHA\"}"
# -> note ingestion_id + osdf:///af3-msa-library/community-contributed/<uuid>.a3m
#    osdf_uri + a SIMULATED token

# on the VM, see the exact command it WOULD have run:
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml \
  logs api | grep SIMULATE
# "SIMULATE token issuance — would run: pelican token create \
#  osdf:///af3-msa-library/community-contributed/<uuid>.a3m --write \
#  --issuer <ISSUER for unconfigured namespace> -k <PRIVATE_KEY> \
#  --scope-path <SCOPE_PATH> --lifetime 1200"
# (placeholders until namespaces.yaml exists; with it, the real issuer, key
#  path and --scope-path /community-contributed/<uuid>.a3m are logged)
```

Then `POST https://$H/v1/uploads/<id>/complete` (with the job key) → status
`uploaded - pending verification` straight away; a moment later `logs api`
shows the would-be `pelican object get …` and the `AVAILABLE` line, and the
entry is queryable. A second `POST …/complete` returns `available` (that is
how to poll). Browser: **https://<ip>.sslip.io/docs** (Swagger UI —
explore/admin with the keys).

Exercise the **in-flight claims** (a job saying "I am computing this one" —
same job key as uploads; none of this touches pelican, so it behaves the same
in simulation mode):

```bash
# claim -> the secret id + any OTHER open claims for the sequence
curl -s https://$H/v1/in-flight/claims -H "X-API-Key: $JOBKEY" \
  -H 'content-type: application/json' \
  -d '{"sequence":"MKSIMSEQ","db_version":"uniref-2026-01","seq_length":8,
       "requester":"me@example.edu","job_id":"12345.0",
       "expected_duration_seconds":7200}'
# -> {"in_flight_claim_id":"<uuid>","reason":null,"seq_hash":"<64-hex>",
#     "db_version":"uniref-2026-01","status":"claimed","started_at":"…",
#     "expires_at":"…","others":[]}
#    ("seq_hash":"<64-hex>" may be sent instead of "sequence" — exactly one)
#    in_flight_claim_id null + a "reason" = not recorded; carry on regardless
CLAIM=<uuid>                        # keep it private: it IS the credential

# anyone querying now sees the claim -- without id, requester or job_id
curl -s https://$H/v1/query -H 'content-type: application/json' \
  -d '{"sequence":"MKSIMSEQ"}'
# -> {"results":[{"seq_hash":"…","found":false,"hits":[],"in_flight":[
#      {"status":"claimed","db_version":"uniref-2026-01","seq_length":8,
#       "expected_duration_seconds":7200,"started_at":"…",
#       "last_heartbeat_at":null,"expires_at":"…","age_seconds":12}]}]}

# heartbeat (optional; body optional) -> expiry becomes now + 60 min
curl -s -X POST https://$H/v1/in-flight/claims/$CLAIM/heartbeat \
  -H "X-API-Key: $JOBKEY" -H 'content-type: application/json' \
  -d '{"status":"running","expected_duration_seconds":5400}'
# -> {"active":true,"status":"running","expires_at":"…","last_heartbeat_at":"…"}
#    unknown/expired id -> 200 {"active":false, …null…}: keep computing

# close-out: the normal upload request, plus the claim id (deletes the claim)
SHA=$(printf x | sha256sum | cut -d' ' -f1)
curl -s https://$H/v1/uploads/request -H "X-API-Key: $JOBKEY" \
  -H 'content-type: application/json' \
  -d "{\"sequence\":\"MKSIMSEQ\",\"db_version\":\"uniref-2026-01\",\
\"declared_size_bytes\":321,\"declared_sha256\":\"$SHA\",\
\"in_flight_claim_id\":\"$CLAIM\"}"
# -> the usual ingestion_id + osdf_uri + token; the claim is gone from /v1/query
#    (also deleted on 409 already_cached; an unknown/invalid id is ignored)

# OR release it without uploading (job decided to wait, or failed) -> 204 always
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE \
  https://$H/v1/in-flight/claims/$CLAIM -H "X-API-Key: $JOBKEY"
```

## 6. OSPool usage

Jobs hit `https://<ip>.sslip.io/v1/query` and `/v1/uploads/*` with header
`X-API-Key: <job key>`. That is the pre-CILogon arrangement: it holds while
`auth.yaml` has `enabled: false`, and afterwards for as long as the route
tiers list `api_key`. The target is `Authorization: Bearer <CILogon token>`
from `$_CONDOR_CREDS/<service>.use`; see `auth.md` for the credential types
and the 401 / 403 / 429 / 503 contract a job client must follow. The cert is normally trusted (Let's Encrypt) so no
`--insecure` / custom CA on execute nodes.

Recommended job flow with in-flight claims (`/v1/in-flight/*`, same header):

1. **Query** the sequence. A cached hit for your `db_version` → use it, done.
2. On a miss, look at `in_flight` in the result. If someone is already
   computing your `db_version`, **decide wait vs compute** from `age_seconds`,
   `expected_duration_seconds`, `last_heartbeat_at` and `expires_at`: waiting
   means re-querying later (the claim disappears when the other job requests
   its upload, and the hit appears shortly after, once that upload is
   verified — expect a short gap with neither); computing anyway is always allowed — the
   server never blocks a duplicate.
3. About to compute: **claim** (`POST /v1/in-flight/claims`) and keep
   `in_flight_claim_id` inside the job. Never log or share it — the id is what
   authorises heartbeat, release and close-out. `others` in the answer is a
   last look at anyone who claimed between your query and your claim.
4. Optional **heartbeat loop** while computing, e.g. every 10–15 min. Without
   one the claim lives 24 h from its start; once you heartbeat, the expiry is
   60 min after the *latest* heartbeat, so do not start a loop you will not
   keep up. `active: false` only means the claim is gone — keep computing.
5. **Upload request** as before, with `"in_flight_claim_id"` added to the
   body; that closes the claim. A job that gives up (or chose to wait after
   claiming) should `DELETE` its claim instead; if it cannot, expiry cleans up.

> **Every in-flight call is non-fatal.** Claims are informational and
> best-effort: a timeout, a 5xx, a 401, a null `in_flight_claim_id`, an
> `active: false` or a missing `in_flight` list must never fail or delay the
> job. Use a short curl timeout, ignore the outcome and carry on to the
> compute / upload exactly as if the feature did not exist.

## 7. Going live: real pelican token issuance + OSDF verify

Simulation → production is a config flip PLUS getting OSDF **credentials** into
the api container. The **pelican CLI itself is baked into the image**: the
Dockerfile's `pelican` stage downloads the pinned static release binary
(`PELICAN_VERSION`, set as a build arg in `docker-compose.api.yml`) to
`/usr/local/bin/pelican`. Bump the version there and rebuild to upgrade — and
never bind-mount a host pelican over that path, it would shadow the pinned
binary. Order:

**a. Mount only the creds into the api container** (adjust host paths in
`docker-compose.api.yml`):

```yaml
    volumes:
      - /home/exouser/.config/pelican:/root/.config/pelican:ro   # OSDF creds
      - /home/exouser/private-key.pem:/keys/community.pem:ro     # issuer key
```

**b. Write the namespace registry and flip `.env.api`:**

```bash
cp namespaces.yaml.example namespaces.yaml && chmod 600 namespaces.yaml
# edit: issuer URL, private_key: /keys/community.pem, capacity_tb
```
(mounted by `docker-compose.api.yml` at `/etc/af3cache/namespaces.yaml`; the
api will not start in inprocess/pelican mode without a valid one)

```
TOKEN_ISSUER_IMPL=inprocess     # or pelican: same token via `pelican token create`
OSDF_CLIENT_IMPL=pelican
PELICAN_TOKEN_BINARY=/usr/local/bin/pelican
OSDF_PELICAN_BINARY=/usr/local/bin/pelican
PELICAN_NAMESPACES_FILE=/etc/af3cache/namespaces.yaml
```

**c. Recreate, then PROVE pelican works in-container before trusting it:**

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml up -d --build --force-recreate api
docker exec af3cache-api-1 pelican --version                     # the baked-in version
docker exec af3cache-api-1 pelican object ls osdf:///af3-msa-library/    # read creds OK?
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml logs api | grep "inprocess issuer"
# kid=<thumbprint> must appear in <issuer host>/.well-known/issuer.jwks
```

**d. Bulk ingest MUST use `--skip-verify`.** With `OSDF_CLIENT_IMPL=pelican` the
two-phase EBI/ospool pipeline POSTs before phase 2 uploads, so a fetch-to-verify
would fail. Stop the running ingest and relaunch with the flag (publishes
trusting declared sha/size; *job* uploads still get real verify):

```bash
pkill -f ebi_msa_ingest.py; pkill -f ospool_msa_ingest.py
nohup python3 /opt/af3-cache/scripts/ebi_msa_ingest.py … --skip-verify >> … &
```

**e. The reaper now actually deletes.** `OSDF_CLIENT_IMPL=pelican` makes the
maintenance reaper run real `pelican object rm` on stale objects — confirm the
mounted creds can delete before enabling the maintenance cron.

Rollback: set both impls back to `dryrun`, `up -d --force-recreate api`.

## 8. Going to a real domain (trusted TLS)

Moving off `<ip>.sslip.io` + `tls internal` (self-signed) onto a domain you
control gets a publicly-trusted Let's Encrypt cert — which is what lets OSPool
execute nodes talk to the API **without** `-k`/custom-CA distribution. The stack
is built for it: **no Caddyfile or code change**, just a DNS record + two
`.env.api` values + updating clients.

**a. Get a domain / DNS control.** Either a subdomain under a zone you already
own (e.g. ask CHTC/campus IT for `af3-cache.chtc.wisc.edu`), or register one
(Cloudflare/Namecheap, self-service in minutes).

**b. Point it at the VM.** Create an **A record** `<fqdn>` → `149.165.170.71`
(the floating IP). **Keep that floating IP allocated** — releasing it breaks the
record. Verify before flipping anything:
```bash
dig +short <fqdn>        # must return 149.165.170.71
```

**c. Confirm the firewall** (already open from §2): Let's Encrypt HTTP-01 needs
:80 reachable from the internet, HTTPS needs :443. Both open to `0.0.0.0/0`.

**d. Flip Caddy — two env values, nothing else.** In `.env.api` (VM-local):
```
PUBLIC_HOST=af3-cache.chtc.wisc.edu     # your FQDN
CADDY_TLS=tls you@wisc.edu               # ACME contact (expiry/issue notices); empty also works
```
The Caddyfile already uses `{$PUBLIC_HOST}`/`{$CADDY_TLS}`, so just recreate
Caddy — it auto-obtains the cert on startup (persisted in the `caddy_data`
volume; auto-renews as long as :80 stays reachable):
```bash
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml up -d --force-recreate caddy
```

**e. Verify issuance:**
```bash
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml logs caddy \
  | grep -i 'certificate obtained'
curl -s https://<fqdn>/healthz           # NO -k needed anymore
```

**f. Update everything pointing at the old URL, dropping `-k`/`--insecure`:**
- ingest scripts (`ebi_msa_ingest.py` / `ospool_msa_ingest.py`): `--base-url
  https://<fqdn>`, remove `--insecure`
- the AF3 job client's API base URL → `https://<fqdn>`
- docs (top-level README "Deployment", this file's examples)
- unaffected: token scopes / `osdf://` object URIs (not the API hostname)

**Sequencing & gotchas:**
- **DNS first, then flip.** Caddy needs `<fqdn>` resolving to the VM (and :80
  reachable) at first issuance, or ACME fails. Confirm with `dig` before step d.
- **Rate limits go away.** `tls internal` existed only because sslip.io is a
  shared domain Let's Encrypt rate-limits; a domain you control isn't.
- Optional once stable: HSTS / security headers in the Caddyfile; a low A-record
  TTL during cutover so you can re-point quickly.
- Rollback: set `PUBLIC_HOST` back to `<ip>.sslip.io` and `CADDY_TLS=tls
  internal`, recreate caddy.

## Notes

- **Simulation** (default): tokens are `SIMULATED-TOKEN.<jti>` and uploads are
  published unverified (declared sha/size trusted). Section 7 is the real
  cutover. Simplest alternative to bind-mounting pelican is installing it in the
  Dockerfile.
- **Persistence**: all services `restart: unless-stopped` + Docker enabled on
  boot; LE certs persist in the `caddy_data` volume.
- **Auth**: keys are one credential type under the access policy in
  `auth.yaml`; which routes accept them, and CILogon tokens, is in `auth.md`.
- **Rotate keys**: add a second value to `API_KEYS` (comma-separated),
  `up -d api`, hand out the new one, later drop the old.
- **Logs**: `docker compose -f docker-compose.prod.yml -f docker-compose.api.yml
  logs -f api`.
