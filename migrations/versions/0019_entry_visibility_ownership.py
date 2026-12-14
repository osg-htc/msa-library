"""Visibility and ownership on cache entries and ingestions.

Every entry is `public` (the default, and what every existing row becomes) or
`private` (readable by its owner only). The owner is the CILogon identity that
requested the upload, stored as (owner_issuer, owner_sub); NULL for API-key
uploads, admin ingests, bulk SQL ingests and everything that predates this
revision. The API decides who may read what (app/services/entry_access.py);
the database carries the facts and the uniqueness rules.

msa_cache_entries
* `visibility text not null default 'public'` + check.
* `owner_issuer`, `owner_sub` (nullable) + check: a private row has an owner.
* `entry_id uuid not null default gen_random_uuid()`, unique: the opaque id
  the API exposes (`entry_id` on query hits, `/v1/entries/{entry_id}`). The
  bigserial `id` is never exposed: gaps in a sequential id would hint at
  entries a caller cannot see.
* The unique constraint `msa_cache_entries_seq_src_dbver_key
  (sequence_id, source, db_version)` is REPLACED by two partial unique
  indexes, so one user's private copy and a public copy of the same sequence
  can coexist:
    msa_cache_entries_public_key  (sequence_id, source, db_version)
                                  where visibility = 'public'
    msa_cache_entries_private_key (sequence_id, source, db_version,
                                   owner_issuer, owner_sub)
                                  where visibility = 'private'
  CONSEQUENCE: `on conflict (sequence_id, source, db_version)` no longer
  matches anything and fails with "no unique or exclusion constraint
  matching". Writers of public rows must say
  `on conflict (sequence_id, source, db_version) where visibility = 'public'`
  (the API and scripts/bulk_ingest_sql.py do as of this revision; any
  hand-written SQL must be updated the same way).

msa_ingestions
* `visibility`, `owner_issuer`, `owner_sub`, same checks.
* `msa_ingestions_inflight_uniq` is narrowed to public rows and joined by
  `msa_ingestions_inflight_private_uniq` (... owner_issuer, owner_sub) for
  private ones: an in-flight private upload is only ever reused by its owner.
* `msa_ingestions_owner_idx (owner_issuer, owner_sub, created_at desc)` for
  the per-user contributions listing.

Legacy anon/PostgREST read path (nothing serves it today, but the grants are
live): the `msa_cache_lookup` view and the anon RLS policies are narrowed to
public entries, so that path can never show a private one. The sequences
policy goes through a small SECURITY DEFINER function,
msa_sequence_anon_visible(), because a policy subquery run as anon cannot see
the private entries it needs to know about.

The publish-time trigger apply_requester_source_rule() is unchanged: it finds
the ingestion being published by osdf_uri, which is unique per ingestion (the
API refuses a private upload unless the object name contains the ingestion
id).

Lock footprint: the entry_id default is volatile, so `add column` REWRITES
msa_cache_entries under ACCESS EXCLUSIVE (about 565k rows: seconds), and the
two unique indexes are built in the same transaction. Run with the api
stopped, like 0017/0018 (deploy/jetstream2/docs/redeploy.md), and deploy the
API of this revision in the same window: the previous API cannot publish
against this schema (its ON CONFLICT target is gone).

Downgrade REFUSES to run while a private entry or an in-flight private
ingestion exists: dropping the columns would republish them as public, or
collide with the restored unique constraint. Make them public or delete them
first, deliberately.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels = None
depends_on = None

_VIEW_COLUMNS = """
  select s.seq_hash, s.sequence, s.seq_length, s.molecule_type,
         e.source, e.osdf_uri, e.a3m_size_bytes, e.a3m_sha256, e.n_sequences,
         e.db_version, e.status, e.last_accessed_at,
         e.species, e.query_name
  from public.msa_sequences s
  join public.msa_cache_entries e on e.sequence_id = s.id
"""

_VIEW_PUBLIC_ONLY = f"""
create view public.msa_cache_lookup as
{_VIEW_COLUMNS}
  where e.visibility = 'public'
