"""In-flight alignment claims — best-effort and informational.

A claim says "a job is computing the alignment for this sequence right now".
Query results list the open claims so another client can wait instead of
recomputing. Nothing else in the system depends on a claim being recorded,
found or deleted, and that is enforced HERE rather than left to callers:

ISOLATION CONTRACT
------------------
Every public method except the admin ones (`admin_list`, `admin_delete`,
`prune`) NEVER raises and never leaves the caller's transaction unusable:

* all SQL runs inside its own SAVEPOINT (`session.begin_nested()`), so an
  error rolls back only this module's work;
* a `statement_timeout` (IN_FLIGHT_STATEMENT_TIMEOUT_MS) is set transaction-
  locally inside that savepoint and restored before it is released, so it
  bounds this module's statements (lock waits included) and nothing else. If
  a statement fails, rolling back the savepoint restores the previous value
  on its own;
* any exception is logged, counted in af3cache_in_flight_errors_total{op},
  and turned into the "nothing known" answer (empty dict / None / False).

The query-side lookup additionally has a small in-process circuit breaker:
after a failed lookup, lookups are skipped for LOOKUP_BREAKER_SECONDS. A
persistent fault (table locked or missing) therefore costs one timeout and one
log line per window, not one per public query. Single uvicorn process, so a
module-level timestamp is enough.

`in_flight_enabled = false` short-circuits every method before any SQL.

The claim id is a credential (holding it is what authorises heartbeat,
release and close-out). Messages logged here carry only its first 8
characters, and failures are logged WITHOUT a traceback because SQLAlchemy
renders bound parameters (the id, requester, job_id) into DBAPI error text.
The id is also a URL path segment on heartbeat/release, so HTTP access logs
(uvicorn, Caddy) do contain it; those logs are operator-only.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TypeVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.hashing import normalize_sequence, sequence_hash
from app.core.metrics import (
    record_in_flight,
    record_in_flight_close_age,
    record_in_flight_error,
)
from app.schemas.in_flight import (
    AdminInFlightClaim,
    ClaimRequest,
    ClaimResponse,
    HeartbeatRequest,
    HeartbeatResponse,
    InFlightClaim,
    PruneInFlightResponse,
)
from app.services.settings_service import SettingsService

log = logging.getLogger("af3cache.in_flight")

T = TypeVar("T")

# How long the query-side lookup stays off after it fails once.
LOOKUP_BREAKER_SECONDS = 30.0
# Cap on claims returned per sequence (oldest first: closest to finishing).
# Bounds response size and row processing if a client claims in a loop.
MAX_CLAIMS_PER_SEQUENCE = 20

_lookup_skip_until = 0.0


def reset_lookup_breaker() -> None:
    """Close the lookup circuit breaker (tests; also harmless at runtime)."""
    global _lookup_skip_until
    _lookup_skip_until = 0.0


DISABLED_REASON = "in-flight tracking is disabled"
UNAVAILABLE_REASON = "in-flight tracking is temporarily unavailable"

# The redacted projection: NO id, requester or job_id. Shared by the query-side
# lookup and a claim response's `others`.
_REDACTED_COLS = """
       seq_hash, status, db_version, seq_length, expected_duration_seconds,
       started_at, last_heartbeat_at, expires_at,
       greatest(extract(epoch from now() - started_at), 0)::bigint as age_seconds
"""

# The previous value is read in an OFFSET 0 subquery (an optimisation fence)
# so it is evaluated before set_config() by construction, not by target-list
# evaluation order.
_SET_TIMEOUT_SQL = (
    "select p.prev, set_config('statement_timeout', :ms, true) "
    "from (select current_setting('statement_timeout') as prev offset 0) p"
)
_RESET_TIMEOUT_SQL = "select set_config('statement_timeout', :prev, true)"

_INSERT_SQL = """
insert into public.msa_in_flight_claims
       (seq_hash, seq_length, db_version, requester, job_id,
        expected_duration_seconds, expires_at)
values (:h, :len, :dv, :req, :job, :eta,
        now() + make_interval(hours => :hours))
