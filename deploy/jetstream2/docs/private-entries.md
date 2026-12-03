# Private entries: visibility and ownership

Every cache entry is `public` or `private`. Public is the default and is what
every entry created before migration 0019 is. A private entry is returned
only to its owner.

## The rule

A caller who is not the owner gets the same answer, on every route, as if the
private entry did not exist. The single definition of "may this caller read
this entry" is `app/services/entry_access.py`; no query compares owner
columns on its own. Sharing an entry with more people later is one more arm
in `readable_sql()` there.

## Who is an owner

The owner is the CILogon identity that requested the upload: the token's
`iss` and `sub`, stored as `owner_issuer` / `owner_sub` on `msa_ingestions`
and copied to `msa_cache_entries` at publish. It is never taken from the
free-text `requester` field (which stays what it was: eppn, email or sub for
token callers, the body value for key callers).

| Caller | Identity | Sees |
|---|---|---|
| CILogon token (bearer or device login) | `iss` + `sub` | public entries and their own private ones |
| API key, admin key | none | public entries |
| Anonymous | none | public entries |
| Anyone while `auth.yaml` is `enabled: false`, or let through as anonymous by `enforcement: monitor` | none | public entries |

The owner is recorded on every token upload, public or private. Uploads by
API key, `POST /v1/admin/ingest`, `scripts/bulk_ingest_sql.py` and
everything published before 0019 have no owner and are public.

Admins get no extra read access through the query routes. They see private
data only where operators already see everything: the admin routes, the
database console, backups and the exporter's aggregate counts.

## Uploading

`POST /v1/uploads/request` takes an optional `visibility`: `"public"`
(default) or `"private"`. A request without it behaves exactly as before.

- `private` without a token: `400 private_requires_identity`.
- `private` while `osdf_namespace_template` has no `{ingestion_id}`:
  `503 private_uploads_unavailable`. A name built from the sequence hash
  could be guessed by anyone who knows the sequence.
- `409 already_cached` is answered only for an entry the caller can read, and
  now carries that entry's `visibility` and `entry_id`. Another user's
  private entry does not stop an upload and is not mentioned.
- An in-flight private upload is reused only by its owner. Public in-flight
  uploads are shared between callers as before.
- `POST /v1/uploads/{id}/complete` on a private upload answers its owner and
  admins. Anyone else gets `404 ingestion_not_found`, as for an unknown id.

The same sequence can exist once publicly and once privately per owner (for
one `source` and `db_version`). If one user holds it privately and another
uploads it publicly, both entries exist: the owner gets two hits, everyone
else gets the public one.

## Reading

Query hits (`/v1/query`, `/v2/query`) carry two new fields:

- `visibility`: `"public"` or `"private"`.
- `entry_id`: an opaque UUID for the `/v1/entries/{entry_id}` routes. The
  numeric row id is never exposed, because gaps in a sequential id would
  reveal that hidden entries exist.

Hits for one sequence are now ordered oldest entry first. The order was
unspecified before.

| Surface | Behaviour |
|---|---|
| Exact query, v1 and v2 | public entries plus the caller's own private ones |
| Access bump (`last_accessed_at`) | only for entries the caller can read, so only the owner's queries keep a private entry alive under idle eviction |
| Similarity search (ephemeral, nightly, delta) | targets are sequences with an active **public** entry. A sequence held only privately is never a neighbour hit, for its owner either: private entries are exact-match only |
| `GET /v1/stats` | counts public entries only; a sequence whose entries are all private is not a unique protein |
| `msa_cache_lookup` view and the `anon` role | public entries only |
| Admin routes, exporter, Grafana, pgweb, backups | unchanged; they cover private entries too |

Two things an operator should know about private entries:

- They are swept and reaped like any other community entry (idle TTL of the
  source), and their bytes count toward namespace capacity.
- A private upload's sequence is included in the classification export
  (`GET /v1/admin/classification/pending.fa`) and so reaches the BLAST box,
  like every other pending sequence.

## Making an entry public

`PATCH /v1/entries/{entry_id}` with `{"visibility": "public"}`, by the owner.
The change is one-way. The response is the entry in the shape of a query hit.

| Case | Answer |
|---|---|
| Unknown id, or an entry the caller may not read | `404 entry_not_found` (identical in both cases) |
| Caller can read the entry but does not own it | `403 not_entry_owner` |
| `private` requested on a public entry | `409 visibility_change_not_allowed` |
| A public entry for the same sequence, source and db_version exists | `409 already_cached` with that entry's `osdf_uri` and `entry_id`; this entry stays private |
| Visibility already as requested | `200`, nothing changes |

The upload record (`msa_ingestions.visibility`) follows the entry. The
sequence becomes a similarity target at the next delta or nightly build (in
`ephemeral` mode, on the next search).

The `/v1/entries/**` routes admit CILogon tokens only (see
`auth.yaml.example`): an API key has no identity and could never own an entry.

## Where the file is

A private upload is written to the same OSDF namespace, under the same
`{ingestion_id}.a3m` name, as a public one. The Library never returns its
URI to anyone but the owner, and the name cannot be derived from the
sequence. That is concealment, not access control: anyone who learns the URI
can fetch the object for as long as the namespace allows public reads.

## Deploying migration 0019

The migration rewrites `msa_cache_entries` (new `entry_id` column) and
replaces the entry unique constraint with two partial unique indexes. Run it
with the api stopped, and start the new api in the same window: the previous
image cannot publish against this schema.

```bash
cd /opt/af3-cache/deploy/jetstream2
docker tag af3cache-api:latest af3cache-api:pre-visibility      # rollback point
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml stop api
docker compose -f docker-compose.prod.yml --profile tools run --rm --build migrate
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic current' migrate            # -> 0019 (head)
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
               up -d --no-build --force-recreate api
```

`auth.yaml` must cover the new `/v1/entries/**` routes or the api refuses to
start (`route(s) not covered by any routes: entry`). Copy the block from
`auth.yaml.example` into the deployed `auth.yaml` **before** recreating the
api. It is marked `optional: true`, so the same file still starts the
previous image if you roll back.

Hand-written SQL that says `on conflict (sequence_id, source, db_version)`
on `msa_cache_entries` fails after 0019 with "no unique or exclusion
constraint matching the ON CONFLICT specification". Public writers add
`where visibility = 'public'` after the column list;
`scripts/bulk_ingest_sql.py` already does. Regenerate any SQL file produced
by an older copy of that script before running it.

### Rollback

The old image must never run against the 0019 schema, so the downgrade comes
first. It refuses to run while a private entry or an in-flight private
ingestion exists, because dropping the columns would publish them:

```bash
cd /opt/af3-cache/deploy/jetstream2
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml stop api
# what would block the downgrade
docker compose -f docker-compose.prod.yml exec db psql -U af3 -d af3cache -c \
  "select count(*) from msa_cache_entries where visibility = 'private'"
docker compose -f docker-compose.prod.yml --profile tools run --rm \
  --entrypoint 'alembic downgrade 0018' migrate
docker tag af3cache-api:pre-visibility af3cache-api:latest
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
               up -d --no-build --force-recreate api
```

No `--build` on the downgrade: it needs the `migrate` image built during the
deploy, which contains 0019. If private entries exist, decide per entry
whether to delete it (and its OSDF object) or make it public before
downgrading; the downgrade will not choose for you.
