"""msa_in_flight_claims: informational "someone is computing this" claims.

A job POSTs a claim before it starts computing an alignment; /v1/query and
/v2/query list the open claims for each sequence so another client can decide
to wait instead of recomputing. The claim is deleted when the job requests its
upload (POST /v1/uploads/request with in_flight_claim_id), when the job
releases it, or by the prune once `expires_at` has passed.

Everything here is BEST EFFORT. The app wraps every statement against this
table that runs inside another operation in its own savepoint with a short
statement_timeout (app/services/in_flight_service.py), so a problem with this
table can never fail a query or an upload.

Write-churn choices (rows live minutes to hours; insert + heartbeat updates +
delete per alignment):

* UNLOGGED — no WAL. The table is EMPTIED by crash recovery / an unclean
  shutdown. That is acceptable by design: jobs keep running, their close-out
  finds no row and is ignored, and the only cost is possible duplicate compute.
* Only one secondary index (seq_hash, the query-side lookup). `expires_at`,
  `last_heartbeat_at` and `status` are deliberately NOT indexed so a heartbeat
  is a HOT update; fillfactor 70 leaves room on the page for it. The prune
  scans the table, which only ever holds open claims.
* Tighter per-table autovacuum so dead tuples from the churn are collected
  long before the default 20% threshold.

RLS is enabled with no anon policy (deny by default, like msa_ingestions).
postgres-exporter needs its own grant + policy, applied by hand per
deploy/jetstream2/docs/redeploy.md:

    GRANT SELECT ON public.msa_in_flight_claims TO af3_exporter;
    CREATE POLICY exporter_read_msa_in_flight_claims
        ON public.msa_in_flight_claims FOR SELECT TO af3_exporter USING (true);

Also adds msa_ingestions.in_flight_claim_id (nullable uuid, NO foreign key —
the claim row is deleted at close-out). It is the durable record of which
claim an upload request closed, written by the same savepoint that deletes the
claim and only when a claim really was deleted. The ingestion INSERT itself
does not reference the column.

Lock footprint: `add column` of a nullable column with no default is
catalog-only, but takes ACCESS EXCLUSIVE on msa_ingestions for an instant and
queues behind any in-progress writer, hence the lock_timeout. The migration is
purely additive: the previous api image runs unchanged against the new schema,
so it can be applied while the api is up.

Idempotent on purpose (`if not exists`): this revision was first deployed as
"0018" on one instance, before it was renumbered behind the publish-source,
visibility and browse-index revisions. That database already has the table and
the column; after it is re-stamped (redeploy.md, "Re-stamping a database that
ran in-flight claims as 0018") this upgrade is a no-op there.

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-20
"""

from __future__ import annotations

from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels = None
depends_on = None

UPGRADE_STATEMENTS: list[str] = [
    "set local lock_timeout = '10s'",
    """
    create unlogged table if not exists public.msa_in_flight_claims (
        id                        uuid primary key default gen_random_uuid(),
        seq_hash                  text not null
                                  check (seq_hash ~ '^[0-9a-f]{64}$'),
        seq_length                integer,
        db_version                text not null,
        status                    text not null default 'claimed'
                                  check (status in ('claimed', 'running')),
        requester                 text,
        job_id                    text,
        expected_duration_seconds integer,
        started_at                timestamptz not null default now(),
        last_heartbeat_at         timestamptz,
        expires_at                timestamptz not null
    ) with (
        fillfactor = 70,
        autovacuum_vacuum_scale_factor = 0.05,
        autovacuum_analyze_scale_factor = 0.05
    )
    """,
    "create index if not exists msa_in_flight_claims_seq_hash_idx "
    "on public.msa_in_flight_claims (seq_hash)",
    "alter table public.msa_in_flight_claims enable row level security",
    """
    comment on table public.msa_in_flight_claims is
      'Best-effort, informational claims that an alignment is being computed. '
      'UNLOGGED: emptied by crash recovery. id is a secret known only to the '
      'claimant; never expose it, requester or job_id on public routes.'
    """,
    "alter table public.msa_ingestions add column if not exists in_flight_claim_id uuid",
    """
    comment on column public.msa_ingestions.in_flight_claim_id is
      'The msa_in_flight_claims.id this upload request closed (NULL if it '
      'closed none). No FK: the claim row is deleted at close-out.'
    """,
]

DOWNGRADE_STATEMENTS: list[str] = [
    "set local lock_timeout = '10s'",
    "alter table public.msa_ingestions drop column if exists in_flight_claim_id",
    "drop table if exists public.msa_in_flight_claims",
]


def upgrade() -> None:
    for stmt in UPGRADE_STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_STATEMENTS:
        op.execute(stmt)
