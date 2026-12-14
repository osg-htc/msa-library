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
| Similarity search | public sequences for everyone, plus the caller's own private ones; see "Similarity search and private entries" below |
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
sequence becomes a similarity target for everyone at the next delta or
nightly build (in `ephemeral` mode, on the next search). It leaves its
owner's private target at once, so in snapshot mode the owner does not get it
as a similar hit between the change and that build, like any newly public
entry.

## Similarity search and private entries

`POST /v2/query` with `similarity_search` searches two kinds of target and
merges their raw results before the one filter, rank and cap step:

- **The public target(s)**: the ephemeral dump, or the nightly and delta
  databases. Public sequences only, identical for every caller. Their files
  and manifests under `SIMILARITY_DB_ROOT`, and the counts
  `GET /v1/admin/similarity/status` reports, never include a private
  sequence.
- **The caller's private target**: sequences with an entry the caller may
  read that is not public (the same read decision exact queries use). It is
  dumped from Postgres and built for that one request, unindexed, inside the
  request's temporary work directory, and deleted with it.

So a caller who may read a private entry gets it as a similar hit on the
same terms as a public one (same thresholds, ranking and cap of 5). Its hits
carry `visibility: "private"`, `entry_id`, and
`similarity.source_database: "private"`.

For everyone else nothing changes, by construction rather than by filtering:
no database searched on their behalf contains a sequence they cannot read.
That matters because three things happen before any read check could run:
`mmseqs` keeps only the top `--max-seqs` candidates, E-values depend on the
size of the target database, and the result is capped. A hidden sequence in
a shared database could take a slot from, or change the score of, a public
hit; this design never puts one there. A caller with no identity (API key,
anonymous) has no private target and no query is issued for one.

Things to know:

- **Freshness**: a private entry is searchable by its owner as soon as it is
  published; it does not wait for a delta refresh.
- **E-values of private hits** are relative to the small private target and
  are not comparable with those of public hits. Ranking uses identity,
  coverage and bitscore before E-value.
- **Cost**: one extra indexed query per search by a signed-in caller, and,
  only if they have private sequences, one small unindexed `mmseqs` run that
  grows with how many they hold.
- **Temporary files**: the private FASTA and database exist only in the
  request's work directory. A hard kill mid-request can leave that directory
  in the container's temp space until the container is recreated, as for the
  public ephemeral dump.

The `/v1/entries/**` routes admit CILogon tokens only (see
`auth.yaml.example`): an API key has no identity and could never own an entry.

## Browsing

`GET /v1/entries?q=&species=&source=&visibility=&classified=&limit=&cursor=`
lists entries without a sequence in hand:
`{"items": [...], "next_cursor": "..." | null}`. Items have the fields of a
query hit plus `created_at`.

- **What is listed**: what a query could return (active entries of enabled
  sources that have not gone idle), restricted to what the caller may read.
  Held and stale entries are not listed.
- **Order and paging**: newest first, by `created_at` then `entry_id`. The
  cursor is the last item's pair, both immutable, so a walk never skips or
  repeats an entry while new ones arrive. `limit` is 1 to 200, default 50.
  There is no total count: counting a filtered listing costs far more than
  the page.
- **`q`**: case-insensitive substring of `query_name` or `species`, or a
  prefix of `seq_hash` when it is hexadecimal. At least 3 characters
  (`400 query_too_short` otherwise); `%` and `_` are literal.
- **`species`, `source`**: exact matches. **`visibility`**: `public`, or
  `private` for the caller's own private entries (empty for a caller without
  a user identity).
- **Unclassified entries** (species and name are `Pending Classification` or
  `Unclassified`; 40,580 of 1.62M active entries on 2026-12-03, and every new
  upload until it is classified): listed like any other, so the newest
  uploads appear first; never matched by the text in `q`; `classified=false`
  shows only them, `classified=true` hides them.
- **Visibility**: the read decision is part of the query's `WHERE`, so an
  entry the caller may not read never occupies a page slot or a cursor. For
  that caller every page is what it would be if the entry did not exist.
