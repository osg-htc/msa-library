# Inbound authentication and authorization (`auth.yaml`)

Operator and client reference for who may call which route of the af3-cache
API, with which credential, and at what rate. The deployment steps (first
deploy, staged rollout, rollback) are in `redeploy.md`, Phase 11. This file is
the reference those steps point to.

Sources of truth, in this order: `app/core/auth_config.py` (the config models
and their validation), `app/auth/groups.py` (the group rule grammar), and
`deploy/jetstream2/auth.yaml.example` (the shipped policy).

Outbound OSDF write tokens (`TOKEN_ISSUER_IMPL`, `namespaces.yaml`) are a
separate subject and are not affected by anything here.

---

## The model

- **Identity comes from CILogon.** A caller proves who they are with a CILogon
  access token. OSPool jobs get one from credmon; a person at a terminal gets
  one through a device login that the API runs for them.
- **Authorization comes from COmanage groups.** CILogon releases the caller's
  group memberships in the `isMemberOf` claim. `auth.yaml` turns claim values
  into named groups (`users`, `admins`, ...), and routes grant access to
  groups.
- **Access tokens are opaque.** The API does not parse or verify them locally.
  The only validity check is a call to CILogon's userinfo endpoint with the
  token: HTTP 200 means the token is live and the response body is the claim
  set. There is no JWKS fetch, no JWT verification and no introspection call.
  Results are cached in memory (see "Token cache").
- **One policy file.** Every route's access policy is in `auth.yaml`:
  group definitions, anonymous access, rate limits, concurrency caps, accepted
  credential types, device-login behaviour and outage behaviour. Route code
  carries no policy. The file is read once when the api starts.
- **API keys remain a credential type.** `API_KEYS` and `ADMIN_API_KEY`
  (`.env.api`) keep working on every tier that lists `api_key` / `admin_key`.
  Removing the type from a tier ends the migration window for that route.

## Modes: `enabled` and `enforcement`

Two keys at the top of the file select how much of the policy applies.

| Setting | `/v1/query`, `/v2/query` | `/v1/uploads/**` | `/v1/admin/**` | Limits, groups, device flow |
|---|---|---|---|---|
| `enabled: false` | public and unlimited | `API_KEYS` | `ADMIN_API_KEY` | not applied |
| `enabled: true`, `enforcement: monitor` | open and unlimited | a valid credential: the key, or a CILogon token that satisfies the tier | a valid credential: the admin key, or a CILogon token that satisfies the tier | counted and logged only |
| `enabled: true`, `enforcement: enforce` | per `routes:` | per `routes:` | per `routes:` | applied |

Stated precisely:

- **`enabled: false`** gives exactly the behaviour from before this feature:
  the query routes are public and unlimited, `/v1/uploads/*` is behind
  `API_KEYS`, `/v1/admin/*` is behind `ADMIN_API_KEY`. This is the rollback
  switch. No token is looked up and CILogon is never contacted; the `routes:`
  entries are not consulted except for `public`. The file is still mandatory
  and is still validated in full, route coverage included, so an invalid file
  stops the api in this mode too. Refusals in this mode keep their old body,
  `{"detail": "invalid or missing API key"}`, not the error envelope described
  below. One thing does not return with this switch: the publish-source change
  made by migration 0018 (see "Requester and publish source").
- **`enforcement: monitor`** keeps a credential requirement on
  `/v1/uploads/**` and `/v1/admin/**`: a request there needs either today's
  key or a CILogon token that satisfies the route's tier, so nothing becomes
  open and jobs can start sending tokens. The query routes stay open and
  unlimited. Group failures on query routes, rate limits, concurrency caps and
  device-flow requirements are only counted and logged (metric results
  `would_reject` and `would_limit`), never enforced. In detail:
  - The two key-gated areas are fixed in the code as the path prefixes
    `/v1/uploads/` and `/v1/admin/`. On them a refusal is real. A key is
    accepted only if the route's tier lists its type, so **keep `api_key` /
    `admin_key` on the gated tiers for as long as monitor mode runs**. A
    request with no credential gets the old immediate 401, not a device
    prompt (unless it asks for one with `?auth=device`).
  - Everywhere else a request the policy would refuse (a token outside every
    group on `/v2/query`, a rejected token, no credential on a `device_flow`
    route) is served anyway and counted as `would_reject`.
  - Limits are evaluated and counted, never applied. The anonymous hint and
    the `X-RateLimit-Remaining` header are not sent in monitor mode.
- **`enforcement: enforce`** applies everything in the file.

`enforcement` defaults to `enforce` when the key is omitted. The shipped
example sets `enabled: false` and `enforcement: monitor`, so flipping
`enabled` to `true` lands in monitor mode.

A change to either key, like any other edit to the file, takes effect when the
api container is recreated.

## Presenting a credential

| Credential type | How the caller sends it | Backed by |
|---|---|---|
| `bearer` | `Authorization: Bearer <CILogon access token>` | userinfo call, cached |
| `device` | nothing; the API runs a device login on the held connection | userinfo call after the login |
| `api_key` | `X-API-Key: <key>` | `API_KEYS` in `.env.api` |
| `admin_key` | `X-API-Key: <key>` | `ADMIN_API_KEY` in `.env.api` |

- **OSPool jobs** read the token from the job sandbox,
  `$_CONDOR_CREDS/<service>.use`, and send it as a bearer token. The file is
  rewritten by credmon as tokens are renewed, so a client must re-read it
  before each attempt instead of keeping the value in memory.

  ```bash
  curl -s https://$H/v1/query \
       -H "Authorization: Bearer $(cat "$_CONDOR_CREDS/<service>.use")" \
       -H 'content-type: application/json' -d '{"sequence":"MKTAYIAK"}'
  ```

- **Keys** go in `X-API-Key`. For compatibility with older clients a bearer
  value that equals a configured key is still recognised as that key, but new
  clients should not rely on it: `Authorization: Bearer` is for CILogon
  tokens.
- **No credential.** What happens is the route's `on_no_credential`: an
  anonymous answer, a device login, or a 401. A caller can override it per
  request with `?auth=none` or `?auth=device` (see "Interactive device login").

Credentials are tried in this order: a completed device login on the same
request, then the bearer token, then the key. When a request carries both a
token and a valid key and the token does not get the caller in, the key is
tried before the request is refused.

Keys carry no claims. A key therefore satisfies **any** tier that lists its
type, whatever groups that tier names, and never appears in a group. A valid
key on a route whose tiers do not list its type is served through the route's
anonymous tier if there is one, and gets 403 otherwise. A key that matches
nothing configured gets 401.

### Edge cases worth knowing

- **A malformed `Authorization` header is a 401**, on every route including
  `/v1/query`: an empty bearer value (`Authorization: Bearer` with nothing
  after it, as a job with an empty token file would send) or another scheme
  (`Basic`, `Token`). It is treated as a broken credential, never as "no
  credential", so it does not start a device login and is not served as
  anonymous.
- **A bearer value equal to a configured key is treated as that key** and is
  never sent to CILogon, whichever header the other credential is in.
- **Token and key together:** the token is tried first. If it does not get the
  caller in and a valid key is also present, the key is tried.
- **Monitor mode's floor is the old key gate, whatever the file says.** On
  `/v1/uploads/*` and `/v1/admin/*` a key that works today keeps working in
  monitor mode even if the tier no longer lists it (so removing a key type is
  only felt in `enforce`), and nothing in the file can open those paths in
  monitor or disabled mode: an anonymous tier or `public: true` there takes
  effect in `enforce` only.
- **A device login needs a route that can hold one.** The API routers can.
  If an entry asks for `device_flow` on one of the plain routes (`/healthz`,
  `/v1/stats`, `/metrics`, the JWKS route), a token-less call gets a 401.

## `auth.yaml` reference

### File handling

- Location on the host: `deploy/jetstream2/auth.yaml`, created from
  `auth.yaml.example`, mode 600, gitignored. It holds the CILogon client
  secret.
- `docker-compose.api.yml` bind-mounts it read-only at
  `/etc/af3cache/auth.yaml`, which is the default of `AUTH_CONFIG_FILE`. The
  variable is normally left unset.
