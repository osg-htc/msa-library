-- promote_requester_source.sql — safety net behind the publish-time trigger
-- (migrations 0017/0018). Flips cache entries whose CURRENT source is
-- :from_source to the source named by the contributing ingestion's
-- publish_source (set by the API from the caller's verified identity), if
-- that names an existing, ENABLED msa_sources row — the same rule the trigger
-- applies. Ingestions with publish_source NULL are never touched; requester
-- names and msa_sources.authorized_requesters (retired in 0018) are not
-- consulted. Driven by promote_requester_source.sh, which sets the psql
-- variable :from_source.
--
-- The trigger msa_cache_entries_requester_source_bi does this at insert, so a
-- normal run finds nothing. It still matters for anything that slipped past
-- the trigger (e.g. the target source was disabled at publish time and has
-- been re-enabled since). Rows that would collide with an existing
-- target-source entry for the same (sequence_id, db_version) — a re-upload of
-- an already-promoted sequence — are SKIPPED and reported, never deleted.
-- Idempotent: a second run finds nothing and changes nothing.
begin;

-- 1. Freeze the target set so both updates hit exactly the same rows.
--    One target per entry: if several ingestions link to it with different
--    publish_source values, the alphabetically first name wins.
create temp table _reclass_ids on commit drop as
with t as (
  select e.id, e.sequence_id, e.db_version, min(s.name) as to_source
    from public.msa_cache_entries e
    join public.msa_ingestions   i on i.cache_entry_id = e.id
    join public.msa_sources      s on s.enabled
                                   and s.name <> e.source
                                   and s.name = i.publish_source
   where e.source = :'from_source'
   group by e.id, e.sequence_id, e.db_version
)
select t.id, t.to_source,
       exists (select 1 from public.msa_cache_entries o
                where o.sequence_id = t.sequence_id
                  and o.db_version  = t.db_version
                  and o.source      = t.to_source) as collides
  from t;

-- 2. Cache entries (what the lookup view / clients see).
update public.msa_cache_entries e
   set source = r.to_source, updated_at = now()
  from _reclass_ids r
 where e.id = r.id
   and not r.collides
   and e.source = :'from_source';

-- 3. Keep the ingestion audit rows consistent with their published entry.
update public.msa_ingestions i
   set source = r.to_source, updated_at = now()
  from _reclass_ids r
 where i.cache_entry_id = r.id
   and not r.collides
   and i.source = :'from_source';

-- 4. One line for the log: "<n_promoted> <n_skipped> <skipped ids or ->"
select count(*) filter (where not collides)
       || ' ' || count(*) filter (where collides)
       || ' ' || coalesce(string_agg(id::text, ',' order by id) filter (where collides), '-')
  from _reclass_ids;

commit;
