"""Indexes for GET /v1/entries (browse and text search over cache entries).

The listing is "newest first" with keyset paging on (created_at, entry_id),
optional exact filters on species and source, and a case-insensitive substring
search over query_name and species. Nothing here changes data.

* extension pg_trgm (trusted since PG13; ships with the postgres image).
* msa_cache_entries_browse_idx   (created_at desc, entry_id desc)
    the unfiltered listing and every page after it: an index walk that stops
    after `limit` rows.
* msa_cache_entries_species_browse_idx (species, created_at desc, entry_id desc)
    `species=` (about 25k distinct values), already in listing order.
* msa_cache_entries_source_browse_idx  (source, created_at desc, entry_id desc)
    `source=`. Without it a filter on a source with few or no entries walks
    the whole browse index before it can answer.
* msa_cache_entries_unclassified_browse_idx (created_at desc, entry_id desc)
    partial, over entries whose species AND query_name are still a
    placeholder ('Pending Classification' / 'Unclassified'): `classified=false`.
    The predicate must stay textually in step with
    app/services/entry_browse.py `_UNCLASSIFIED_SQL`.
* msa_cache_entries_query_name_trgm / msa_cache_entries_species_trgm
    GIN (gin_trgm_ops) for `ilike '%term%'` on a term of 3+ characters.

entry_id is the tie-break rather than the bigserial id on purpose: the paging
cursor carries the tie-break value, and a sequential id in a cursor would let
a caller see gaps where entries they cannot read sit.

Lock footprint: plain CREATE INDEX takes SHARE on msa_cache_entries: reads
continue, writes wait. Query hits write (the last_accessed_at bump), so run it
with the api stopped, like 0017-0019 (deploy/jetstream2/docs/redeploy.md).
Build times on a copy of production (1.66M rows) are in
deploy/jetstream2/docs/private-entries.md, "Browsing".

Downgrade drops the indexes and leaves the extension in place (dropping an
extension something else may have started using is not this revision's call).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels = None
depends_on = None

UPGRADE_STATEMENTS: list[str] = [
    "set local lock_timeout = '10s'",
    "create extension if not exists pg_trgm",
    "create index msa_cache_entries_browse_idx "
    "on public.msa_cache_entries (created_at desc, entry_id desc)",
    "create index msa_cache_entries_species_browse_idx "
    "on public.msa_cache_entries (species, created_at desc, entry_id desc)",
    "create index msa_cache_entries_source_browse_idx "
    "on public.msa_cache_entries (source, created_at desc, entry_id desc)",
    "create index msa_cache_entries_unclassified_browse_idx "
    "on public.msa_cache_entries (created_at desc, entry_id desc) "
    "where species in ('Unclassified', 'Pending Classification') "
    "and query_name in ('Unclassified', 'Pending Classification')",
    "create index msa_cache_entries_query_name_trgm "
    "on public.msa_cache_entries using gin (query_name gin_trgm_ops)",
    "create index msa_cache_entries_species_trgm "
    "on public.msa_cache_entries using gin (species gin_trgm_ops)",
]

DOWNGRADE_STATEMENTS: list[str] = [
    "drop index if exists public.msa_cache_entries_species_trgm",
    "drop index if exists public.msa_cache_entries_query_name_trgm",
    "drop index if exists public.msa_cache_entries_unclassified_browse_idx",
    "drop index if exists public.msa_cache_entries_source_browse_idx",
    "drop index if exists public.msa_cache_entries_species_browse_idx",
    "drop index if exists public.msa_cache_entries_browse_idx",
]


def upgrade() -> None:
    for stmt in UPGRADE_STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_STATEMENTS:
        op.execute(stmt)