- **Access**: the policy of `POST /v1/query` (members and API keys
  unlimited, anonymous callers allowed and rate-limited by IP). In
  `auth.yaml` its block must sit **above** the `/v1/entries/**` block, which
  would otherwise match it and make browsing tokens-only.

### Indexes and timings (migration 0020)

Measured on a copy of production (1,658,907 entries) restored into a scratch
Postgres on the same host, warm cache, through the service function:

| Request | Before 0020 | After |
|---|---|---|
| First page, no filters | 887 ms | 2 ms |
| Next pages (following cursors) | 335 ms | 2 ms |
| `q=nitrogenase` (189 matches) | 890 ms | 9 ms |
| `q=coli` (12,582) | 833 ms | 54 ms |
| `q=kinase` (32,813) | 839 ms | 171 ms |
| `q=sapiens` (102,932, a species term) | not measured | 181 ms |
| `q=protein` (994,226) | not measured | 5 ms |
| Hash prefix, 7 characters | 896 ms | 3 ms |
| `species=Homo sapiens` | 221 ms | 2 ms |
| `source=` (5 % of entries / none) | 191 / 76 ms | 2 / 1 ms |
| `classified=false` | 255 ms | 2 ms |

| Index | Size | Build time |
|---|---|---|
| `msa_cache_entries_browse_idx (created_at desc, entry_id desc)` | 64 MB | 1 s |
| `msa_cache_entries_species_browse_idx (species, ...)` | 118 MB | 2.5 s |
| `msa_cache_entries_source_browse_idx (source, ...)` | 92 MB | 1.8 s |
| `msa_cache_entries_unclassified_browse_idx` (partial) | small | under 1 s |
| `msa_cache_entries_query_name_trgm` (GIN, `pg_trgm`) | 144 MB | 20 s |
| `msa_cache_entries_species_trgm` (GIN, `pg_trgm`) | 70 MB | 9 s |

The whole migration took about 35 seconds on the copy. It blocks writes to
`msa_cache_entries` while it runs (query hits write the access bump), so run
it with the api stopped, as for 0019.

Text search picks one of two plans from the planner's estimate of how many
rows match (`_FILTER_FIRST_MAX_ROWS` in `app/services/entry_browse.py`): up
to 150,000 estimated matches it finds them through the trigram indexes and
sorts; above that it walks the date index and tests each row. Either plan
alone has a bad case (walking for `sapiens` took 2.4 s; filtering for
`protein` took 0.8 s). Both return the same page.

## Who the caller is

`GET /v1/user` answers any valid CILogon token with what the Library knows
about its holder:

```json
{
  "sub": "http://cilogon.org/serverE/users/12345",
  "issuer": "https://cilogon.org",
  "requester": "someone@example.edu",
  "credential": "bearer",
  "groups": ["users"],
  "can_upload": true,
  "is_admin": false,
  "can_use_similarity_search": true,
  "enrollment": null,
  "contributions": {"total": 4, "pending": 1, "uploaded": 0, "available": 2, "rejected": 1}
}
```

- `sub` and `issuer` are the identity ownership is recorded under.
- `requester` is the name uploads are recorded with (eppn, else email, else
  sub).
- `groups` are the Library's own policy groups from `auth.yaml` (`users`,
  `admins`, `enrolled_inactive` in the shipped file), not raw COmanage group
  names.
- `can_upload` and `is_admin` are computed by running the policy of
  `POST /v1/uploads/request` and of the admin routes for this caller. They
  are what those routes would decide, so a client that reads them cannot
  disagree with the Library about who is an active member.

- `can_use_similarity_search` is the same kind of decision for the
  `similarity_search` option of `POST /v2/query`: the route's tiers and, if
  the policy has an `options: similarity_search` block, that block's tiers.
  It does not say whether the deployment has similarity search switched on
  (`409 similarity_disabled` if not).
- `enrollment` is `{url, message}` when `can_upload` is false, otherwise
  null: the flow the upload route's `on_forbidden` rules pick for this
  caller's groups, identical to the `enrollment` in that route's 403. An
  inactive member and someone who never enrolled get different flows.
- `contributions` counts the caller's own uploads by status, the same rows
  `GET /v1/user/contributions` lists.