- **The file is mandatory.** A missing file, a file that does not parse, a
  file that fails validation, or a path that is a directory (Docker creates
  one when the host file of a bind mount is missing) stops the api at startup
  with a message that names the problem.
- It is read once per process. After an edit, recreate the api (a restart is
  not enough: an editor that replaces the file changes the inode under the
  running bind mount, the same caveat as `namespaces.yaml` and the Caddyfile):

  ```bash
  cd /opt/af3-cache/deploy/jetstream2
  docker compose -f docker-compose.prod.yml -f docker-compose.api.yml -f docker-compose.monitoring.yml \
                 up -d --no-build --force-recreate api
  ```

  Recreating the api empties the token cache and resets every rate-limit
  counter and pending device login (see "Known limits").
- Unknown keys are rejected at every level (`extra="forbid"`), so a misspelt
  option is an error, not a silently ignored line.

### Checking a file before restarting

A bad file stops the api, so check every edit first. The checker loads and
validates the file exactly as the app does and prints a summary:

```bash
cd /opt/af3-cache/deploy/jetstream2
docker compose -f docker-compose.prod.yml -f docker-compose.api.yml run --rm --no-deps \
  --entrypoint 'python -m app.core.auth_config /etc/af3cache/auth.yaml' api
```

This starts a throwaway container from the current api image with the same
mounts; the running api is not touched. On a host with the repo's `uv`
environment the same check runs without Docker:

```bash
cd /opt/af3-cache
uv run python -m app.core.auth_config deploy/jetstream2/auth.yaml
```

Output for the shipped example:

```
OK: deploy/jetstream2/auth.yaml.example
  enabled=False enforcement=monitor issuer=https://cilogon.org
  groups: admins, enrolled_inactive, users
  POST     /v1/query                        users|admins > anonymous
  *        /v2/query                        users
  *        /v1/uploads/**                   users
  *        /v1/admin/**                     admins
  *        /healthz                         public
  *        /v1/stats                        public
  *        /metrics                         public
  *        /.well-known/jwks.json           public
  note: route coverage is checked against the app at startup, not here
```

Exit status is 0 for a valid file, 1 for an invalid one (the line starts with
`INVALID:`), 2 for a usage error. As the last line says, the checker cannot
tell whether every route of the app is covered; that check runs when the api
starts (see "Startup validation").

### Top-level keys

| Key | Default | Rules |
|---|---|---|
| `enabled` | none, required | boolean |
| `enforcement` | `enforce` | `enforce` or `monitor` |
| `issuers` | none, required | mapping with **exactly one** entry |
| `groups` | none, required | mapping of group name to rule; the names `anonymous` and `authenticated` are reserved |
| `enrollments` | `{}` | mapping of flow name to `{url, message}` |
| `default_enrollment` | none | must name a defined flow |
| `routes` | none, required | non-empty list |
| `upload_sources` | `[]` | list |
| `device_flow` | all defaults | mapping |

### `issuers`

One named entry (the name, `cilogon` in the example, is a label only).
Opaque tokens do not say who issued them, so a token cannot be routed to one
of several issuers; more or fewer than one entry is a validation error.

| Key | Default | Rules and meaning |
|---|---|---|
| `issuer` | required | `http(s)://` URL. Compared byte for byte with the `iss` claim of the userinfo response. The endpoints (userinfo, device authorization, token) come from OIDC discovery under this URL. |
| `client_id` | required | non-empty. The COmanage-registered CILogon client used for device logins. |
| `client_secret` | required | non-empty. Never logged. |
| `device_scopes` | `[openid, profile, email, org.cilogon.userinfo]` | scopes requested by a device login |
| `requester_claims` | `[eppn, email, sub]` | at least one entry. The first claim that is present and non-empty becomes the caller's `requester`. |
| `accepted_audiences` | `[]` | additional `aud` values accepted in a userinfo response. `client_id` is always accepted. |
| `token_cache.revalidate_after_seconds` | `60` | > 0. A cached token younger than this is served without an upstream call. |
| `token_cache.negative_cache_seconds` | `60` | > 0. How long a rejected token stays rejected without an upstream call. |
| `token_cache.token_lifetime_seconds` | `900` | > 0. A token is evicted at `nbf` + this. Keep it equal to the lifetime in the client registration. |
| `token_cache.upstream_timeout_seconds` | `5` | > 0. Timeout of one userinfo call. |
| `token_cache.max_entries` | `10000` | > 0. Least-recently-used eviction beyond this, negative entries included. |

`accepted_audiences` matters for job tokens: if credmon obtains them with a
different CILogon client than the one in `client_id`, their `aud` is that
other client's ID and it must be listed here. A token whose `aud` is neither
`client_id` nor listed is rejected with 401, because otherwise an access token
issued to any other CILogon client would be accepted.

OIDC discovery is not required at startup. It is fetched on first use and
cached; a failure at boot is logged as a warning. A CILogon outage therefore
cannot block an api restart.

### `groups`

A group is a named rule evaluated against the userinfo claims of a token. A
rule is exactly one of four forms:

```yaml
{claim: isMemberOf, contains: "CO:COU:Alignment Service User:members:active"}
{any_of: [<rule>, ...]}
{all_of: [<rule>, ...]}
{not: <rule>}
```

Claim rules take a `claim` name and exactly one operator:

| Operator | Matches when |
|---|---|
| `contains: "<text>"` | the claim is a **list** and one element **equals** the text exactly. On a string claim it matches only if `separator` is also given: the string is split on the separator, each part is trimmed, and one part must equal the text. A string claim without `separator` never matches. |
| `equals: "<text>"` | the claim is a string or number whose text form equals the text exactly (a boolean compares case-insensitively to `true` / `false`). A list never matches. |
| `matches: "<regex>"` | the claim is a string and the **whole** value matches the Python regular expression (`re.fullmatch`). |

`separator` is valid only together with `contains`, and must not be empty.
Example for a semicolon-separated string claim:

```yaml
staff: {claim: affiliation, contains: "staff@wisc.edu", separator: ";"}
```

The guarantee that matters: **`contains` is an exact element match, never a
substring test.** `isMemberOf` is a JSON list in the real userinfo response,
and `CO:COU:Alignment Service User:members:all` does not satisfy a rule for
`CO:COU:Alignment Service User:members:active`, although one is a prefix-like
variation of the other.

Compound rules nest to any depth:

- `any_of`: true if at least one sub-rule is true. Must not be empty.
- `all_of`: true if every sub-rule is true. Must not be empty.
- `not`: true if the sub-rule is false.

**A missing claim never matches**, so `not` of a rule on a missing claim is
true. `enrolled_inactive` in the example relies on this: it reads "has
`members:all` and does not have `members:active`".

Validation errors: more than one form in a rule, a claim rule with no operator
or more than one, an empty `claim`, `separator` without `contains`, an
operator without `claim`, an invalid regular expression, an empty `any_of` /
`all_of`.

A group does not have to be used by a tier. `enrolled_inactive` is used only
to choose a 403 message.

### `enrollments`, `default_enrollment` and URL templates

An enrollment flow is a pointer shown to a caller who is refused or anonymous:
where to go and one line of text.

| Key | Rules |
|---|---|
| `url` | `http(s)://` URL template. Placeholders allowed: `{route}`, `{groups}`. |
| `message` | non-empty, a **single line** (it is also sent as a response header). |

`default_enrollment` names the flow used on a 403 by routes that set no
`on_forbidden`. It may be omitted; a 403 on such a route then carries no
enrollment pointer.

Flows are referenced from three places: `default_enrollment`, a route's
`on_forbidden`, and a route's `anonymous_hint`. A reference to an undefined
flow is a validation error.

URL template placeholders, each URL-encoded when the link is built:

| Placeholder | Value | Allowed in |
|---|---|---|
| `{user_code}` | the device login's user code | device login links only, and **required** there |
| `{route}` | the route template, for example `/v1/uploads/request` | enrollment URLs and device login links |
| `{groups}` | the group names the route's tiers accept, comma-separated | enrollment URLs and device login links |

Any other placeholder, and a template that is not an `http(s)://` URL, fails
validation.

### `routes`

An ordered list. **The first entry whose `match` fits a route wins.** Put
specific patterns before general ones.

