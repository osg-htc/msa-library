"""Who may read a cache entry: the one place that decision is written down.

An entry is `public` (everyone) or `private` (its owner). Every code path that
can surface an entry or facts about it asks this module instead of comparing
owner columns itself: the exact and similarity query paths, the access bump,
the similarity index dumps, /v1/stats, the upload-request "already cached"
answer, the entries endpoints and read-token issuing.

That is deliberate. Sharing a private entry with other people later means
adding one more arm to `readable_sql` (for example
`or exists (select 1 from entry_grants g where g.entry_id = e.id and ...)`)
and nothing else: no caller spells out "owner = caller".

A caller has an identity here only when it presented a CILogon token
(`Principal.is_oidc` with a `sub`). API keys, the admin key and anonymous
callers are `NO_VIEWER` and see public entries only. That includes every
caller while auth.yaml is `enabled: false` (no token is ever looked up) and a
caller that `enforcement: monitor` let through as anonymous.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal

Visibility = Literal["public", "private"]
PUBLIC: Visibility = "public"
PRIVATE: Visibility = "private"


@dataclass(frozen=True)
class Viewer:
    """The identity an access decision is made for. `(issuer, sub)` is the
    owner key stored on msa_ingestions / msa_cache_entries."""

    issuer: str | None = None
    sub: str | None = None

    @property
    def identified(self) -> bool:
        return bool(self.issuer and self.sub)

    @classmethod
    def from_principal(cls, principal: Principal) -> Viewer:
        if principal.is_oidc and principal.issuer and principal.sub:
            return cls(issuer=principal.issuer, sub=principal.sub)
        return NO_VIEWER


NO_VIEWER = Viewer()


def owner_sql(
    alias: str, viewer: Viewer, *, prefix: str = "viewer"
) -> tuple[str, dict[str, str]]:
    """`<alias> is owned by viewer` as (sql, binds). Always false for a
    caller without an identity. `alias` names a row of msa_cache_entries or
    msa_ingestions (both carry owner_issuer / owner_sub)."""
    if not viewer.identified:
        return "false", {}
    return (
        f"({alias}.owner_issuer = :{prefix}_iss and {alias}.owner_sub = :{prefix}_sub)",
        {f"{prefix}_iss": viewer.issuer or "", f"{prefix}_sub": viewer.sub or ""},
    )


def readable_sql(
    alias: str, viewer: Viewer, *, prefix: str = "viewer"
) -> tuple[str, dict[str, str]]:
    """`viewer may read <alias>` as (sql, binds), for a WHERE clause.

    `alias` is a row of msa_cache_entries. This is the predicate to extend
    when entries can be shared."""
    if not viewer.identified:
        return f"{alias}.visibility = 'public'", {}
    owned, binds = owner_sql(alias, viewer, prefix=prefix)
    return f"({alias}.visibility = 'public' or {owned})", binds


def public_sql(alias: str) -> str:
    """What a caller with no identity may read. Used where the result is
    shared between callers (similarity indexes, /v1/stats)."""
    return readable_sql(alias, NO_VIEWER)[0]


def readable_private_sql(
    alias: str, viewer: Viewer, *, prefix: str = "viewer"
) -> tuple[str, dict[str, str]]:
    """`viewer may read <alias> AND it is not public` as (sql, binds): what a
    caller can read beyond what everyone can. Always false for a caller
    without an identity.

    Derived from readable_sql, not written out separately, so an entry shared
    with the viewer later counts here with no further change. Used to build
    the per-request similarity target of a caller's own private sequences."""
    if not viewer.identified:
        return "false", {}
    readable, binds = readable_sql(alias, viewer, prefix=prefix)
    return f"({readable} and not ({public_sql(alias)}))", binds


@dataclass(frozen=True)
class EntryRecord:
    """An entry as the entries endpoints need it. Only ever built for a
    viewer who may read it."""

    id: int
    entry_id: str
    seq_hash: str
    seq_length: int
    source: str
    osdf_uri: str
    db_version: str
    species: str
    query_name: str
    a3m_size_bytes: int | None
    a3m_sha256: str | None
    n_sequences: int | None
    visibility: Visibility
    status: str
    created_at: datetime
    owned: bool


_ENTRY_SQL = """
    select e.id, e.entry_id::text as entry_id, sq.seq_hash, sq.seq_length,
           e.source, e.osdf_uri, e.db_version, e.species, e.query_name,
           e.a3m_size_bytes, e.a3m_sha256, e.n_sequences, e.visibility,
           e.status, e.created_at, {owned} as owned
      from public.msa_cache_entries e
      join public.msa_sequences sq on sq.id = e.sequence_id
     where e.entry_id = :entry_id
       and {readable}
"""


async def get_readable_entry(
    session: AsyncSession, entry_id: str, viewer: Viewer
) -> EntryRecord | None:
    """The entry, or None when it does not exist OR the viewer may not read
    it. Callers must answer both cases identically (404 entry_not_found), so
    a response never confirms that someone else's private entry exists."""
    readable, binds = readable_sql("e", viewer)
    owned, owned_binds = owner_sql("e", viewer, prefix="own")
    row = (
        await session.execute(
            text(_ENTRY_SQL.format(readable=readable, owned=owned)),
            {"entry_id": entry_id, **binds, **owned_binds},
        )
    ).one_or_none()
    return EntryRecord(**dict(row._mapping)) if row is not None else None


def may_act_on_ingestion(row, viewer: Viewer, *, admin: bool = False) -> bool:
    """May this caller see or drive the ingestion `row` (anything with
    visibility / owner_issuer / owner_sub)?

    A private ingestion answers its owner and admins only. A public one
    answers any caller the route admits, as it always has: several callers
    can legitimately share one in-flight public upload."""
    if row.visibility != PRIVATE or admin:
        return True
    return (
        viewer.identified
        and row.owner_issuer == viewer.issuer
        and row.owner_sub == viewer.sub
    )


def may_read_ingestion(
    row, viewer: Viewer, *, admin: bool = False, key_caller: bool = False
) -> bool:
    """May this caller read the status of the upload `row` (GET
    /v1/uploads/{id})? Stricter than may_act_on_ingestion: the uploader and
    admins, nobody else.

    * An upload with an owner: that owner.
    * An upload without one was made with an API key (or by an admin
      ingest). Key holders cannot be told apart, so "the uploader" is any
      API-key caller; a signed-in user is not.
    """
    if admin:
        return True
    if row.owner_sub is None:
        return key_caller
    return (
        viewer.identified
        and row.owner_issuer == viewer.issuer
        and row.owner_sub == viewer.sub
    )


def can_manage(entry: EntryRecord) -> bool:
    """May the viewer this record was loaded for change the entry (today:
    make it public)? Owner only; a future reader-by-grant is not a manager."""
    return entry.owned