The policy has no named tiers: a tier is a list of groups on one route. So
"the caller's tier" is reported as `groups` plus the two decisions above
rather than as a single label.

`can_upload` is about the caller only. An upload can still be refused for
reasons that apply to everyone (the community source is paused, every
namespace is full).

## A user's own uploads

`GET /v1/user/contributions?limit=&cursor=` lists the uploads the caller
requested with their CILogon identity, newest first:
`{"items": [...], "next_cursor": "..." | null}`. `limit` is 1 to 200
(default 50); `cursor` is the previous page's `next_cursor`.

Each item has `ingestion_id`, `status` (`pending`, `uploaded`, `available`,
`rejected`), `reject_reason`, `visibility`, `created_at`, `seq_hash`,
`source`, `db_version` and `seq_length` from the moment the upload is
requested, and `entry_id`, `osdf_uri`, `species`, `query_name`,
`a3m_size_bytes` and `n_sequences` once it is `available`.

- It lists by the owner recorded on the upload, so it includes uploads still
  being verified and rejected ones, public and private.
- Nobody sees another user's uploads here, admins included.
- The entry fields are null again if the entry no longer holds this upload's
  file: it was evicted, or a later upload of the same public sequence
  replaced it.
- Uploads with no recorded owner are in nobody's list: API-key uploads, admin
  and bulk ingests, and everything requested before migration 0019.
- When several callers request the same public sequence while it is in
  flight they share one upload row; it is listed for the first requester
  only.

The `/v1/user/**` routes admit any valid CILogon token (`who: authenticated`
in `auth.yaml.example`), so a member who has gone inactive can still see
what they contributed. Add that block to the deployed `auth.yaml` before
recreating the api, like the `/v1/entries/**` one.

### Polling one upload

`GET /v1/uploads/{ingestion_id}` returns the body the complete endpoint
answers with (`ingestion_id`, `status`, `reject_reason`, `osdf_uri`) and
changes nothing: no status flip, no verification started. `status` is
`pending`, `uploaded - pending verification`, `available` or `rejected`.
Re-POSTing to `/complete` still works for existing clients.

Only the uploader and admins may read it; anyone else gets
`404 ingestion_not_found`, as for an unknown id.

| Upload made with | "The uploader" is |
|---|---|
| A CILogon token | that identity (the recorded owner) |
| An API key, or an admin ingest | any API-key caller (key holders cannot be told apart); not a signed-in user |

A user who joined someone else's in-flight public upload is not its
uploader: they get 404 here, though they can still drive it through
`/complete` as before.

### Backfilling owners for older uploads

Not done, and only partly possible. `msa_ingestions.requester` is the only
identity older rows carry, and it is the first present of `eppn`, `email`,
`sub` for token uploads, or free text for API-key uploads.

- **Reliable:** rows whose `requester` is itself a CILogon `sub` (it looks
  like `http://cilogon.org/server…/users/…`). That happens only when the
  token had neither `eppn` nor `email`. The issuer is the single configured
  one.
- **Not reliable from the database alone:** rows whose `requester` is an
  `eppn` or an email. The matching `sub` was never stored. The access log
  has carried both `who=` and `sub=` on each request line since commit
  `281a711`, so a mapping could be rebuilt from retained logs for uploads
  made after that deploy, but an email is not guaranteed to identify one
  person, and logs before that commit have no `sub`.
- **Impossible:** API-key uploads (free-text `requester`, no verified
  identity) and admin or bulk ingests.

To see how many rows fall in each group:

```sql
select case
         when requester ~ '^https?://cilogon\.org/server[^/]*/users/[0-9]+$' then 'sub (backfillable)'
         when requester like '%@%' then 'eppn or email (needs a log mapping)'
         when requester is null then 'none'
         else 'free text'
       end as requester_kind,
       count(*)
  from public.msa_ingestions
 where owner_sub is null
 group by 1 order by 2 desc;
```

## Where the file is, and what "private" means today

A private upload is written to the same OSDF namespace, under the same
`{ingestion_id}.a3m` name, as a public one.