| Key | Default | Meaning |
|---|---|---|
| `match.path` | required | pattern, must start with `/` |
| `match.methods` | all methods | non-empty list of HTTP methods, case-insensitive |
| `public` | `false` | `true`: no credential check, no limits. A public entry may not carry `tiers`, `on_forbidden`, `anonymous_hint` or `device_login_url`. |
| `optional` | `false` | `true`: the entry may match no route of the running app (see "Startup validation") |
| `on_no_credential` | `reject` | `anonymous`, `device_flow` or `reject` |
| `on_idp_unavailable` | `503` | `503`, `401` or `anonymous` |
| `on_forbidden` | `default_enrollment` | a flow name, or an ordered rule list |
| `device_login_url` | `device_flow.verification_url_template` | URL template for the login link printed on this route; must contain `{user_code}` |
| `anonymous_hint` | none | a flow name |
| `tiers` | required unless `public` | ordered list of tiers |
| `options` | none | per-option controls, keyed by option name (see "Route options") |

**Path patterns** are matched against the FastAPI route *template*, not the
request path: `/v1/uploads/{ingestion_id}/complete` is the text being matched,
and `{ingestion_id}` is compared literally. `*` matches exactly one segment.
`**` matches any number of segments, including none, so `/v1/admin/**` covers
`/v1/admin` and everything below it.

**`on_no_credential`**, for a request with no credential at all:

- `anonymous`: serve it through the route's anonymous tier. Requires one.
- `device_flow`: hold the connection and run a device login. Requires a tier
  that accepts the `device` credential.
- `reject`: 401 `unauthenticated` with a `WWW-Authenticate` header.

**`on_idp_unavailable`**, for a token caller whose token cannot be verified
because CILogon is unreachable (a token not in the cache, or cached claims on
a tier that denies stale claims):

- `503`: 503 `idp_unavailable` with `Retry-After`.
- `401`: 401 `unauthenticated`.
- `anonymous`: serve through the anonymous tier. Requires one.

YAML reads a bare `503` as a number; both `503` and `"503"` are accepted.

**`on_forbidden`**, for a caller with a valid token that satisfies no tier
(and no anonymous tier to fall to). It selects the enrollment flow whose
`url` and `message` go into the 403 body. Two forms:

```yaml
on_forbidden: admin                 # one flow name

on_forbidden:                       # ordered rules, first match wins
  - who: [enrolled_inactive]        # caller is in ANY of these groups
    enrollment: inactive
  - enrollment: member              # fallback: no `who`
```

A rule list must not be empty, every rule except the last needs a `who`, and
the last rule must have no `who` (the fallback). `who` lists group names; the
built-ins are not available here. The result is always a 403 body, never an
HTTP redirect.

**`anonymous_hint`** names a flow whose message and URL are attached to every
answer served through the route's anonymous tier (see "The anonymous hint").
Requires an anonymous tier.

### Tiers

Within an entry, tiers are tried in order and **the first tier the caller
satisfies decides access and limits**.

| Key | Default | Rules and meaning |
|---|---|---|
| `who` | required | a non-empty list of group names (membership in any one suffices), or the built-in `authenticated`, or the built-in `anonymous` |
| `credentials` | `[bearer, device]` | non-empty list of `bearer`, `device`, `api_key`, `admin_key` |
| `rate_limit` | none | `none`, or `{per_minute, burst, key}` |
| `concurrency` | none | `none`, or `{max_in_flight, key}` |
| `stale_claims` | `deny` | `allow` or `deny` |

**`who` built-ins.** `authenticated` is any caller with a valid token,
whatever its groups. `anonymous` matches every caller, with or without a
credential. Built-ins are written as a bare word (`who: anonymous`); putting
one inside a list is a validation error. A route may have at most one
anonymous tier and it must be the last tier.

**Tier selection.** A caller with a valid token that is in none of a route's
groups falls to the anonymous tier if the route has one, and gets 403
otherwise. An invalid or expired token is always 401. It is never silently
downgraded to anonymous.

**`credentials`** lists the ways a caller may satisfy the tier. See
"Presenting a credential". A key satisfies any tier that lists its type.

**`rate_limit`** is a token bucket.

| Key | Default | Rules |
|---|---|---|
| `per_minute` | required | integer > 0 |
| `burst` | `per_minute` | integer > 0. Bucket capacity. |
| `key` | `ip` | `ip` or `identity` |

The bucket holds `burst` requests and refills continuously at `per_minute` /
60 per second. Over the limit the answer is 429 `rate_limited` with
`Retry-After` set to the seconds until the next request fits. Answers on a
rate-limited tier carry `X-RateLimit-Remaining`.

**`concurrency`** caps requests in flight.

| Key | Default | Rules |
|---|---|---|
| `max_in_flight` | required | integer > 0 |
| `key` | `ip` | `ip` or `identity` |

Over the cap the answer is 429 `rate_limited` with `Retry-After: 1`.

**Limit keys.** Counters are kept per route entry, per tier, per key value.

- `ip` is the client address the api sees, which behind Caddy is the real
  client IP (`FORWARDED_ALLOW_IPS` in `docker-compose.api.yml`). IPv6
  addresses are collapsed to their /64. Jobs behind one NAT address share one
  bucket. A request whose address cannot be determined shares one `unknown`
  bucket.
- `identity` is the issuer plus the token's `sub` for token callers, and a
  fingerprint of the key for key callers. It cannot be used on the anonymous
  tier (validation error).

**`stale_claims`** decides whether cached claims that could not be revalidated
because CILogon is unreachable may still satisfy this tier, up to the token's
hard expiry. `allow` keeps members working through an outage; `deny` fails
closed. The example allows it on query and upload tiers and denies it on the
admin tier.

### `upload_sources`

Decides under which source an upload from a **verified** caller is published.

| Key | Default | Rules |
|---|---|---|
| `source` | required | name of a row in `msa_sources` |
| `who` | required | non-empty list of defined group names |
| `credentials` | `[bearer, device]` | list of `bearer`, `device` only |

The first entry whose `credentials` include the caller's credential type and
whose `who` includes one of the caller's groups wins. Everyone else publishes
as community-contributed. `api_key` cannot be listed: a key caller's requester
is self-declared, so key uploads never qualify. See "Requester and publish
source".

### `device_flow`

| Key | Default | Rules and meaning |
|---|---|---|
| `verification_url_template` | `https://cilogon.org/device/?user_code={user_code}` | `http(s)://` URL template that must contain `{user_code}`. The link printed to the caller. |
| `max_wait_seconds` | `600` | > 0. How long a login may stay pending. |
| `max_pending_total` | `50` | > 0. Pending logins (held connections) across all callers. |
| `max_pending_per_ip` | `2` | > 0. Pending logins per client IP. |
| `starts_per_minute_per_ip` | `5` | > 0. New logins per client IP per minute. |
| `portal_base_url` | unset | `http(s)://` base URL of the web portal, no query or fragment (a trailing `/` is dropped). When set, the login link people are told to open is `<portal_base_url>/device?code=<user_code>` and the link from `verification_url_template` (or the route's `device_login_url`) is shown second, as a fallback. Unset: only that link is shown. |
| `rejects_per_minute_per_ip` | `30` | > 0. Calls to `POST /v1/device/{user_code}/reject` per client IP per minute. |
| `status_checks_per_minute_per_ip` | `60` | > 0. Calls to `GET /v1/device/{user_code}` per client IP per minute. |
| `status_retention_seconds` | `3600` | > 0. How long a finished device login keeps its final state for that endpoint before it reads as `unknown`. |

### Route options

Some routes have an opt-in feature that costs far more than the plain request.
`options:` gives such a feature its own tiers and limits, separate from the
route's. Today there is one: `similarity_search` on `/v2/query` (the
`"similarity_search": true` request flag).

```yaml
- match: {path: /v2/query}
  on_no_credential: device_flow
  tiers:
    - who: [users]
      rate_limit: {per_minute: 600, key: identity}
  options:
    similarity_search:
      on_forbidden: member            # optional
      tiers:
        - who: [admins]
          rate_limit: none
        - who: [users]
          rate_limit: {per_minute: 30, burst: 10, key: identity}
          concurrency: {max_in_flight: 1, key: identity}
```

