"""msa_ingestions.publish_source: the API, not a name pattern, decides the flip.

0017 published a community upload under another source (OSG-Generated) when
msa_ingestions.requester matched one of that source's
`msa_sources.authorized_requesters` LIKE patterns. `requester` is free text
from the upload-request body, so anyone holding an upload credential could
write 'damorales4@anything' and have their MSA published as OSG-Generated
(permanent, no idle TTL). The decision therefore moves to the API, which knows
the caller's VERIFIED identity and group membership; the database only carries
the result:

* `msa_ingestions.publish_source text null` — written by the API at
  upload-request time (ingestion_service.request_upload). Names the source the
  entry should publish under; NULL = publish under the requested (community)
  source. Deliberately no FK to msa_sources: a stale or mistyped name must
  degrade to "publish as community", never fail the upload, and the trigger
  checks existence + enabled at publish time anyway.
* `apply_requester_source_rule()` is replaced in place (same name, so the
  0017 trigger msa_cache_entries_requester_source_bi needs no change). Same
  scope and same in-flight lookup as 0017 — community-source inserts only, the
  ingestion found via (seq_hash, source, db_version, status in
  pending/uploaded, osdf_uri) — but it now reads that row's publish_source and
  applies it only if it names an existing, enabled msa_sources row. It no
  longer reads `requester` or `authorized_requesters` at all.
  sync_ingestion_source_from_entry / msa_ingestions_sync_source_bu are
  untouched: the audit row still follows its entry.
* `authorized_requesters` is emptied on every source and its comment marks it
  retired. The column stays (dropping it is a later cleanup once nothing
  external reads it).

OPERATIONAL NOTE: from the moment this runs, uploads that relied on the name
patterns publish as 'Community Contributed - Cached' until their callers
present a verified identity that the API maps to a publish_source. In-flight
ingestions created before this migration have publish_source NULL and so
publish as community too. The nightly promote_requester_source.sh reads
publish_source as of this revision and will NOT re-source them afterwards.

Lock footprint: add column (nullable, no default) is instant but takes ACCESS
EXCLUSIVE on msa_ingestions, hence the lock_timeout; create or replace function
and the 8-row update are trivial. Run with the api stopped, like 0017 (see
deploy/jetstream2/docs/redeploy.md), and deploy the API that writes
publish_source in the same window.

Downgrade restores the 0017 function body and the two patterns 0017 seeded on
OSG-Generated (any patterns added by hand after 0017 are not recoverable), and
drops the column. The 0017 SQL is copied here verbatim so this file does not
import 0017.

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-20
"""

from __future__ import annotations

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels = None
depends_on = None

COMMUNITY_SOURCE = "Community Contributed - Cached"

UPGRADE_STATEMENTS: list[str] = [
    "set local lock_timeout = '10s'",
    "alter table public.msa_ingestions add column publish_source text null",
    """
    comment on column public.msa_ingestions.publish_source is
      'Set by the API from the caller''s VERIFIED identity (group membership) at '
      'upload-request time. Names the msa_sources row the cache entry should be '
      'published under; applied by trigger msa_cache_entries_requester_source_bi '
      'only if that source exists and is enabled. NULL = publish under the '
      'requested (community) source.'
    """,
    f"""
    create or replace function public.apply_requester_source_rule() returns trigger
    language plpgsql set search_path = pg_catalog, public as $$
    declare
        v_hash    text;
        v_publish text;
        v_to      text;
    begin
        if NEW.source <> '{COMMUNITY_SOURCE}' then
            return NEW;
        end if;
        select seq_hash into v_hash from public.msa_sequences where id = NEW.sequence_id;
        if v_hash is null then
            return NEW;
        end if;
        -- the in-flight ingestion being published: at most one per
        -- (seq_hash, source, db_version) among pending/uploaded rows
        -- (msa_ingestions_inflight_uniq). osdf_uri is a belt-and-braces filter.
        select i.publish_source into v_publish
          from public.msa_ingestions i
         where i.seq_hash = v_hash
           and i.source = NEW.source
           and i.db_version = NEW.db_version
           and i.status in ('pending', 'uploaded')
           and i.osdf_uri = NEW.osdf_uri
         limit 1;
        if v_publish is null then
            return NEW;
        end if;
        -- publish_source was decided by the API from a verified identity; the
        -- only thing checked here is that it names a real, enabled source.
        select s.name into v_to
          from public.msa_sources s
         where s.enabled
           and s.name = v_publish
           and s.name <> NEW.source;
        if v_to is not null then
            NEW.source := v_to;
        end if;
        return NEW;
    end
    $$
    """,
    "update public.msa_sources set authorized_requesters = '{}'",
    """
    comment on column public.msa_sources.authorized_requesters is
      'RETIRED by migration 0018 and unused: always empty, read by nothing. The '
      'publish-time source flip is now driven by msa_ingestions.publish_source, '
      'which the API sets from the caller''s verified identity.'
    """,
]

DOWNGRADE_STATEMENTS: list[str] = [
    "set local lock_timeout = '10s'",
    # ---- verbatim from 0017 -------------------------------------------------
    f"""
    create or replace function public.apply_requester_source_rule() returns trigger
    language plpgsql set search_path = pg_catalog, public as $$
    declare
        v_hash      text;
        v_requester text;
        v_to        text;
    begin
        if NEW.source <> '{COMMUNITY_SOURCE}' then
            return NEW;
        end if;
        select seq_hash into v_hash from public.msa_sequences where id = NEW.sequence_id;
        if v_hash is null then
            return NEW;
        end if;
        -- the in-flight ingestion being published: at most one per
        -- (seq_hash, source, db_version) among pending/uploaded rows
        -- (msa_ingestions_inflight_uniq). osdf_uri is a belt-and-braces filter.
        select i.requester into v_requester
          from public.msa_ingestions i
         where i.seq_hash = v_hash
           and i.source = NEW.source
           and i.db_version = NEW.db_version
           and i.status in ('pending', 'uploaded')
           and i.osdf_uri = NEW.osdf_uri
         limit 1;
        if v_requester is null then
            return NEW;
        end if;
        select s.name into v_to
          from public.msa_sources s
         where s.enabled
           and s.name <> NEW.source
           and cardinality(s.authorized_requesters) > 0
           and v_requester like any (s.authorized_requesters)
         order by s.name
         limit 1;
        if v_to is not null then
            NEW.source := v_to;
        end if;
        return NEW;
    end
    $$
    """,
    f"""
    comment on column public.msa_sources.authorized_requesters is
      'SQL LIKE patterns. A community upload (source ''{COMMUNITY_SOURCE}'') whose '
      'msa_ingestions.requester matches any element is published under THIS source '
      'instead. Applied by trigger msa_cache_entries_requester_source_bi at '
      'cache-entry insert; the nightly promote_requester_source.sh is a safety net.'
    """,
    """
    update public.msa_sources
       set authorized_requesters = array['damorales4%', 'daniel.morales.1@ap40.uw.osg-htc.org']
     where name = 'OSG-Generated'
    """,
    # ---- end verbatim -------------------------------------------------------
    "alter table public.msa_ingestions drop column if exists publish_source",
]


def upgrade() -> None:
    for stmt in UPGRADE_STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_STATEMENTS:
        op.execute(stmt)