returning id::text as id, status, started_at, expires_at
"""

_OTHERS_SQL = f"""
select {_REDACTED_COLS}
  from public.msa_in_flight_claims
 where seq_hash = :h and expires_at > now() and id <> cast(:id as uuid)
 order by started_at
 limit :cap
"""

_LOOKUP_SQL = f"""
select {_REDACTED_COLS}
  from (select c.*,
               row_number() over (partition by seq_hash order by started_at) as rn
          from public.msa_in_flight_claims c
         where seq_hash = any(:hashes) and expires_at > now()) c
 where rn <= :cap
 order by started_at
"""

# Touches only un-indexed columns, so it stays a HOT update (see 0021).
_HEARTBEAT_SQL = """
update public.msa_in_flight_claims
   set last_heartbeat_at = now(),
       expires_at = now() + make_interval(mins => :mins),
       status = coalesce(cast(:status as text), status),
       expected_duration_seconds =
           coalesce(cast(:eta as integer), expected_duration_seconds)
 where id = cast(:id as uuid) and expires_at > now()
returning status, expires_at, last_heartbeat_at
"""

_RELEASE_SQL = (
    "delete from public.msa_in_flight_claims where id = cast(:id as uuid)"
)

# seq_hash is part of the predicate so a job cannot close a claim for a
# different sequence by passing the wrong id.
_CLOSE_SQL = """
delete from public.msa_in_flight_claims
 where id = cast(:id as uuid) and seq_hash = :h
returning extract(epoch from now() - started_at)::float8 as age_seconds
"""

# Durable link from the ingestion to the claim it closed. Runs in the same
# savepoint as _CLOSE_SQL, and only when a claim was actually deleted, so the
# ingestion INSERT itself never depends on this feature (or on 0021).
_LINK_INGESTION_SQL = """
update public.msa_ingestions
   set in_flight_claim_id = cast(:id as uuid)
 where id = cast(:ing as uuid)
"""

_ADMIN_LIST_SQL = """
select id::text as id, seq_hash, seq_length, db_version, status, requester,
       job_id, expected_duration_seconds, started_at, last_heartbeat_at,
       expires_at,
       greatest(extract(epoch from now() - started_at), 0)::bigint as age_seconds,
       (expires_at <= now()) as expired
  from public.msa_in_flight_claims
 where (cast(:h as text) is null or seq_hash = :h)
   and (:include_expired or expires_at > now())
 order by started_at
 limit :lim
"""

_COUNT_EXPIRED_SQL = (
    "select count(*) from public.msa_in_flight_claims where expires_at <= now()"
)
_PRUNE_SQL = "delete from public.msa_in_flight_claims where expires_at <= now()"


def parse_claim_id(raw: str | None) -> str | None:
    """Canonical UUID text, or None for anything that is not a UUID. Lenient on
    purpose: a bad id from a job must be ignorable, never an error."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        return str(uuid.UUID(raw.strip()))
    except (ValueError, AttributeError):
        return None


def _short(claim_id: str | None) -> str:
    return (claim_id or "?")[:8]