| Key | Default | Meaning |
|---|---|---|
| `tiers` | required, non-empty | ordered list of tiers, same keys and rules as a route's tiers |
| `on_forbidden` | the route's `on_forbidden` | a flow name or rule list, same forms as on a route; `{groups}` in the flow URL is the option's groups |

How it is applied:

- **The route comes first.** The entry's own keys decide who the caller is
  (credential, device login, outage behaviour) and the route's tier and limits
  apply to every request, flagged or not. A caller the route refuses never
  reaches the option.
- **Then the option's tiers** are tried in order against that same caller.
  The first one satisfied decides the option's limits.
- **No tier satisfied: 403** `forbidden`, with `"option": "<name>"` and the
  enrollment flow in the body. This is decided as soon as the flag is set and
  before any lookup, so the answer never depends on whether the sequence
  happens to be cached. A caller with no credential on a route with an
  anonymous tier gets the same 403; `?auth=device` signs them in.
- **Limits are charged only when the feature actually runs.** For
  `similarity_search` that is an exact miss; a flagged request answered by an
  exact hit costs nothing against the option. Over the rate limit: 429
  `rate_limited` with `Retry-After` and `"option"` in the body. Over the
  concurrency cap: 429 with `Retry-After: 1`. The cap is held for the search
  itself, not the whole request.
- **Separate buckets.** Option limits are counted per entry, per option, per
  option tier, per key value. They never share a bucket with the route's own
  limits, and a flagged request counts against both.
- A tier with `stale_claims: deny` that would otherwise admit a caller whose
  claims could not be revalidated answers 503 `idp_unavailable`, not 403.
- Option answers do not carry `X-RateLimit-Remaining`; that header describes
  the route's own bucket.

**No block means no extra control**: the feature is open to everyone the
route admits, exactly as before `options:` existed.

**Modes.** `enabled: false` applies nothing. In `monitor` nothing is refused
or limited; what would have been is counted (see "Metrics") and logged as
`auth(monitor): would refuse route=... option=...`.

**Names are checked at startup.** An option name is valid only on an entry
that matches a route whose handler supports it; anything else stops the api
(see "Startup validation"). In the code, a handler supports an option by
declaring `Depends(option_gate("<name>"))` (`app/auth/access.py`).

