"""Sequence lookup + idempotent get-or-create.

Reads join msa_sequences + msa_cache_entries directly (the same join the
legacy `msa_cache_lookup` view makes; that view is public-entries-only since
migration 0019), plus `msa_sources` to honor the `enabled` flag, so community-
contributed entries surface identically to OSG/GDM/etc.

Which entries a caller gets is decided by entry_access.readable_sql for the
`viewer` passed to lookup(): public entries, plus the viewer's own private
ones. The default viewer has no identity and sees public entries only.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.hashing import normalize_sequence, sequence_hash
from app.services.entry_access import NO_VIEWER, Viewer, readable_sql


@dataclass(frozen=True)
class LookupRow:
    seq_hash: str
    sequence: str
    seq_length: int
    molecule_type: str
    source: str
    osdf_uri: str
    db_version: str
    a3m_size_bytes: int | None
    a3m_sha256: str | None
    n_sequences: int | None
    species: str
    query_name: str
    visibility: str = "public"
    entry_id: str | None = None


# Returns ALL enabled sources for the sequence(s) that are active and not idle.
# The server does NO source preference/selection — the calling job decides which
# hit to pull (and which db_version it wants). Idle filtering is applied here
# defensively even between sweeps so an idle entry is never served.
# Ordered by entry id (oldest first) so the hit order for a sequence is stable;
# it used to be whatever the planner produced.
_LOOKUP_SQL = """
    select sq.seq_hash, sq.sequence, sq.seq_length, sq.molecule_type,
           e.source, e.osdf_uri, e.db_version,
           e.a3m_size_bytes, e.a3m_sha256, e.n_sequences,
           e.species, e.query_name,
           e.visibility, e.entry_id::text as entry_id
    from public.msa_sequences sq
    join public.msa_cache_entries e on e.sequence_id = sq.id
    join public.msa_sources s on s.name = e.source
    where sq.seq_hash in :hashes
      and e.status = 'active'
      and (s.idle_ttl_days is null
           or e.last_accessed_at > now() - make_interval(days => s.idle_ttl_days))
      and {readable}
      {enabled_clause}
      {source_clause}
    order by e.id
"""

# Coarsened access-bump: only refresh entries whose last_accessed_at is older
# than the configured granularity, bounding write amplification on hot reads.
# Restricted to what the viewer may read: someone else's query for the same
# sequence must not keep a private entry alive under idle eviction.
_BUMP_SQL = """
    update public.msa_cache_entries e
       set last_accessed_at = now()
      from public.msa_sequences sq
     where e.sequence_id = sq.id
       and sq.seq_hash in :hashes
       and e.status = 'active'
       and e.last_accessed_at < now() - make_interval(secs => :gran)
       and {readable}
       {source_clause}
"""


class SequenceService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def lookup(
        self,
        seq_hashes: list[str],
        sources: list[str] | None = None,
        *,
        enabled_only: bool = True,
        viewer: Viewer = NO_VIEWER,
    ) -> list[LookupRow]:
        """Active, non-idle entries for the hashes that `viewer` may read."""
        if not seq_hashes:
            return []
        enabled_clause = "and s.enabled = true" if enabled_only else ""
        source_clause = "and e.source in :sources" if sources else ""
        readable, viewer_binds = readable_sql("e", viewer)
        stmt = text(
            _LOOKUP_SQL.format(
                enabled_clause=enabled_clause,
                source_clause=source_clause,
                readable=readable,
            )
        ).bindparams(bindparam("hashes", expanding=True))
        params: dict[str, object] = {"hashes": list(set(seq_hashes)), **viewer_binds}
        if sources:
            stmt = stmt.bindparams(bindparam("sources", expanding=True))
            params["sources"] = sources
        result = await self.session.execute(stmt, params)
        rows = [LookupRow(**dict(r._mapping)) for r in result]
        if rows:
            await self._bump_access(params["hashes"], sources, viewer)
        return rows

    async def _bump_access(
        self,
        seq_hashes: list[str],
        sources: list[str] | None,
        viewer: Viewer = NO_VIEWER,
    ) -> None:
        gran = get_settings().access_bump_granularity_seconds
        source_clause = "and e.source in :sources" if sources else ""
        readable, viewer_binds = readable_sql("e", viewer)
        stmt = text(
            _BUMP_SQL.format(source_clause=source_clause, readable=readable)
        ).bindparams(bindparam("hashes", expanding=True))
        params: dict[str, object] = {
            "hashes": seq_hashes, "gran": gran, **viewer_binds,
        }
        if sources:
            stmt = stmt.bindparams(bindparam("sources", expanding=True))
            params["sources"] = sources
        await self.session.execute(stmt, params)

    async def get_or_create_sequence_id(
        self, normalized: str, *, molecule_type: str = "protein"
    ) -> int:
        """Idempotent INSERT ... ON CONFLICT then SELECT. Returns msa_sequences.id."""
        seq_hash = sequence_hash(normalized, already_normalized=True)
        await self.session.execute(
            text(
                """
                insert into public.msa_sequences
                    (seq_hash, sequence, seq_length, molecule_type)
                values (:h, :s, :len, :mt)
                on conflict (seq_hash) do nothing
                """
            ),
            {
                "h": seq_hash,
                "s": normalized,
                "len": len(normalized),
                "mt": molecule_type,
            },
        )
        row = await self.session.execute(
            text("select id from public.msa_sequences where seq_hash = :h"),
            {"h": seq_hash},
        )
        return int(row.scalar_one())

    @staticmethod
    def normalize_and_hash(raw: str) -> tuple[str, str]:
        norm = normalize_sequence(raw)
        return norm, sequence_hash(norm, already_normalized=True)