class InFlightService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        settings_service: SettingsService,
    ):
        self.session = session
        self.settings = settings
        self.settings_service = settings_service

    @property
    def enabled(self) -> bool:
        return bool(self.settings.in_flight_enabled)

    async def _isolated(
        self, op: str, fn: Callable[[], Awaitable[T]], default: T
    ) -> T:
        """Run `fn` under the isolation contract in the module docstring."""
        try:
            async with self.session.begin_nested():
                prev = (
                    await self.session.execute(
                        text(_SET_TIMEOUT_SQL),
                        {"ms": f"{int(self.settings.in_flight_statement_timeout_ms)}ms"},
                    )
                ).scalar_one()
                out = await fn()
                await self.session.execute(text(_RESET_TIMEOUT_SQL), {"prev": prev})
            return out
        except Exception as exc:  # noqa: BLE001 - deliberate: see ISOLATION CONTRACT
            record_in_flight_error(op)
            # No exc_info / str(exc): SQLAlchemy puts bound parameters (claim
            # id, requester, job_id) in DBAPI error text. The driver's own
            # message does not carry them.
            detail = str(getattr(exc, "orig", None) or type(exc).__name__)
            log.warning(
                "in-flight %s failed; continuing without it: %s: %s",
                op, type(exc).__name__, detail.splitlines()[0][:200] if detail else "",
            )
            return default

    # ---- query side ---------------------------------------------------------

    async def lookup(self, hashes: list[str]) -> dict[str, list[InFlightClaim]]:
        """Open (unexpired) claims per seq_hash, redacted. {} on any problem."""
        global _lookup_skip_until
        if not self.enabled or not hashes:
            return {}
        if time.monotonic() < _lookup_skip_until:
            return {}

        async def _do() -> dict[str, list[InFlightClaim]] | None:
            rows = await self.session.execute(
                text(_LOOKUP_SQL),
                {"hashes": list(hashes), "cap": MAX_CLAIMS_PER_SEQUENCE},
            )
            out: dict[str, list[InFlightClaim]] = {}
            for r in rows.mappings():
                d = dict(r)
                out.setdefault(d.pop("seq_hash"), []).append(InFlightClaim(**d))
            return out

        found = await self._isolated("lookup", _do, None)
        if found is None:
            _lookup_skip_until = time.monotonic() + LOOKUP_BREAKER_SECONDS
            log.warning(
                "in-flight lookup disabled for %.0fs after a failure",
                LOOKUP_BREAKER_SECONDS,
            )
            return {}
        return found

    # ---- claimant side ------------------------------------------------------

    async def claim(self, req: ClaimRequest) -> ClaimResponse:
        if req.sequence and req.sequence.strip():
            norm = normalize_sequence(req.sequence)
            seq_hash = sequence_hash(norm, already_normalized=True)
            seq_length: int | None = len(norm)
        else:
            seq_hash = req.seq_hash or ""
            seq_length = req.seq_length

        def _soft(reason: str) -> ClaimResponse:
            return ClaimResponse(
                seq_hash=seq_hash, db_version=req.db_version, reason=reason
            )

        if not self.enabled:
            return _soft(DISABLED_REASON)

        async def _do() -> ClaimResponse:
            eff = await self.settings_service.effective()
            row = (
                await self.session.execute(
                    text(_INSERT_SQL),
                    {
                        "h": seq_hash,
                        "len": seq_length,
                        "dv": req.db_version,
                        "req": req.requester,
                        "job": req.job_id,
                        "eta": req.expected_duration_seconds,
                        "hours": eff.in_flight_max_age_hours,
                    },
                )
            ).one()
            others = [
                InFlightClaim(**{k: v for k, v in dict(r).items() if k != "seq_hash"})
                for r in (
                    await self.session.execute(
                        text(_OTHERS_SQL),
                        {"h": seq_hash, "id": row.id, "cap": MAX_CLAIMS_PER_SEQUENCE},
                    )
                ).mappings()
            ]
            return ClaimResponse(
                in_flight_claim_id=row.id,
                seq_hash=seq_hash,
                db_version=req.db_version,
                status=row.status,
                started_at=row.started_at,
                expires_at=row.expires_at,
                others=others,
            )

        out = await self._isolated("claim", _do, _soft(UNAVAILABLE_REASON))
        if out.in_flight_claim_id:
            record_in_flight("created")
            log.info(
                "in-flight claim=%s seq_hash=%s db_version=%s others=%d",
                _short(out.in_flight_claim_id), seq_hash, req.db_version,
                len(out.others),
            )
        return out

    async def heartbeat(
        self, claim_id: str, body: HeartbeatRequest | None
    ) -> HeartbeatResponse:
        inactive = HeartbeatResponse(active=False)
        cid = parse_claim_id(claim_id)
        if not self.enabled or cid is None:
            return inactive

        async def _do() -> HeartbeatResponse:
            eff = await self.settings_service.effective()
            row = (
                await self.session.execute(
                    text(_HEARTBEAT_SQL),
                    {
                        "id": cid,
                        "mins": eff.in_flight_heartbeat_timeout_minutes,
                        "status": body.status if body else None,
                        "eta": body.expected_duration_seconds if body else None,
                    },
                )
            ).one_or_none()
            if row is None:
                return inactive
            return HeartbeatResponse(
                active=True,
                status=row.status,
                expires_at=row.expires_at,
                last_heartbeat_at=row.last_heartbeat_at,
            )

        out = await self._isolated("heartbeat", _do, inactive)
        if out.active:
            record_in_flight("heartbeat")
        return out

    async def release(self, claim_id: str) -> bool:
        """Delete the caller's own claim. True if a row was removed."""
        cid = parse_claim_id(claim_id)
        if not self.enabled or cid is None:
            return False

        async def _do() -> bool:
            res = await self.session.execute(text(_RELEASE_SQL), {"id": cid})
            return bool(res.rowcount)

        removed = await self._isolated("release", _do, False)
        if removed:
            record_in_flight("released")
            log.info("in-flight claim=%s released", _short(cid))
        return removed

    async def close_for_upload(
        self,
        raw_claim_id: str | None,
        seq_hash: str,
        *,
        why: str,
        ingestion_id: str | None = None,
    ) -> bool:
        """Close the claim a job named on its upload request. True if a claim
        was deleted. An absent, malformed, unknown, expired-and-pruned or
        mismatched id is logged and ignored. When a claim is deleted and
        `ingestion_id` is given, the id is recorded on that msa_ingestions row
        in the same savepoint."""
        if not raw_claim_id or not self.enabled:
            return False
        cid = parse_claim_id(raw_claim_id)
        if cid is None:
            log.warning("in-flight close (%s): ignoring malformed claim id", why)
            return False

        async def _do() -> float | None:
            age = (
                await self.session.execute(
                    text(_CLOSE_SQL), {"id": cid, "h": seq_hash}
                )
            ).scalar_one_or_none()
            if age is not None and ingestion_id is not None:
                await self.session.execute(
                    text(_LINK_INGESTION_SQL), {"id": cid, "ing": ingestion_id}
                )
            return age

        age = await self._isolated("close", _do, None)
        if age is None:
            log.info(
                "in-flight close (%s): claim=%s not open for seq_hash=%s; ignored",
                why, _short(cid), seq_hash,
            )
            return False
        record_in_flight("closed")
        record_in_flight_close_age(age)
        log.info(
            "in-flight claim=%s closed (%s) seq_hash=%s age=%ds",
            _short(cid), why, seq_hash, int(age),
        )
        return True

    # ---- admin side (honest errors; not on any job or query path) -----------

    async def admin_list(
        self, *, seq_hash: str | None, include_expired: bool, limit: int
    ) -> list[AdminInFlightClaim]:
        rows = await self.session.execute(
            text(_ADMIN_LIST_SQL),
            {"h": seq_hash, "include_expired": include_expired, "lim": limit},
        )
        return [AdminInFlightClaim(**dict(r)) for r in rows.mappings()]

    async def admin_delete(self, claim_id: str) -> bool:
        cid = parse_claim_id(claim_id)
        if cid is None:
            return False
        res = await self.session.execute(text(_RELEASE_SQL), {"id": cid})
        if res.rowcount:
            record_in_flight("released")
            log.info("in-flight claim=%s deleted by admin", _short(cid))
        return bool(res.rowcount)

    async def prune(self, *, dry_run: bool = False) -> PruneInFlightResponse:
        """Delete claims past expires_at. They are already hidden from every
        read; this only reclaims the rows."""
        if dry_run:
            n = (await self.session.execute(text(_COUNT_EXPIRED_SQL))).scalar_one()
            return PruneInFlightResponse(dry_run=True, expired=int(n), deleted=0)
        res = await self.session.execute(text(_PRUNE_SQL))
        n = int(res.rowcount or 0)
        if n:
            record_in_flight("pruned", n)
            log.info("in-flight prune: deleted %d expired claim(s)", n)
        return PruneInFlightResponse(dry_run=False, expired=n, deleted=n)