**Checking a running api.** After changing the `similarity_search` block and
recreating the api, the probe can confirm the api enforces it. It runs one
device login, then sends flagged `/v2/query` requests for random sequences and
compares the answers with what the file says the signed-in caller should get
(403, or as many 200s as the tier's burst and then 429 from the option):

```bash
cd /opt/af3-cache && uv run python scripts/auth_probe.py deploy/jetstream2/auth.yaml \
    --similarity-search https://<api host>
```

It spends that caller's real allowance, the route's as well as the option's,
and runs real searches, so wait a minute before rerunning. A 429 that comes
from the route's own limit is reported as such and is not a pass. Exit status
is 0 only when every answer was the expected one.

### Startup validation

The api refuses to start, with an error that names the problem, when any of
the following holds. The first group is checked by the file checker too.

File content:

- an unknown key anywhere, a wrong type, a value outside the ranges in the
  tables above;
- not exactly one issuer; a group named `anonymous` or `authenticated`;
- a tier, an `on_forbidden` rule or an `upload_sources` entry naming an
  undefined group;
- `default_enrollment`, `on_forbidden` or `anonymous_hint` naming an undefined
  flow;
- a non-public route without `tiers`; a public route with tiers, auth
  options or an `options:` block;
- an `options:` entry with no tiers, with a name that is not lower-case
  letters, digits and `_`, or breaking any tier, group or `on_forbidden` rule
  in this list;
- more than one anonymous tier on a route, or an anonymous tier that is not
  last; `key: identity` on an anonymous tier;
- `on_no_credential: anonymous`, `on_idp_unavailable: anonymous` or
  `anonymous_hint` on a route without an anonymous tier;
- `on_no_credential: device_flow` on a route with no tier accepting `device`;
- an `on_forbidden` rule list that is empty, has a rule without `who` before
  the end, or does not end in a fallback rule;
- a URL template that is not `http(s)://`, has an unknown placeholder, or (for
  device login links) lacks `{user_code}`.

Route coverage, checked against the routes the app actually mounts:

- **Every route must be covered by an entry.** A route added to the code
  later cannot ship unprotected: the api will not start until `auth.yaml` says
  what its policy is. The error lists each uncovered `METHOD /path`.
- **Every entry must match at least one route**, so a typo in a pattern cannot
  silently protect nothing. An entry that is shadowed completely by an earlier
  one fails the same way. Mark an entry `optional: true` when its route is
  only mounted in some configurations: `/metrics` exists only while
  `METRICS_ENABLED=true`, `/.well-known/jwks.json` only for self-signing token
  issuers.

- **Every `options:` name must be supported by a route its entry matches.**
  A misspelled option name would otherwise leave the feature open while the
  file reads as if it were restricted. The error names the entry, the unknown
  name and the names supported there. The file checker cannot see this; it is
  checked when the api starts.

The coverage check runs in every mode, including `enabled: false`. It covers
the API's own routes. FastAPI's `/docs`, `/redoc` and `/openapi.json` are not
subject to the policy and need no entry.

## Worked examples

Each example is an edit to `auth.yaml`. After any of them: check the file,
then recreate the api (commands under "File handling" and "Checking a file").
Group strings, flow names and osg-htc.org URLs below that are not in the
shipped example are placeholders.

### Add a group

Define the rule once, then list the group on the tiers it should reach.

```diff
 groups:
   users:  {claim: isMemberOf, contains: "CO:COU:Alignment Service User:members:active"}
   admins: {claim: isMemberOf, contains: "CO:COU:Alignment Service User:admins"}
+  partners: {claim: isMemberOf, contains: "CO:COU:Alignment Service Partner:members:active"}
```

```diff
   - match: {path: /v2/query}
     ...
     tiers:
-      - who: [users]
+      - who: [users, partners]
         credentials: [bearer, device]
```

A membership change in COmanage reaches the API within
`revalidate_after_seconds` (see "Token cache"). A change to the *rule* needs
the file edit and a recreate.

### Add a tier with its own limit

Give any signed-in caller who is not a member a higher `/v1/query` limit than
anonymous callers, keyed by identity instead of IP. The new tier goes between
the member tier and the anonymous tier, because the first satisfied tier wins
and the anonymous tier must be last.

```diff
   - match: {path: /v1/query, methods: [POST]}
     ...
     tiers:
       - who: [users, admins]
         credentials: [bearer, device, api_key]
         rate_limit: none
         stale_claims: allow
+      - who: authenticated
+        rate_limit: {per_minute: 300, burst: 50, key: identity}
+        stale_claims: allow
       - who: anonymous
         rate_limit: {per_minute: 60, burst: 20, key: ip}
```

Callers admitted by the new tier are no longer served by the anonymous tier,
so they stop receiving the anonymous hint.

### Restrict or limit `similarity_search` separately from `/v2/query`

Keep `/v2/query` open to every member at its current limits, but let a member
run at most one similarity search at a time and 30 a minute, with no limit
for admins:

```diff
   - match: {path: /v2/query}
     ...
     tiers:
       - who: [users]
         ...
+    options:
+      similarity_search:
+        tiers:
+          - who: [admins]
+            rate_limit: none
+          - who: [users]
+            rate_limit: {per_minute: 30, burst: 10, key: identity}
+            concurrency: {max_in_flight: 1, key: identity}
+            stale_claims: allow
```

To make it admins-only instead, keep just the first tier: a member who sets
the flag then gets 403 while their plain queries keep working. To undo
either, delete the `options:` block. Run it under `enforcement: monitor`
first to see how much traffic the numbers would refuse.

### Change the anonymous rate limit

```diff
       - who: anonymous
-        rate_limit: {per_minute: 60, burst: 20, key: ip}
+        rate_limit: {per_minute: 120, burst: 40, key: ip}
```

Before lowering it, read the `would_limit` / `limited` counts for the route
(see "Metrics"): OSPool jobs behind a shared NAT address share one bucket.

### Require MFA for admins

Define a compound group and name it on the admin tier in place of `admins`.
Add a flow so that an admin who signed in without MFA is told why.

```diff
 groups:
   admins: {claim: isMemberOf, contains: "CO:COU:Alignment Service User:admins"}
+  admins_mfa:
+    all_of:
+      - {claim: isMemberOf, contains: "CO:COU:Alignment Service User:admins"}
+      - {claim: acr, equals: "https://refeds.org/profile/mfa"}
```

```diff
 enrollments:
+  mfa:
+    url: "https://osg-htc.org/alignment-library-enrollment"
+    message: "Admin routes need a sign-in with multi-factor authentication."
```

```diff
   - match: {path: "/v1/admin/**"}
     ...
     on_forbidden:
+      - who: [admins]
+        enrollment: mfa
       - who: [users]
         enrollment: admin
       - enrollment: member
     tiers:
-      - who: [admins]
+      - who: [admins_mfa]
         credentials: [bearer, device, admin_key]
         stale_claims: deny
```

Two things to check first. The `acr` claim must actually be present in the
userinfo response for your identity provider; a missing claim never matches,
so the rule would lock every token caller out of the admin routes. And
`admin_key` still satisfies the tier: a key carries no claims and is not
subject to the group rule. `upload_sources` still names `admins`; change it
too if OSG-Generated publishing should also require MFA.

### Stop accepting the API key on uploads

```diff
   - match: {path: "/v1/uploads/**"}
     ...
     tiers:
       - who: [users]
-        credentials: [bearer, device, api_key]
+        credentials: [bearer, device]
         stale_claims: allow
```

Do this once `af3cache_auth_total{method="api_key"}` has stopped increasing
(query under "Metrics"). `/v1/query` lists `api_key` on its member tier as
well; remove it there in the same way when no client sends the key. The
`API_KEYS` line in `.env.api` can go only when no tier lists `api_key`.

### Point the device login link at a redirect page

For every route:

```diff
 device_flow:
-  verification_url_template: "https://cilogon.org/device/?user_code={user_code}"
+  verification_url_template: "https://osg-htc.org/alignment-library-login?user_code={user_code}&route={route}"
```

Or for one route only, leaving the default for the others:

```diff
   - match: {path: "/v1/admin/**"}
     on_no_credential: device_flow
+    device_login_url: "https://osg-htc.org/alignment-library-login?user_code={user_code}"
```

The template must keep `{user_code}`. The page it points at has to forward
the user, with the code, to CILogon's device verification page.

### Add an enrollment flow and select it with `on_forbidden` rules

Restrict `/v2/query` to a preview group, and tell active members who are not
in it something more useful than the general enrollment message.

```diff
 groups:
+  preview: {claim: isMemberOf, contains: "CO:COU:Alignment Service User:preview"}
```

```diff
 enrollments:
+  preview:
+    url: "https://osg-htc.org/alignment-library-enrollment?route={route}"
+    message: "Similarity search is in limited preview; ask staff for access."
```

```diff
   - match: {path: /v2/query}
     on_no_credential: device_flow
     on_idp_unavailable: 503
+    on_forbidden:
+      - who: [enrolled_inactive]
+        enrollment: inactive
+      - who: [users]
+        enrollment: preview
+      - enrollment: member
     tiers:
-      - who: [users]
+      - who: [preview]
         credentials: [bearer, device]
```

Rules are tried top to bottom against the caller's groups. An inactive member
gets `inactive`, an active member outside the preview gets `preview`, and
anyone else gets the `member` fallback.

## Response contract for clients

Auth errors use the API's standard error envelope. The `code` values are
stable; clients should branch on `code` and the HTTP status, not on the
message text.

```json
{"error": {"code": "unauthenticated",
           "message": "The access token was not accepted (rejected).",
           "remedy": "Send a current CILogon access token as 'Authorization: Bearer <token>'. Jobs: re-read the token file in $_CONDOR_CREDS and retry."}}

{"error": {"code": "forbidden",
           "message": "Authenticated, but not authorized for this route. Sign in with your institutional ID; once enrolled, retry. https://osg-htc.org/alignment-library-enrollment",
           "enrollment": {"url": "https://osg-htc.org/alignment-library-enrollment",
                          "message": "Sign in with your institutional ID; once enrolled, retry."}}}

{"error": {"code": "rate_limited", "message": "Rate limit reached; retry in 3 s.", "retry_after": 3}}
```

Everything specific to an error sits inside the `error` object, next to
`code` and `message`.

| Status | `code` | Meaning | Extra | What a job client does |
|---|---|---|---|---|
| 401 | `unauthenticated` | No usable credential: the token is missing, was rejected by CILogon, or has expired. | `remedy` (one line) in the body; `WWW-Authenticate: Bearer` header | Re-read the sandbox token file (`$_CONDOR_CREDS/<service>.use`) and retry with jittered backoff. credmon may have renewed the token since the last read. |
| 403 | `forbidden` | The token is valid, but the caller satisfies no tier of the route. | `enrollment.url`, `enrollment.message` in the body, from the flow the route's `on_forbidden` selects; both are repeated in `message` | Do **not** retry. Print the enrollment message and URL so the user can act, and continue without the cache. |
| 429 | `rate_limited` | A rate limit or concurrency cap was hit, or too many device logins are pending. | `Retry-After` header; the same number as `retry_after` in the body | Wait for `Retry-After`, then retry. |
| 503 | `idp_unavailable` | The token could not be verified because CILogon is unreachable. The token may be fine. | `Retry-After: 30` header | Retry later, honouring `Retry-After`. Do not discard or re-request the token on this answer. |
| 503 | `login_unavailable` | A device login could not be started because CILogon refused this service's own client (wrong `client_id` or `client_secret`, device grant not enabled, scope not allowed). A server configuration fault; the api log has CILogon's error code. | none | Do not retry. Tell the operators. Only interactive callers see this; token and key callers are unaffected. |

A job with **no token at all** (credmon not configured, token file absent)
should still query: `/v1/query` answers anonymous callers, subject to the
anonymous rate limit. It should skip the contribution step, because the upload
routes need a credential.

The 503 `idp_unavailable` rule is an addition to the job-client semantics in
the operations design doc, which predates it. Other 503 codes already exist
(`osdf_unavailable`, `token_issuance_failed`, `similarity_unavailable`) and
keep their meaning; `code` tells them apart.

Auth errors are raised through the same path as every other application
error, so they are counted in `af3cache_app_errors_total{code}`.

## Interactive device login

When a request arrives with no credential on a route whose `on_no_credential`
is `device_flow`, the API starts a CILogon device login itself, holds the
connection open, and streams progress as plain text. The caller needs nothing
but `curl`:

```console
$ curl -N -X POST https://$H/v2/query -H 'content-type: application/json' -d '{"sequence":"MKT..."}'
To continue, open this link and approve the request:

  https://cilogon.org/device/?user_code=ABC-DEF-GHI

Waiting for authentication (expires in 10 min) ......
Authenticated.
{"found": true, "entries": [ ... ]}
```

The last line is the route's normal JSON answer. One dot is printed per poll
of CILogon while the login is pending. Use `curl -N` so curl does not buffer
the output itself.

What to know about the stream:

- **The HTTP status is 200 once the stream starts**, whatever happens
  afterwards. The outcome is in the body.
- **Failure is the end of the stream, as readable text.** In the plain-text
  stream a failure is laid out for a person, like the login prompt, not as
  JSON. If the login is denied, fails, expires or times out:

  ```
  Sign-in was not completed. The login was denied. Run the request again to get a new link.
  ```

  If the login succeeds but the account satisfies no tier, the text names the
  signed-in identity and shows the route's enrollment message and URL. The
  connection is not held while the user enrolls; they enroll and run the
  command again:

  ```
  Authenticated.

  Not authorized. You are signed in as jdoe@example.edu, but your account does not have access to this route.

    Sign in with your institutional ID; once enrolled, retry.

    https://osg-htc.org/alignment-library-enrollment
  ```

  A rate limit or concurrency cap ends with `Too many requests. ...`, and
  anything else with `The request failed (HTTP <status>). ...`. Scripts
  should not parse this text: ask for NDJSON, where the same failure is one
  `error` event carrying the standard error object and its `status`.
- **After a failure line the server aborts the connection** instead of
  closing it cleanly, so `curl` exits non-zero: 18 (partial transfer), or 92
  over HTTP/2. A script can therefore test curl's exit status and does not
  need to parse the stream to detect failure.
- The link is built from `device_flow.verification_url_template`, or the
  route's `device_login_url`.
- **With a portal** (`device_flow.portal_base_url` set) two links are shown.
  The first is the portal's device page,
  `<portal_base_url>/device?code=<user_code>`: the portal signs the person
  in, checks that they are enrolled and active, and sends them on to the
  identity provider's device page with the code filled in. The second is the
  link above, introduced by "If that page is unavailable, use the identity
  provider directly:". In NDJSON, `url` is the portal link and a new
  `fallback_url` carries the other; without a portal there is no
  `fallback_url` and `url` is unchanged. How the Library polls for approval
  is the same either way.
- **A pending login can be rejected.** `POST /v1/device/{user_code}/reject`
  (no credential; the portal calls it when the person presses Reject before
  signing in) marks the login that is waiting on that code as rejected. The
  Library stops polling the identity provider for it and the waiting client
  gets, at once, the in-band error `login_rejected` (status 401, "The
  request was rejected."). The code is matched case-insensitively. The
  endpoint always answers `204` with an empty body, whether or not the code
  belongs to a waiting login, so it cannot be used to find out which codes
  exist; it can only cancel, never approve; and it is limited per client
  address (`rejects_per_minute_per_ip`, then `429`) in every auth mode.
  Anyone who knows or guesses a pending code can cancel that login and
  nothing more. Nothing is sent to the identity provider: the code stays
  approvable there until it expires, but with nobody polling, no token is
  ever fetched for it.
- **The state of a login can be read.** `GET /v1/device/{user_code}` (no
  credential) always answers `200` with `{"status": ...}` and nothing else
  about the request, so the portal can refuse a code that can no longer be
  approved:

  | `status` | Meaning |
  |---|---|
  | `pending` | a client is waiting for the person to approve |
  | `approved` | already approved |
  | `denied` | denied at the identity provider, rejected through the reject endpoint, or approved but the login could not be completed |
  | `expired` | can no longer be approved: the code's lifetime ran out, the Library stopped waiting (`max_wait_seconds`), or the waiting client went away |
  | `unknown` | the Library has no record of the code |

  The code is matched case-insensitively. A finished login keeps its state
  for `status_retention_seconds` (an hour by default), then reads as
  `unknown`. States live in the api process's memory: a restart makes every
  code `unknown`, and at most 10,000 finished logins are remembered. Unlike
  the reject endpoint this one does say whether a code exists, so it is
  limited per client address (`status_checks_per_minute_per_ip`, then `429`)
  in every auth mode. If the portal's server makes these calls, "client
  address" is the portal's address, shared by all its visitors; the same is
  true of the reject limit.
- The login is for that one request. No session is kept and no token is
  returned to the caller, so each request without a credential needs its own
  login.
- A route whose answer is not JSON is passed through as text:
  `GET /v1/admin/classification/pending.fa` under a device login prints the
  FASTA after `Authenticated.`, and in the NDJSON variant carries it as the `body`
  string of the final event. Bearer and key callers get the file as before.
- Three refusals happen **before** the stream starts and are ordinary HTTP
  errors: 429 `rate_limited` when the caller's address started too many
  logins (`starts_per_minute_per_ip`, `Retry-After: 60`) or too many logins
  are already pending (`max_pending_total` / `max_pending_per_ip`,
  `Retry-After: 30`), and 503 `idp_unavailable` when CILogon cannot be
  reached to start the login.

**Machine-readable variant.** A client that sends
`Accept: application/x-ndjson` gets the same content as one JSON object per
line:

| `event` | Other fields | Sent |
|---|---|---|
| `auth_required` | `url` (the login link), `user_code`, `expires_in` (seconds) | once, first |
| `waiting` | | once per poll while the login is pending |
| `result` | `status` (the route's HTTP status), `body` (the route's answer: parsed JSON, or a string for non-JSON answers) | last line on success |
| `error` | `status`, and `error` (the standard error object, with `status` repeated inside it) | last line on failure, followed by the aborted connection |

```console
$ curl -N -X POST https://$H/v2/query -H 'Accept: application/x-ndjson' \
       -H 'content-type: application/json' -d '{"sequence":"MKT..."}'
{"event":"auth_required","url":"https://cilogon.org/device/?user_code=ABC-DEF-GHI","user_code":"ABC-DEF-GHI","expires_in":600}
{"event":"waiting"}
{"event":"waiting"}
{"event":"result","status":200,"body":{"found":true,"entries":[...]}}
```

A denied login ends with
`{"event":"error","status":401,"error":{"code":"unauthenticated","status":401,"message":"The login was denied. Run the request again to get a new link."}}`.
The final line of a failed stream can carry any error status the route itself
would have answered with after the login (403, 429, and also 409, 422 and so
on), not only auth errors.

**Per-request overrides.** A caller can override the route's
`on_no_credential` with a query parameter (or the equivalent request header
`X-AF3-Auth: none` / `X-AF3-Auth: device`):

- `?auth=none`: never start a device login. A request without a credential
  gets a real HTTP 401 with no stream. Scripts that must not hang on a prompt
  should send this.
- `?auth=device`: start a device login although the route would answer
  anonymously, for example to make an unlimited `/v1/query` call from a
  terminal. It has an effect only on routes with a tier that accepts
  `device`.

Pending logins are capped by `device_flow.max_pending_total`,
`max_pending_per_ip` and `starts_per_minute_per_ip`, and each ends after
`max_wait_seconds`, or when CILogon's own code expires if that is sooner. Tokens obtained by a device login exist
only in server memory for that request. They are never written to the stream,
the logs or the database, and no refresh token is requested.

The stream reaches the client as it is written with no proxy setting: Caddy
flushes a response of unknown length immediately. Do not add
`flush_interval -1` to the API proxy; it would stop Caddy cancelling the
upstream request when a client disconnects, so an abandoned login would hold
its slot until it timed out. Test changes to the edge with a real device login
through the public hostname, not only against `api:8000`.

A failed login leaves the response incomplete on purpose, so each one produces
one `ASGI callable returned without completing response.` error line from
uvicorn in the api log. That line is expected.

## The anonymous hint on `/v1/query`

`/v1/query` answers callers without a credential, and callers whose valid
token is in no group, through its anonymous tier. With `anonymous_hint` set on
the route, every such answer carries a pointer to the named flow. The request
is not delayed or blocked.

| Where | What |
|---|---|
| header `X-Access-Hint` | the flow's `message` |
| header `X-Access-Hint-Url` | the flow's `url` |
| header `X-RateLimit-Remaining` | whole requests left in the caller's bucket (sent on every rate-limited tier, not only the anonymous one) |
| body, top-level `notice` | `{"message": ..., "url": ...}` |

```console
$ curl -s -X POST https://$HOST/v1/query -d '{"sequence":"MKT..."}'
{"found": true, "entries": [...], "notice": {"message": "Sign in for unlimited queries.", "url": "https://osg-htc.org/alignment-library-enrollment"}}
```

- The same `notice` is included in the 429 error body (as `error.notice`)
  when the anonymous limit is hit.
- The hint is sent in `enforce` mode only.
- Callers admitted by a membership tier, including key callers, get no hint
  headers and no `notice` key.
- The three headers are exposed to browsers through CORS, so the portal pages
  can read them.
- `notice` is a new top-level key. A client that ignores unknown fields is
  unaffected; a client that validates the response strictly must allow it.
  Removing `anonymous_hint` from the route removes the key and the headers.

## Token cache

Every bearer token is checked against CILogon's userinfo endpoint, and the
result is cached in memory so that a pool of jobs sharing one token costs one
upstream call per revalidation window, not one per request. Entries are keyed
by the SHA-256 of the token, never the token itself, and hold the claims, the
fetch time and the token's `nbf`.

The rules, in the order they apply:

1. **Unknown token.** One userinfo call, behind a per-token single-flight
   lock: concurrent first requests with the same token wait on the same call.
   A rejection (HTTP 4xx) is negative-cached for `negative_cache_seconds` and
   answered with 401.
2. **Known, younger than `revalidate_after_seconds`.** Cached claims are used.
   No network call. This is the hot path.
3. **Known, older than that.** One single-flight revalidation. A 200 refreshes
   the claims, which is when a group membership change is picked up. A 4xx
   evicts the entry and answers 401.
4. **Past `nbf` + `token_lifetime_seconds`.** The entry is evicted with no
   upstream call and the answer is 401.
5. **CILogon unreachable** (timeout, connection error, 5xx):
   - a known entry is marked stale-unverified. It satisfies only tiers with
     `stale_claims: allow`, and only until the hard expiry of rule 4.
     Revalidation is retried with backoff (5 s, doubling, capped at
     `revalidate_after_seconds`), still single-flight.
   - an unknown token, or a known one on a route where no tier allows stale
     claims, gets the route's `on_idp_unavailable`. This outcome is not
     negative-cached.

A 200 userinfo response is accepted only if:

- `iss` equals the configured `issuer`;
- `aud` equals `client_id` or is listed in `accepted_audiences`. A mismatch is
  treated as a rejection (401, negative-cached) and counted separately
  (`af3cache_token_cache_total{result="aud_mismatch"}`), so a missing credmon
  client ID shows up in monitor mode before it rejects jobs;
- `sub` is present.

`nbf` sets the hard expiry. If the response has no `nbf`, the time the token
was first seen is used.

Consequences for operators:

- A COmanage membership change takes effect within about
  `revalidate_after_seconds` (60 s). During a CILogon outage, on tiers with
  `stale_claims: allow`, it can take until the token's hard expiry (900 s).
  The evict endpoint below applies it at once.
- The cache is bounded by `max_entries` with least-recently-used eviction,
  and expired entries are pruned periodically.
- Tokens from device logins are not cached: one userinfo call, then the token
  is discarded.
- Only `sub`, the derived requester and the resolved group names are logged or
  stored. The full claim set (name, email, `eptid`, affiliation) stays in the
  in-memory entry. At the edge, Caddy redacts the `Authorization` header in
  its logs and `X-Api-Key` is scrubbed by the Caddyfile.

### During a CILogon outage

With the shipped example:

| Caller | `/v1/query` | `/v2/query` | `/v1/uploads/**` | `/v1/admin/**` |
|---|---|---|---|---|
| token already cached | served as a member (stale allowed) until `nbf` + 900 s | served until `nbf` + 900 s | served until `nbf` + 900 s | 503 (`stale_claims: deny`) |
| token never seen | served through the anonymous tier (`on_idp_unavailable: anonymous`) | 503 | 503 | 503 |
| key | unaffected | not accepted on this route | unaffected | unaffected |
| no credential | anonymous tier | new device logins fail | new device logins fail | new device logins fail |

A sustained outage also stops credmon from renewing job tokens, so cached
tokens age out at their lifetime regardless of `stale_claims`. An api restart
is not blocked by an outage, but it empties the cache, after which token
callers get each route's `on_idp_unavailable` until CILogon is back.

### Admin endpoints for the cache

All three are under `/v1/admin/**` and need the admin tier.

| Route | Does |
|---|---|
| `GET /v1/admin/auth/cache` | `entries`, `max_entries`, counts by state (`valid`, `stale_unverified`, `negative`), `oldest_fetch_age_seconds`, `newest_fetch_age_seconds`. No tokens, hashes or personal claims. |
| `POST /v1/admin/auth/cache/flush` | clears every entry; answers `{"removed": <n>}`. Each live token then costs one userinfo call on its next request. |
| `POST /v1/admin/auth/cache/evict` | body `{"sub": "..."}` or `{"requester": "..."}` (at least one): drops that identity's entries so a membership change applies on its next request; answers `{"removed": <n>}`. |

```bash
cd /opt/af3-cache/deploy/jetstream2
H=$(grep '^PUBLIC_HOST=' .env.api | cut -d= -f2); ADM=$(grep '^ADMIN_API_KEY=' .env.api | cut -d= -f2)

curl -sk https://$H/v1/admin/auth/cache -H "X-API-Key: $ADM" | python3 -m json.tool
curl -sk -X POST https://$H/v1/admin/auth/cache/evict -H "X-API-Key: $ADM" \
     -H 'content-type: application/json' -d '{"requester": "user@example.edu"}'
curl -sk -X POST https://$H/v1/admin/auth/cache/flush -H "X-API-Key: $ADM"
```

The `X-API-Key` form works while the admin tier lists `admin_key`. An admin
with a token sends `-H "Authorization: Bearer $TOKEN"` instead.

## Requester and publish source

- **The requester comes from the token.** For `bearer` and `device` callers
  the upload's `requester` is the first present claim in `requester_claims`:
  `eppn`, then `email`, then `sub`. A `requester` field in the request body is
  ignored for these callers; a differing value is logged, not honoured. The
  value is stored in `msa_ingestions.requester` as before.
- **Key callers** keep the old behaviour: the body `requester` is used as
  sent. It is self-declared and is treated as such.
- **`POST /v1/admin/ingest`** keeps its body `requester`, because admins
  ingest on behalf of others. `PUT /v1/admin/config` records the caller's
  requester as `updated_by`.
- **The publish source comes from `upload_sources`.** When an upload is
  requested, the first `upload_sources` entry the caller satisfies is recorded
  on the ingestion (`msa_ingestions.publish_source`), and the entry is
  published under that source. With the shipped example, a member of `admins`
  using a bearer token or a device login publishes as **OSG-Generated**.
  Everyone else, and every key upload, publishes as community-contributed.
- **The requester name patterns are retired.** Migration 0017 published an
  upload as OSG-Generated when its free-text `requester` matched a pattern in
  `msa_sources.authorized_requesters`. Migration 0018 replaces that trigger
  logic with `publish_source` and clears the patterns (the column is kept).
  This happens when the migration runs, independent of `enabled`: from then
  on a key upload does not publish as OSG-Generated, whatever `requester` it
  declares. Rows already published are not touched.

## Access log

The api writes one line per request on the `af3cache.access` logger, after the
response has been sent. It replaces uvicorn's own `"POST /v2/query HTTP/1.1"
200 OK` lines, which are switched off. `/metrics` and `/healthz` are not
logged.

```
2026-11-21 21:40:02,118 INFO af3cache.access POST /v2/query route=/v2/query status=200 ms=41.7 ip=128.104.1.2 auth=bearer result=ok who=user@wisc.edu sub=http://cilogon.org/serverE/users/123 groups=users tier=0 token_cache=hit option=similarity_search:0 query=miss seqs=1 hits=0
2026-11-21 21:40:09,530 INFO af3cache.access POST /v2/query route=/v2/query status=429 ms=3.1 ip=128.104.1.2 auth=bearer result=rate_limited reason=rate who=user@wisc.edu sub=http://cilogon.org/serverE/users/123 groups=users tier=0 token_cache=hit option=similarity_search:limited
2026-11-21 21:41:15,004 INFO af3cache.access POST /v1/query route=/v1/query status=200 ms=2.0 ip=203.0.113.9 auth=anonymous result=ok tier=1 query=hit seqs=1 hits=1
2026-11-21 21:41:40,871 INFO af3cache.access POST /v1/uploads/request route=/v1/uploads/request status=401 ms=0.9 ip=203.0.113.9 auth=bearer result=unauthenticated reason=expired token_cache=negative_hit
```

The line starts with the method and the request path (never the query
string), then `key=value` fields. A field that does not apply is left out.

| Field | Meaning |
|---|---|
| `route` | the route template; `<unmatched>` for a path no route serves |
| `status`, `ms` | HTTP status and time to the end of the response. A held device login is `status=200` whatever its outcome (see `device`) and `ms` includes the human wait. |
| `ip` | client address as the api sees it (the real client behind Caddy) |
| `auth` | what admitted the caller: `bearer`, `device`, `api_key`, `admin_key`, `anonymous`, or `public` for a public route. On a refusal: what was presented (`none` = no credential). |
| `result` | the access decision: `ok`, `unauthenticated` (401), `forbidden` (403), `rate_limited` (429), `idp_unavailable` (503), `device_flow` (a login was offered and not completed), `would_reject` (monitor mode let it through) |
| `reason` | why, on a refusal: the token cache's reason (`expired`, `aud_mismatch`, ...), `no_credential`, `invalid_api_key`, `empty_authorization`, `rate`, `concurrency`, `device_logins`. With `would_reject`: what `enforce` would have answered. |
| `who`, `sub`, `groups` | the requester claim, the CILogon `sub` and the matched group names of a token caller. Present on 403 and 429 lines too. |
| `tier` | index of the route tier that admitted the caller |
| `stale=1` | served on cached claims that could not be revalidated (CILogon unreachable) |
| `key` | fingerprint (first 12 hex of the SHA-256) of the API key presented, never the key |
| `token_cache` | how the token was resolved: `hit` (cached, no upstream call), `miss` (first sight, userinfo asked), `revalidated`, `negative_hit` (recently rejected, not asked again), `stale_served`, `expired`, `rejected`, `unavailable`, `aud_mismatch`, `iss_mismatch`. Same values as `af3cache_token_cache_total`. |
| `option` | a route option that was asked for: `<name>:<tier>` admitted by that option tier, `<name>:denied` (403), `<name>:limited` (429), `<name>:would_deny` (monitor), `<name>:idp_unavailable` |
| `device` | outcome of a held device login: `approved`, `denied`, `expired`, `timeout`, `disconnected`, `capped` |
| `query`, `seqs`, `hits`, `match` | query routes: `hit`, `miss` or `partial`; sequences asked and answered; on `/v2/query`, `exact` or `similar` |

Tokens, keys, claims, request bodies and query strings are never written.
Values that contain spaces, quotes or non-printable characters are written as
a JSON string (`who="a b"`), so a line cannot be forged or split by a caller.
`who` and `sub` identify people: treat the api log accordingly.

Reading it:

```bash
cd /opt/af3-cache/deploy/jetstream2
L="docker compose -f docker-compose.prod.yml -f docker-compose.api.yml logs --no-log-prefix"
$L --since 1h api | grep af3cache.access                       # all traffic
$L --since 1h api | grep af3cache.access | grep -v ' result=ok' # every refusal
$L --since 1h api | grep ' who=user@wisc.edu '                 # one person
$L --since 1h api | grep -c ' token_cache=miss '               # userinfo lookups
$L -f api | grep --line-buffered ' option=similarity_search'   # follow similarity use
```

## Metrics

All on the api's `/metrics` (scraped at `api:8000`, blocked at the edge).
`route` is always the route template, and `tier` is the zero-based index of
the tier within its `routes:` entry, or `none`. Nothing is labelled by `sub`,
requester, IP or token hash.

Route options reuse the tier and limit metrics with `route` set to
`<template>#<option>`, e.g. `/v2/query#similarity_search`, and `tier` the
index within the option's tiers. There `af3cache_access_tier_total` with
`tier="none"` counts flagged requests no option tier admitted (refused in
`enforce`, let through in `monitor`). Nothing is recorded for an option with
no block.

| Metric | Labels | Answers |
|---|---|---|
| `af3cache_auth_total` | `method` (`bearer`, `device`, `api_key`, `admin_key`, `none`), `result` (`ok`, `rejected`, `forbidden`, `idp_unavailable`, `would_reject`) | which credential types are in use and how checks end; `would_reject` is monitor mode |
| `af3cache_access_tier_total` | `route`, `tier` | which tier admits the traffic on each route |
| `af3cache_rate_limit_total` | `route`, `tier`, `result` (`allowed`, `limited`, `would_limit`) | rate-limit decisions; `would_limit` is monitor mode |
| `af3cache_concurrency_reject_total` | `route`, `tier` | requests refused by a concurrency cap (in monitor mode: that would be) |
| `af3cache_token_cache_total` | `result` (`hit`, `miss`, `revalidated`, `rejected`, `negative_hit`, `stale_served`, `expired`, `unavailable`, `aud_mismatch`, `iss_mismatch`) | token cache outcomes |
| `af3cache_token_cache_entries` | | entries held, negative ones included; compare with `max_entries` |
| `af3cache_idp_requests_total` | `endpoint` (`discovery`, `userinfo`, `device_authorization`, `token`), `result` (`ok`, `rejected`, `unavailable`) | outbound calls to CILogon |
| `af3cache_device_flow_total` | `result` (`started`, `approved`, `denied`, `expired`, `timeout`, `rejected`, `disconnected`, `capped`, `idp_unavailable`) | device logins by outcome |
| `af3cache_device_flow_pending` | | logins waiting for a human (held connections) |

Device-login responses are counted as requests but left out of
`af3cache_http_request_duration_seconds`, because the human wait would
distort the latency panels and alerts.

Queries worth watching in monitor mode, before switching to `enforce`:

```promql
# Would anonymous /v1/query traffic be limited? Share of decisions on the
# route that are would_limit (monitor) or limited (enforce).
sum(rate(af3cache_rate_limit_total{route="/v1/query", result=~"would_limit|limited"}[5m]))
  / sum(rate(af3cache_rate_limit_total{route="/v1/query"}[5m]))

# API-key traffic still arriving. Remove api_key / admin_key from a tier only
# when the matching line has been flat at zero for long enough to cover every
# client, including cron.
sum by (method) (increase(af3cache_auth_total{method=~"api_key|admin_key"}[24h]))

# Calls to CILogon userinfo per second, by outcome. Expect about one per live
# token per minute. A steep rise in "rejected" is a flood of unknown tokens;
# "unavailable" is a CILogon outage.
sum by (result) (rate(af3cache_idp_requests_total{endpoint="userinfo"}[5m]))

# Job tokens rejected for their audience: accepted_audiences is missing the
# client ID that credmon's tokens carry.
increase(af3cache_token_cache_total{result="aud_mismatch"}[1h])
```

The limit counters are not labelled by IP. To see which addresses carry the
anonymous `/v1/query` volume (jobs behind one NAT address share a bucket), use
the Caddy access log:

```bash
docker logs --since 1h af3cache-caddy-1 2>&1 | grep '"logger":"http.log.access' \
  | jq -r 'select(.request.uri | startswith("/v1/query")) | .request.client_ip' \
  | sort | uniq -c | sort -rn | head -20
```

## Known limits

- **All auth state is in memory.** The token cache, the rate-limit buckets,
  the in-flight counters and the pending device logins live in the api
  process. Recreating or restarting the api resets all of them: limits start
  from full buckets, every live token costs one userinfo call again, and
  pending logins are dropped.
- **Single process.** The limiters and the cache are correct because the api
  runs as one uvicorn process. Running more than one worker or replica would
  give each its own counters and cache.
- **Unknown tokens reach CILogon unthrottled.** Every bearer string that has
  never been seen costs one userinfo call, and nothing caps that rate, per IP
  or globally. This is accepted for now. Watch
  `af3cache_idp_requests_total` and `af3cache_token_cache_entries`.
- **A restart during a CILogon outage empties the cache.** Token callers then
  fail according to each route's `on_idp_unavailable` until CILogon recovers.
  Key callers are unaffected.
- **Each request without a credential needs its own login.** The device flow
  keeps no session and hands no token back.
- **Configuration changes need a recreate** of the api container. There is no
  reload.
- **An abandoned login is noticed at the next keepalive.** When a client
  disconnects, the slot it held (`max_pending_total`, `max_pending_per_ip`)
  is freed when the api next writes to the stream, one poll interval later
  (CILogon sets the interval, typically 5 s).
- **Monitor mode's key gates are path prefixes in the code**
  (`/v1/uploads/`, `/v1/admin/`), not derived from `auth.yaml`. A new gated
  area added to the file is protected in `enforce` mode only.

## Open items on the operations side

These are not decided. Nothing in this file should be read as an answer to
them.

- **A non-interactive credential for cron and maintenance.** The cron helpers
  (`sweep_ingestions.sh`, the reclassification and similarity helpers) call
  admin routes with `ADMIN_API_KEY`, and so does the NR-BLAST box when it
  posts results. Until they have a token credential that needs no human,
  `admin_key` stays on the admin tier.
- **The client's refresh-token lifetime**, which bounds how long a job can
  keep obtaining access tokens without a new login.
- **The enrollment approval flow**: how a person who follows an enrollment
  link is approved into the COmanage group.