"""

# verbatim from 0010
_VIEW_0018 = f"""
create view public.msa_cache_lookup as
{_VIEW_COLUMNS}
"""

_VISIBILITY_CHECK = "check (visibility in ('public', 'private'))"
_OWNER_CHECK = (
    "check (visibility = 'public' "
    "or (owner_issuer is not null and owner_sub is not null))"
)

UPGRADE_STATEMENTS: list[str] = [
    "set local lock_timeout = '10s'",
    # ---- msa_cache_entries --------------------------------------------------
    f"""
    alter table public.msa_cache_entries
      add column visibility text not null default 'public',
      add column owner_issuer text null,
      add column owner_sub text null,
      add column entry_id uuid not null default gen_random_uuid(),
      add constraint msa_cache_entries_visibility_check {_VISIBILITY_CHECK},
      add constraint msa_cache_entries_private_owner_check {_OWNER_CHECK}
    """,
    "create unique index msa_cache_entries_entry_id_key "
    "on public.msa_cache_entries (entry_id)",
    "alter table public.msa_cache_entries "
    "drop constraint msa_cache_entries_seq_src_dbver_key",
    "create unique index msa_cache_entries_public_key "
    "on public.msa_cache_entries (sequence_id, source, db_version) "
    "where visibility = 'public'",
    "create unique index msa_cache_entries_private_key "
    "on public.msa_cache_entries "
    "(sequence_id, source, db_version, owner_issuer, owner_sub) "
    "where visibility = 'private'",
    """
    comment on column public.msa_cache_entries.visibility is
      'public = readable by everyone; private = readable by its owner only. '
      'Enforced by the API (app/services/entry_access.py).'
    """,
    """
    comment on column public.msa_cache_entries.owner_sub is
      'CILogon sub (with owner_issuer) of the caller whose upload published '
      'this entry. NULL for API-key uploads, admin/bulk ingests and rows that '
      'predate migration 0019.'
    """,
    """
    comment on column public.msa_cache_entries.entry_id is
      'Opaque id exposed by the API (query hits, /v1/entries/{entry_id}). The '
      'bigserial id is internal and never exposed.'
    """,
    # ---- msa_ingestions -----------------------------------------------------
    f"""
    alter table public.msa_ingestions
      add column visibility text not null default 'public',
      add column owner_issuer text null,
      add column owner_sub text null,
      add constraint msa_ingestions_visibility_check {_VISIBILITY_CHECK},
      add constraint msa_ingestions_private_owner_check {_OWNER_CHECK}
    """,
    "drop index if exists public.msa_ingestions_inflight_uniq",
    "create unique index msa_ingestions_inflight_uniq "
    "on public.msa_ingestions (seq_hash, source, db_version) "
    "where status in ('pending', 'uploaded') and visibility = 'public'",
    "create unique index msa_ingestions_inflight_private_uniq "
    "on public.msa_ingestions "
    "(seq_hash, source, db_version, owner_issuer, owner_sub) "
    "where status in ('pending', 'uploaded') and visibility = 'private'",
    "create index msa_ingestions_owner_idx "
    "on public.msa_ingestions (owner_issuer, owner_sub, created_at desc) "
    "where owner_sub is not null",
    """
    comment on column public.msa_ingestions.owner_sub is
      'CILogon sub (with owner_issuer) of the caller that requested the '
      'upload, from the verified token, never from the request body. NULL for '
      'API-key uploads, admin ingests and rows that predate migration 0019. '
      'Unlike requester (eppn/email/sub, or free text) this is a stable key.'
    """,
    # ---- legacy anon read path: public entries only -------------------------
    "drop view if exists public.msa_cache_lookup",
    _VIEW_PUBLIC_ONLY,
    "alter view public.msa_cache_lookup set (security_invoker = on)",
    "grant select on public.msa_cache_lookup to anon",
    'alter policy "anon_read_cache_entries" on public.msa_cache_entries '
    "using (visibility = 'public')",
    # A sequence is hidden from anon only while every entry it has is private.
    # SECURITY DEFINER: evaluated as anon, the policy's own subquery would be
    # filtered by the entries policy above and could not see the private rows
    # it has to know about.
    """
    create function public.msa_sequence_anon_visible(sid bigint) returns boolean
    language sql stable security definer set search_path = pg_catalog, public as $$
        select exists (select 1 from public.msa_cache_entries e
                        where e.sequence_id = sid and e.visibility = 'public')
            or not exists (select 1 from public.msa_cache_entries e
                            where e.sequence_id = sid)
    $$
    """,
    'alter policy "anon_read_sequences" on public.msa_sequences '
    "using (public.msa_sequence_anon_visible(id))",
]

_DOWNGRADE_GUARD = """
do $$
begin
    if exists (select 1 from public.msa_cache_entries where visibility = 'private')
       or exists (select 1 from public.msa_ingestions
                   where visibility = 'private'
                     and status in ('pending', 'uploaded')) then
        raise exception
            'refusing to downgrade 0019: private cache entries or in-flight '
            'private ingestions exist. Dropping visibility would expose them '
            'as public. Make them public or delete them first.';
    end if;
end
$$
"""

DOWNGRADE_STATEMENTS: list[str] = [
    "set local lock_timeout = '10s'",
    _DOWNGRADE_GUARD,
    'alter policy "anon_read_sequences" on public.msa_sequences using (true)',
    "drop function if exists public.msa_sequence_anon_visible(bigint)",
    'alter policy "anon_read_cache_entries" on public.msa_cache_entries using (true)',
    "drop view if exists public.msa_cache_lookup",
    _VIEW_0018,
    "alter view public.msa_cache_lookup set (security_invoker = on)",
    "grant select on public.msa_cache_lookup to anon",
    # ---- msa_ingestions -----------------------------------------------------
    "drop index if exists public.msa_ingestions_owner_idx",
    "drop index if exists public.msa_ingestions_inflight_private_uniq",
    "drop index if exists public.msa_ingestions_inflight_uniq",
    "create unique index msa_ingestions_inflight_uniq "
    "on public.msa_ingestions (seq_hash, source, db_version) "
    "where status in ('pending', 'uploaded')",
    """
    alter table public.msa_ingestions
      drop constraint if exists msa_ingestions_private_owner_check,
      drop constraint if exists msa_ingestions_visibility_check,
      drop column if exists owner_sub,
      drop column if exists owner_issuer,
      drop column if exists visibility
    """,
    # ---- msa_cache_entries --------------------------------------------------
    "drop index if exists public.msa_cache_entries_private_key",
    "drop index if exists public.msa_cache_entries_public_key",
    "drop index if exists public.msa_cache_entries_entry_id_key",
    """
    alter table public.msa_cache_entries
      drop constraint if exists msa_cache_entries_private_owner_check,
      drop constraint if exists msa_cache_entries_visibility_check,
      drop column if exists entry_id,
      drop column if exists owner_sub,
      drop column if exists owner_issuer,
      drop column if exists visibility
    """,
    "alter table public.msa_cache_entries "
    "add constraint msa_cache_entries_seq_src_dbver_key "
    "unique (sequence_id, source, db_version)",
]


def upgrade() -> None:
    for stmt in UPGRADE_STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_STATEMENTS:
        op.execute(stmt)