**Today that protects the entry inside the Library only, not the file.** The
OSDF director advertises `/af3-msa-library` with `PublicRead: true` and
`Listing: true` (checked 2026-12-03 at
`https://osdf-director.osg-htc.org/api/v1.0/director_ui/namespaces`). So:

- anyone can fetch any object in the namespace without a token, and
- anyone can list `community-contributed/` and see every object name.

A private alignment is therefore downloadable by anyone who lists the
directory. Its name does not say it is private or whose it is, but its first
record is the query sequence. What the Library does guarantee is that its own
API never returns the entry, its URI or any count that includes it to anyone
but the owner.

Real confidentiality needs the storage change described under "Before read
tokens can be enabled". Until then, do not describe private uploads to users
as confidential.

## Read tokens (built, switched off)

`POST /v1/entries/{entry_id}/read-token` returns
`{read_token, token_type, expires_at}`: a WLCG token whose only scope is
`storage.read:<path of that entry's object>`, valid for
`read_tokens.ttl_seconds` (default 300).

It is signed by the same issuer and namespace key as upload tokens
(`TokenIssuer.issue(..., access="read")`); there is no second signing
mechanism.

Checks, in this order:

| # | Check | Failure |
|---|---|---|
| 1 | The caller may read the entry (`entry_access`, the same decision queries use) | `404 entry_not_found`, identical to an unknown id, **whether the feature is on or off** |
| 2 | `read_tokens.enabled` | `409 read_tokens_disabled` |
| 3 | The caller is a signed-in user | `401 unauthenticated` |
| 4 | The object is in a namespace listed in `namespaces.yaml` | `409 read_token_unsupported` |

Because check 1 comes first, "not enabled" is only ever said to someone who
can already see the entry.

The switch is the optional `read_tokens:` block in `namespaces.yaml`
(`enabled: false` by default, and off when the block is absent). The flag is
checked inside the minting service, so while it is off no read token is
minted by any code path. Leave the block out entirely unless you are
enabling the feature: an api image older than this option rejects an unknown
key at startup.

Any reader of an entry may ask for a token, including for a public entry.
When entries can be shared with a group, token issuing needs no change: it
relies on check 1.

## Before read tokens can be enabled

Yes, private objects need their own protected namespace. Switching the flag
on while they sit in `/af3-msa-library` would add nothing, because that
namespace serves every object to anyone without a token.

What has to be true first:

1. **A protected namespace exists.** A separate origin export (for example
   `/af3-msa-library-private`, or a sub-prefix exported as its own namespace)
   with public reads off and listings off, so the origin and the caches
   demand a token for every read.
2. **Its issuer trusts the Library's key.** The namespace's token issuer is
   one the Library signs for, with the public key in that issuer's JWKS, and
   the origin's authorization accepts `storage.read` scopes (not only
   `storage.create`) from it for paths under that namespace.
3. **It is in `namespaces.yaml`** with its issuer and key, like the existing
   entry.
4. **Private uploads are placed there and only there.** Not built: today
   the namespace for a new upload is picked from all enabled entries and the
   object name comes from one template. This needs a per-namespace marker
   (public or protected) and placement by visibility.
5. **Existing private objects are moved** to the protected namespace and
   their `osdf_uri` rewritten (entry and ingestion rows), then deleted from
   the public one. Until deleted they remain publicly readable and listed.
6. **Making an entry public moves the object** back to a public namespace
   (or copies it), since a public entry must be fetchable without a token.
   `PATCH /v1/entries/{entry_id}` only flips the flag today.
7. **The Library's own reads work there.** The upload verifier
   (`pelican object get`) and the reaper need a credential the protected
   namespace accepts; today they rely on public reads and the host's pelican
   configuration.
8. **Clients send the token.** The portal and job-side fetch code must
   request a read token and present it; a bare `osdf_uri` will no longer be
   enough for private entries.

Verified for this work: the token's claims and signature (tests, with a real
EC key), `pelican token create --read` exists in pelican 7.25.0, and the
current namespace's `PublicRead` / `Listing` advertisement. Not verified: that
any origin accepts these read tokens, since no protected namespace exists to
try one against.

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
