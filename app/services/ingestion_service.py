"""Ingestion lifecycle state machine.

request_upload: declared-size guard BEFORE token issuance; idempotent per
in-flight (seq_hash, source); token bound to the row by app-generated
token_ref. accept_upload is what the job callback hits: it parks the row in
'uploaded' and answers at once; complete_upload is the synchronous
verify+publish pipeline that BackgroundVerifier (right after the callback)
and the abandoned-ingestion sweeper (retry) both run.
"""

from __future__ import annotations

import hashlib
import logging
import random
import re
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    AlreadyCached,
    IngestionNotFound,
    PrivateRequiresIdentity,
    PrivateUploadsUnavailable,
    SourceNotEnabled,
    TokenIssuanceError,
    UploadTooLarge,
)
from app.core.hashing import normalize_sequence, sequence_hash
from app.core.metrics import record_token_issue
from app.core.namespaces import NamespaceRegistry
from app.schemas.ingestion import (
    DEFAULT_SOURCE,
    PENDING_VERIFICATION_STATUS,
    UploadCompleteResponse,
    UploadRequest,
    UploadRequestResponse,
)
from app.services.a3m_validator import A3mInvalid, A3mValidator
from app.services.classifier import PENDING_CLASSIFICATION, Classifier
from app.services.entry_access import (
    NO_VIEWER,
    PRIVATE,
    PUBLIC,
    Viewer,
    may_act_on_ingestion,
    may_read_ingestion,
    owner_sql,
    public_sql,
    readable_sql,
)
from app.services.in_flight_service import InFlightService
from app.services.namespace_capacity import NamespaceCapacityGate
from app.services.osdf_client import ObjectTooLarge, OsdfClient
from app.services.sequence_service import SequenceService
from app.services.settings_service import SettingsService
from app.services.token_issuer import TokenIssuer

log = logging.getLogger("af3cache.ingestion")

_SLUG_RE = re.compile(r"[^a-z0-9]+")

# Once per process: "you have several namespaces but the template still
# hardcodes one" is a config mistake that startup cannot see (the template is
# DB-overridable), so it is flagged the first time an upload hits it.
_warned_hardcoded_template = False


# msa_cache_entries has one unique index per visibility (migration 0019), so
# the upsert names the one that applies.
_ENTRY_CONFLICT_TARGET = {
    PUBLIC: "(sequence_id, source, db_version) where visibility = 'public'",
    PRIVATE: (
        "(sequence_id, source, db_version, owner_issuer, owner_sub) "
        "where visibility = 'private'"
    ),
}

_PUBLISH_ENTRY_SQL = """
    insert into public.msa_cache_entries
      (sequence_id, source, db_version, osdf_uri,
       a3m_size_bytes, a3m_sha256, n_sequences,
       species, query_name,
       visibility, owner_issuer, owner_sub,
       status, last_accessed_at)
    values (:sid, :src, :dv, :uri, :sz, :sha, :n,
            :species, :qname,
            :vis, :oiss, :osub,
            'active', now())
    on conflict {target} do update
      set osdf_uri = excluded.osdf_uri,
          a3m_size_bytes = excluded.a3m_size_bytes,
          a3m_sha256 = excluded.a3m_sha256,
          n_sequences = excluded.n_sequences,
          species = excluded.species,
          query_name = excluded.query_name,
          owner_issuer = excluded.owner_issuer,
          owner_sub = excluded.owner_sub,
          status = 'active',
          stale_since = null,
          last_accessed_at = now(),
          updated_at = now()
    returning id
"""

# The columns the verify+publish pipeline reads from an ingestion row.
_INGESTION_COLUMNS = """
    status, seq_hash, source, db_version, molecule_type,
    osdf_uri, declared_sha256, declared_size_bytes,
    requested_sequence, reject_reason,
    visibility, owner_issuer, owner_sub
"""


def _inflight_scope(visibility: str, owner: Viewer) -> tuple[str, dict[str, str]]:
    """Which in-flight rows (alias `i`) a new request may reuse: public
    requests share public rows; a private request only ever joins the same
    owner's private row (mirrors the two in-flight unique indexes)."""
    if visibility == PRIVATE:
        owned, binds = owner_sql("i", owner, prefix="own")
        return f"i.visibility = 'private' and {owned}", binds
    return "i.visibility = 'public'", {}


def source_slug(source: str) -> str:
    return _SLUG_RE.sub("-", source.lower()).strip("-")


@dataclass(frozen=True)
class _Resolved:
    seq_hash: str
    seq_length: int


@dataclass(frozen=True)
class PublishOverrides:
    """Caller-supplied metadata that overrides what the classifier / a3m would
    produce at publish (used by admin_ingest). None = fall back to computed."""

    species: str | None = None
    query_name: str | None = None
    n_sequences: int | None = None


class IngestionService:
    def __init__(
        self,
        session: AsyncSession,
        token_issuer: TokenIssuer,
        settings_service: SettingsService,
        osdf_client: OsdfClient,
        a3m_validator: A3mValidator,
        sequence_service: SequenceService,
        classifier: Classifier,
        namespaces: NamespaceRegistry,
        capacity: NamespaceCapacityGate,
        in_flight: InFlightService | None = None,
    ):
        self.session = session
        self.tokens = token_issuer
        self.settings_service = settings_service
        self.osdf = osdf_client
        self.a3m = a3m_validator
        self.sequences = sequence_service
        self.classifier = classifier
        self.namespaces = namespaces
        self.capacity = capacity
        # Best-effort in-flight claim close-out on request_upload. None for
        # the background-verify / sweeper copies (with_session), which never
        # handle an upload request.
        self.in_flight = in_flight

    def with_session(self, session: AsyncSession) -> IngestionService:
        """Same process-wide collaborators (token issuer, OSDF client, a3m
        validator, classifier, registry, capacity gate) bound to a different
        session. BackgroundVerifier uses this to run the verify pipeline on its
        own session after the request session is gone, while still honouring
        whatever the request resolved for the shared deps (tests override the
        OSDF client / classifier through dependency_overrides, and those
        overrides must reach the background task too)."""
        return IngestionService(
            session,
            self.tokens,
            SettingsService(session, self.settings_service.settings),
            self.osdf,
            self.a3m,
            SequenceService(session),
            self.classifier,
            self.namespaces,
            self.capacity,
        )

    async def _pick_namespace(self, template: str, *, refuse_when_full: bool) -> str:
        """Namespace for a NEW object: uniform random over the registry's
        enabled entries that still have capacity headroom.

        Empty candidates: enabled-but-all-full -> 507 namespace_full when
        `refuse_when_full` (job uploads), else fall back to any enabled entry
        with a warning (admin ingest: the object may already be on the origin,
        and refusing would desync DB and store). No enabled entries at all ->
        503 not_configured if the template needs {namespace}, else "" (the
        template hardcodes the store, as the single-namespace default does).
        """
        global _warned_hardcoded_template
        enabled = self.namespaces.enabled_namespaces()
        if not enabled:
            if "{namespace}" in template:
                record_token_issue("not_configured")
                raise TokenIssuanceError(
                    "osdf_namespace_template needs {namespace} but no enabled "
                    "OSDF namespace is configured (PELICAN_NAMESPACES_FILE)"
                )
            return ""
        if len(enabled) > 1 and "{namespace}" not in template and not _warned_hardcoded_template:
            _warned_hardcoded_template = True
            log.warning(
                "%d namespaces are enabled but osdf_namespace_template %r has no "
                "{namespace}; every upload lands in the hardcoded store",
                len(enabled), template,
            )
        accepting = await self.capacity.accepting(self.session)
        candidates = [ns for ns in enabled if ns in accepting]
        if candidates:
            return random.choice(candidates)
        if refuse_when_full:
            raise self.capacity.refuse_all(await self.capacity.snapshot(self.session))
        log.warning(
            "every enabled namespace is within its headroom; admin ingest "
            "proceeding into %s anyway", enabled,
        )
        return random.choice(enabled)

    @staticmethod
    def _resolve(req: UploadRequest) -> _Resolved:
        if req.sequence:
            norm = normalize_sequence(req.sequence)
            return _Resolved(sequence_hash(norm, already_normalized=True), len(norm))
        return _Resolved(req.seq_hash or "", req.seq_length or 0)

    async def request_upload(
        self,
        req: UploadRequest,
        *,
        verified_requester: str | None = None,
        publish_source: str | None = None,
        owner: Viewer = NO_VIEWER,
    ) -> UploadRequestResponse:
        """Issue a write token for a community upload.

        `verified_requester` / `publish_source` come from the API layer's
        authenticated caller, never from the request body. When
        `verified_requester` is given it replaces the self-declared
        `req.requester` everywhere (token subject, msa_ingestions.requester).
        `publish_source` is stored on a NEW ingestion row as
        msa_ingestions.publish_source; the publish-time trigger (migration
        0018) publishes the entry under that source if it exists and is
        enabled. None = publish under the requested (community) source.

        `owner` is the caller's verified identity (NO_VIEWER for key callers).
        It is recorded on a NEW ingestion row whatever the visibility, and
        copied to the entry at publish. `req.visibility` defaults to public;
        private needs an owner. Everything that could tell this caller about
        another user's private upload (the "already cached" answer, the reuse
        of an in-flight row) is scoped to what the caller may read.
        """
        eff = await self.settings_service.effective()
        private = req.visibility == PRIVATE
        if private and not owner.identified:
            raise PrivateRequiresIdentity(
                "visibility 'private' needs a signed-in user: a private entry "
                "is readable by its owner only, and this credential carries "
                "no user identity"
            )
        if private and "{ingestion_id}" not in eff.osdf_namespace_template:
            # A name derived from the sequence could be guessed by anyone who
            # knows the sequence, and would collide with a public twin.
            raise PrivateUploadsUnavailable(
                "private uploads are unavailable: osdf_namespace_template has "
                "no {ingestion_id}"
            )

        # (1) refuse to even mint a write token for an oversize object
        if req.declared_size_bytes > eff.max_upload_size_bytes:
            raise UploadTooLarge(
                f"declared_size_bytes {req.declared_size_bytes} exceeds limit "
                f"{eff.max_upload_size_bytes}"
            )

        # (2) jobs may only contribute to the community source, and only while
        # that source is enabled (admin pauses community uploads by toggling
        # msa_sources.enabled). Curated sets are admin-ingested out-of-band.
        if req.source != DEFAULT_SOURCE:
            raise SourceNotEnabled(
                f"jobs may only contribute to {DEFAULT_SOURCE!r}"
            )
        if not await self.settings_service.source_enabled(req.source):
            raise SourceNotEnabled(f"source {req.source!r} is not enabled")

        r = self._resolve(req)
        if verified_requester is not None:
            requester: str | None = verified_requester
            if req.requester and req.requester != verified_requester:
                log.info(
                    "upload-request body requester %r ignored; using verified "
                    "identity %r",
                    req.requester, verified_requester,
                )
        else:
            requester = req.requester
        subject = requester or "af3-cache-job"

        # (3) reject-unless-stale: a LIVE (active, non-idle) entry for this exact
        # (seq_hash, source, db_version) means "already cached" — tell the job to
        # use it instead of recomputing. A stale/idle entry is replaceable.
        # Only entries THIS caller may read count: someone else's private
        # entry must not change the answer (it would confirm the entry exists
        # and hand out its osdf_uri). The caller's own private entry does
        # count, public first if both exist.
        readable, viewer_binds = readable_sql("e", owner)
        live = (
            await self.session.execute(
                text(
                    f"""
                    select e.osdf_uri, e.visibility, e.entry_id::text as entry_id
                    from public.msa_cache_entries e
                    join public.msa_sequences sq on sq.id = e.sequence_id
                    join public.msa_sources s on s.name = e.source
                    where sq.seq_hash = :h and e.source = :src
                      and e.db_version = :dv and e.status = 'active'
                      and (s.idle_ttl_days is null
                           or e.last_accessed_at
                              > now() - make_interval(days => s.idle_ttl_days))
                      and {readable}
                    order by (e.visibility = 'public') desc
                    limit 1
                    """
                ),
                {"h": r.seq_hash, "src": req.source, "dv": req.db_version,
                 **viewer_binds},
            )
        ).one_or_none()
        if live is not None:
            # The alignment the job claimed is already available, so its
            # in-flight claim is moot. Committed here because the raise below
            # rolls the request transaction back; best-effort like every
            # in-flight step -- the 409 goes out regardless.
            if self.in_flight is not None and req.in_flight_claim_id:
                try:
                    if await self.in_flight.close_for_upload(
                        req.in_flight_claim_id, r.seq_hash, why="already_cached"
                    ):
                        await self.session.commit()
                except Exception:  # noqa: BLE001 - must not mask AlreadyCached
                    log.warning(
                        "in-flight close on already-cached failed", exc_info=True
                    )
            raise AlreadyCached(
                f"{req.source} a3m for this sequence (db_version="
                f"{req.db_version}) is already cached",
                extra={
                    "osdf_uri": live.osdf_uri,
                    "source": req.source,
                    "db_version": req.db_version,
                    "visibility": live.visibility,
                    "entry_id": live.entry_id,
                },
            )

        scope, scope_binds = _inflight_scope(req.visibility, owner)
        inflight_sql = f"""
            select i.id, i.osdf_uri from public.msa_ingestions i
            where i.seq_hash = :h and i.source = :s and i.db_version = :dv
              and i.status in ('pending','uploaded')
              and {scope}
        """
        inflight_params = {
            "h": r.seq_hash, "s": req.source, "dv": req.db_version, **scope_binds,
        }
        existing = (
            await self.session.execute(text(inflight_sql), inflight_params)
        ).one_or_none()

        if existing is not None:
            # reuse the in-flight row's already-chosen store/object
            ingestion_id = str(existing.id)
            uri = existing.osdf_uri
        else:
            ingestion_id = str(uuid.uuid4())
            # load-balance: pick one store at random among the enabled
            # namespaces with capacity headroom (independent geo-distributed
            # namespaces — no sharding/replication, just spread the writes)
            namespace = await self._pick_namespace(
                eff.osdf_namespace_template, refuse_when_full=True
            )
            uri = eff.osdf_namespace_template.format(
                namespace=namespace,
                seq_hash=r.seq_hash,
                source_slug=source_slug(req.source),
                ingestion_id=ingestion_id,
            )
            # The capacity gate keys on the namespace the URI actually resolves
            # to, so a hardcoded template is gated exactly like a {namespace}
            # pick. Re-requests (the `existing` branch above) skip this: their
            # declared bytes are already counted.
            hit = self.namespaces.resolve(uri)
            if hit is not None:
                await self.capacity.check(self.session, hit[0])

        object_namespace = uri.rsplit("/", 1)[0]
        issued = await self.tokens.issue(
            subject=subject, object_uri=uri, ttl_seconds=eff.token_ttl_seconds
        )

        if existing is not None:
            # idempotent re-request: refresh the token on the existing row.
            # Like `requester`, `publish_source` is NOT overwritten: the row
            # keeps what the caller that created it was entitled to.
            await self.session.execute(
                text(
                    """
                    update public.msa_ingestions
                       set token_ref = :ref, token_claim_jti = :jti,
                           token_expires_at = :exp, updated_at = now()
                     where id = :id
                    """
                ),
                {
                    "ref": issued.token_ref,
                    "jti": issued.claim_jti,
                    "exp": issued.expires_at,
                    "id": ingestion_id,
                },
            )
        else:
            try:
                async with self.session.begin_nested():
                    await self.session.execute(
                        text(
                            """
                            insert into public.msa_ingestions
                              (id, status, seq_hash, seq_length, molecule_type,
                               source, db_version, requested_sequence,
                               declared_size_bytes, declared_sha256, osdf_uri,
                               namespace,
                               token_ref, token_claim_jti, token_expires_at,
                               requester, publish_source,
                               visibility, owner_issuer, owner_sub)
                            values
                              (:id, 'pending', :h, :len, :mt, :src, :dv, :rseq,
                               :sz, :sha, :uri, :ns, :ref, :jti, :exp, :req,
                               :pub, :vis, :oiss, :osub)
                            """
                        ),
                        {
                            "id": ingestion_id,
                            "ns": self._namespace_of(uri),
                            "h": r.seq_hash,
                            "len": r.seq_length,
                            "mt": req.molecule_type,
                            "src": req.source,
                            "dv": req.db_version,
                            "rseq": (
                                normalize_sequence(req.sequence)
                                if req.sequence
                                else None
                            ),
                            "sz": req.declared_size_bytes,
                            "sha": req.declared_sha256,
                            "uri": uri,
                            "ref": issued.token_ref,
                            "jti": issued.claim_jti,
                            "exp": issued.expires_at,
                            "req": requester,
                            "pub": publish_source,
                            "vis": req.visibility,
                            "oiss": owner.issuer if owner.identified else None,
                            "osub": owner.sub if owner.identified else None,
                        },
                    )
            except IntegrityError:
                # lost a concurrent race for the same (seq_hash, source,
                # db_version) in-flight: adopt the winner's row + object
                # (its requester, owner and publish_source stay the winner's).
                # Same scope as above, so a private request can only have
                # lost to the same owner's own concurrent request.
                won = (
                    await self.session.execute(text(inflight_sql), inflight_params)
                ).one()
                ingestion_id = str(won.id)
                uri = won.osdf_uri
                issued = await self.tokens.issue(
                    subject=subject,
                    object_uri=uri,
                    ttl_seconds=eff.token_ttl_seconds,
                )
                object_namespace = uri.rsplit("/", 1)[0]
                await self.session.execute(
                    text(
                        """
                        update public.msa_ingestions
                           set token_ref = :ref, token_claim_jti = :jti,
                               token_expires_at = :exp, updated_at = now()
                         where id = :id
                        """
                    ),
                    {
                        "ref": issued.token_ref,
                        "jti": issued.claim_jti,
                        "exp": issued.expires_at,
                        "id": ingestion_id,
                    },
                )

        # Close the job's in-flight claim now that its upload is registered,
        # and record the claim id on the ingestion row. Savepoint-isolated and
        # never raises (InFlightService contract); the INSERT above
        # deliberately knows nothing about in-flight claims.
        if self.in_flight is not None and req.in_flight_claim_id:
            await self.in_flight.close_for_upload(
                req.in_flight_claim_id,
                r.seq_hash,
                why="upload_request",
                ingestion_id=ingestion_id,
            )

        log.info(
            "upload-request ingestion=%s seq_hash=%s source=%s db_version=%s "
            "token_ref=%s",
            ingestion_id, r.seq_hash, req.source, req.db_version,
            issued.token_ref,
        )
        return UploadRequestResponse(
            ingestion_id=ingestion_id,
            osdf_uri=uri,
            osdf_namespace=object_namespace,
            write_token=issued.token,
            expires_at=issued.expires_at,
            ttl_seconds=eff.token_ttl_seconds,
            max_upload_size_bytes=eff.max_upload_size_bytes,
            visibility=req.visibility,
        )

    @staticmethod
    def _query_sequence(a3m_text: str) -> str:
        """The a3m's first record is the query; its plain residues = the
        sequence. Drop gaps ('-', '.'), uppercase (insertions are lowercase)."""
        first: list[str] = []
        seen_header = False
        for ln in a3m_text.splitlines():
            if ln.startswith(">"):
                if seen_header:
                    break
                seen_header = True
            elif seen_header and ln.strip():
                first.append(ln.strip())
        joined = "".join(first)
        return "".join(c for c in joined if c.isalpha()).upper()

    async def _reject(
        self, ingestion_id: str, reason: str, *, size: int | None = None,
        sha: str | None = None,
    ) -> UploadCompleteResponse:
        await self.session.execute(
            text(
                """
                update public.msa_ingestions
                   set status = 'rejected', reject_reason = :r,
                       observed_size_bytes = coalesce(:sz, observed_size_bytes),
                       observed_sha256 = coalesce(:sha, observed_sha256),
                       updated_at = now()
                 where id = :id
                """
            ),
            {"r": reason, "sz": size, "sha": sha, "id": ingestion_id},
        )
        log.warning("upload-complete ingestion=%s REJECTED reason=%s", ingestion_id, reason)
        return UploadCompleteResponse(
            ingestion_id=ingestion_id, status="rejected", reject_reason=reason
        )

    async def reject_ingestion(
        self, ingestion_id: str, reason: str
    ) -> UploadCompleteResponse:
        """Public entry to the reject path for callers outside the verify
        pipeline (the abandoned-ingestion sweeper's expiry). Same effect as a
        pipeline rejection: status 'rejected' + reason; the OSDF object and
        cache_entry_id are left alone."""
        return await self._reject(ingestion_id, reason)

    async def _resolve_classification(
        self, sequence: str, overrides: PublishOverrides | None
    ) -> tuple[str, str]:
        """species, query_name.

        Routes/callers split into two shapes:

        - Job upload (/v1/uploads/{id}/complete) passes `overrides=None`: we
          short-circuit to ('Pending Classification', 'Pending Classification')
          and DO NOT invoke the classifier. Diamond is off the critical path;
          an external BLAST pipeline backfills rows carrying this sentinel via
          POST /v1/admin/reclassify. (The /maintenance/reclassify sweep only
          picks up 'Unclassified' rows, not this sentinel.)
        - Admin ingest (/v1/admin/ingest) passes a PublishOverrides instance.
          If both species + query_name are provided the classifier is skipped;
          otherwise it runs to fill the gaps (unchanged behavior).
        """
        if overrides is None:
            return PENDING_CLASSIFICATION, PENDING_CLASSIFICATION
        if overrides.species is not None and overrides.query_name is not None:
            return overrides.species, overrides.query_name
        cls = await self.classifier.classify(sequence)
        return (
            overrides.species if overrides.species is not None else cls.species,
            overrides.query_name if overrides.query_name is not None else cls.query_name,
        )

    async def _publish_entry(
        self, row, seq_id: int, *, size: int | None, sha: str | None,
        n_sequences: int | None, species: str, query_name: str,
    ) -> int:
        """Upsert the cache entry for a verified ingestion `row`; returns its
        id. Visibility and owner are copied from the ingestion. The upsert
        replaces a stale entry in the SAME scope only: a public publish never
        touches a private entry and vice versa (one unique index each)."""
        return (
            await self.session.execute(
                text(
                    _PUBLISH_ENTRY_SQL.format(
                        target=_ENTRY_CONFLICT_TARGET[row.visibility]
                    )
                ),
                {
                    "sid": seq_id,
                    "src": row.source,
                    "dv": row.db_version,
                    "uri": row.osdf_uri,
                    "sz": size,
                    "sha": sha,
                    "n": n_sequences,
                    "species": species,
                    "qname": query_name,
                    "vis": row.visibility,
                    "oiss": row.owner_issuer,
                    "osub": row.owner_sub,
                },
            )
        ).scalar_one()

    async def _simulate_complete(
        self, ingestion_id: str, row, overrides: PublishOverrides | None = None
    ) -> UploadCompleteResponse:
        """Simulation: don't fetch/verify — log the command we WOULD run and
        publish trusting the job's declared sha/size. Needs the requested
        sequence text (present when the request supplied `sequence`)."""
        log.info(
            "SIMULATE upload-complete ingestion=%s — would run: "
            "pelican object get %s -",
            ingestion_id, row.osdf_uri,
        )
        if not row.requested_sequence:
            log.warning(
                "SIMULATE ingestion=%s left 'uploaded': cannot publish without "
                "the sequence text (seq_hash-only request)",
                ingestion_id,
            )
            return UploadCompleteResponse(
                ingestion_id=ingestion_id,
                status="uploaded",
                reject_reason="simulated: awaiting OSDF (no sequence text)",
            )

        species, query_name = await self._resolve_classification(
            row.requested_sequence, overrides
        )
        n_seq = overrides.n_sequences if overrides else None

        seq_id = await self.sequences.get_or_create_sequence_id(
            row.requested_sequence, molecule_type=row.molecule_type
        )
        cache_entry_id = await self._publish_entry(
            row, seq_id,
            size=row.declared_size_bytes, sha=row.declared_sha256,
            n_sequences=n_seq, species=species, query_name=query_name,
        )
        await self.session.execute(
            text(
                """
                update public.msa_ingestions
                   set status = 'available',
                       observed_size_bytes = declared_size_bytes,
                       observed_sha256 = declared_sha256,
                       cache_entry_id = :ceid, reject_reason = null,
                       updated_at = now()
                 where id = :id
                """
            ),
            {"ceid": cache_entry_id, "id": ingestion_id},
        )
        log.warning(
            "SIMULATE ingestion=%s PUBLISHED unverified (declared sha/size "
            "trusted; real OSDF verification deferred) source=%s cache_entry=%s",
            ingestion_id, row.source, cache_entry_id,
        )
        return UploadCompleteResponse(
            ingestion_id=ingestion_id, status="available", osdf_uri=row.osdf_uri
        )

    async def _load_for_complete(
        self, ingestion_id: str, *, viewer: Viewer | None = None,
        admin: bool = False,
    ):
        """The row a completion callback acts on, or the terminal response if
        there is nothing left to do. Shared by accept_upload and complete_upload
        so the 404 / idempotency rules cannot drift between them.

        Returns (row, terminal): exactly one is non-None. Callbacks are
        at-least-once, so 'available' / 'rejected' rows answer with their
        stored verdict and are never re-verified.

        `viewer` is the external caller (None = the background verifier or
        the sweeper, which act on every row). A caller who may not act on the
        row gets the same 404 as for an id that does not exist."""
        row = (
            await self.session.execute(
                text(
                    f"select {_INGESTION_COLUMNS} "
                    "from public.msa_ingestions where id = :id"
                ),
                {"id": ingestion_id},
            )
        ).one_or_none()
        if row is None or (
            viewer is not None
            and not may_act_on_ingestion(row, viewer, admin=admin)
        ):
            raise IngestionNotFound(f"no ingestion {ingestion_id}")
        if row.status in ("available", "rejected"):
            return None, UploadCompleteResponse(
                ingestion_id=ingestion_id,
                status=row.status,
                reject_reason=row.reject_reason,
                osdf_uri=row.osdf_uri if row.status == "available" else None,
            )
        return row, None

    async def upload_status(
        self, ingestion_id: str, *, viewer: Viewer, admin: bool = False,
        key_caller: bool = False,
    ) -> UploadCompleteResponse:
        """Where an upload stands, in the shape of the completion verdict,
        WITHOUT changing anything: no status flip, no verification started.

        Only the uploader and admins (entry_access.may_read_ingestion);
        anyone else gets the same 404 as for an id that does not exist."""
        row = (
            await self.session.execute(
                text(
                    f"select {_INGESTION_COLUMNS} "
                    "from public.msa_ingestions where id = :id"
                ),
                {"id": ingestion_id},
            )
        ).one_or_none()
        if row is None or not may_read_ingestion(
            row, viewer, admin=admin, key_caller=key_caller
        ):
            raise IngestionNotFound(f"no ingestion {ingestion_id}")
        status = row.status.value if hasattr(row.status, "value") else str(row.status)
        return UploadCompleteResponse(
            ingestion_id=ingestion_id,
            # the wording the completion callback uses while verification runs
            status=PENDING_VERIFICATION_STATUS if status == "uploaded" else status,
            reject_reason=row.reject_reason,
            osdf_uri=None if status == "rejected" else row.osdf_uri,
        )

    async def _mark_uploaded(self, ingestion_id: str) -> None:
        await self.session.execute(
            text(
                "update public.msa_ingestions set status='uploaded', "
                "updated_at=now() where id=:id"
            ),
            {"id": ingestion_id},
        )

    async def accept_upload(
        self, ingestion_id: str, requester: str | None = None,
        *, viewer: Viewer = NO_VIEWER, admin: bool = False,
    ) -> UploadCompleteResponse:
        """The job callback: record that the object is on the origin and answer
        immediately. Verification (fetch, sha/size/format/seq-hash checks,
        publish) is NOT done here — the route hands the id to
        BackgroundVerifier, which runs complete_upload on its own session.

        The 'uploaded' flip is committed HERE, before the caller spawns the
        task: the background session must see the row (and must not queue on
        this request's row lock), and a failure after the spawn must not roll
        the row back to 'pending' while a verify is already running.

        Terminal rows short-circuit with their stored verdict — a job that
        re-POSTs after verification finished gets 'available' / 'rejected',
        which is the only "poll" the API offers.

        A private ingestion answers its owner (`viewer`) and admins only;
        anyone else gets ingestion_not_found, as for an unknown id."""
        row, terminal = await self._load_for_complete(
            ingestion_id, viewer=viewer, admin=admin
        )
        if terminal is not None:
            return terminal

        await self._mark_uploaded(ingestion_id)
        await self.session.commit()
        log.info(
            "upload-complete ingestion=%s ACCEPTED requester=%s status_before=%s",
            ingestion_id, requester, row.status,
        )
        return UploadCompleteResponse(
            ingestion_id=ingestion_id,
            status=PENDING_VERIFICATION_STATUS,
            osdf_uri=row.osdf_uri,
        )

    async def complete_upload(
        self, ingestion_id: str, requester: str | None = None
    ) -> UploadCompleteResponse:
        """Synchronous verify+publish: returns the final verdict. Run by
        BackgroundVerifier right after a callback and by the abandoned-
        ingestion sweeper as the retry path. The route itself uses
        accept_upload. Idempotent on terminal rows."""
        row, terminal = await self._load_for_complete(ingestion_id)
        if terminal is not None:
            return terminal

        await self._mark_uploaded(ingestion_id)
        return await self._verify_and_publish(ingestion_id, row)

    async def _verify_and_publish(
        self, ingestion_id: str, row,
        overrides: PublishOverrides | None = None,
        *, skip_verify: bool = False,
    ) -> UploadCompleteResponse:
        """Shared verification + publish path.

        Used by both `complete_upload` (job callback) and `admin_ingest` (bulk
        seed of pre-existing objects). Respects simulate mode (dryrun OSDF),
        otherwise fetches the object, verifies sha/size/format + that the a3m's
        query hashes to the declared seq_hash, then publishes a cache entry.
        `overrides` lets admin_ingest supply species/query_name/n_sequences
        directly (overriding classifier / a3m-derived values). `skip_verify`
        (admin-only) takes the trust-declared path without fetching even when the
        OSDF client is real — for the POST-before-upload bulk pipeline.
        """
        if self.osdf.is_simulated or skip_verify:
            return await self._simulate_complete(ingestion_id, row, overrides)

        eff = await self.settings_service.effective()

        # Release the DB connection across the slow `pelican object get`
        # subprocess (which can take tens of seconds with ?directread). The
        # session re-acquires from the pool on the next execute (post-fetch
        # writes), so the pool isn't starved by concurrent in-flight verifies.
        # NOTE: for admin_ingest this commits the pending ingestion-row INSERT;
        # if the fetch then raises OsdfUnavailable the row persists as
        # 'uploaded'. The bulk pipeline normally passes skip_verify=True and
        # doesn't take this path.
        await self.session.commit()

        # fetch (OsdfUnavailable propagates -> 503 retryable, row stays 'uploaded')
        try:
            obj = await self.osdf.fetch(
                row.osdf_uri, max_bytes=eff.max_upload_size_bytes
            )
        except ObjectTooLarge:
            return await self._reject(ingestion_id, "oversize")

        observed_sha = hashlib.sha256(obj.data).hexdigest()

        # ordered checks: size -> file hash -> a3m format -> semantic seq match
        if obj.size > eff.max_upload_size_bytes:
            return await self._reject(
                ingestion_id, "oversize", size=obj.size, sha=observed_sha
            )
        if observed_sha != row.declared_sha256:
            return await self._reject(
                ingestion_id, "sha256_mismatch", size=obj.size, sha=observed_sha
            )
        try:
            info = self.a3m.validate(obj.data)
        except A3mInvalid as e:
            return await self._reject(
                ingestion_id, e.reason, size=obj.size, sha=observed_sha
            )

        query_seq = self._query_sequence(obj.data.decode("utf-8"))
        if sequence_hash(query_seq) != row.seq_hash:
            return await self._reject(
                ingestion_id, "seq_hash_mismatch", size=obj.size, sha=observed_sha
            )

        # Metadata enrichment: caller overrides win; classifier fills gaps
        # (best-effort -> 'Unclassified'). n_sequences from override else a3m.
        species, query_name = await self._resolve_classification(
            query_seq, overrides
        )
        n_seq = (
            overrides.n_sequences
            if overrides and overrides.n_sequences is not None
            else info.n_sequences
        )

        # success: publish in one transaction
        seq_id = await self.sequences.get_or_create_sequence_id(
            query_seq, molecule_type=row.molecule_type
        )
        cache_entry_id = await self._publish_entry(
            row, seq_id,
            size=obj.size, sha=observed_sha,
            n_sequences=n_seq, species=species, query_name=query_name,
        )

        await self.session.execute(
            text(
                """
                update public.msa_ingestions
                   set status = 'available', observed_size_bytes = :sz,
                       observed_sha256 = :sha, observed_n_sequences = :n,
                       cache_entry_id = :ceid, reject_reason = null,
                       updated_at = now()
                 where id = :id
                """
            ),
            {
                "sz": obj.size,
                "sha": observed_sha,
                "n": info.n_sequences,
                "ceid": cache_entry_id,
                "id": ingestion_id,
            },
        )
        log.info(
            "verify+publish ingestion=%s AVAILABLE source=%s cache_entry=%s",
            ingestion_id, row.source, cache_entry_id,
        )
        return UploadCompleteResponse(
            ingestion_id=ingestion_id, status="available", osdf_uri=row.osdf_uri
        )

    def _namespace_of(self, osdf_uri: str) -> str | None:
        """Registry namespace the URI lives in (what the token issuer will
        derive too), for the msa_ingestions.namespace column. None when the
        URI matches no configured namespace (legacy / unregistered stores)."""
        hit = self.namespaces.resolve(osdf_uri)
        return hit[0] if hit is not None else None

    async def _mint_osdf_uri(self, template: str, ingestion_id: str,
                             seq_hash: str, source: str) -> str:
        """Render osdf_namespace_template for a new ingestion row — the same
        id-derived path the job upload path produces (see request_upload).
        Prefers namespaces with headroom but never refuses: admin ingest
        describes an object that may already sit on the origin."""
        namespace = await self._pick_namespace(template, refuse_when_full=False)
        return template.format(
            namespace=namespace,
            seq_hash=seq_hash,
            source_slug=source_slug(source),
            ingestion_id=ingestion_id,
        )

    async def admin_ingest(self, req) -> UploadCompleteResponse:
        """Admin-only: bulk-seed an ingestion for an a3m the caller has (or is
        about to put) on the origin. Bypasses the community-only upload gate
        (admin asserts the source). If req.osdf_uri is given it is used
        verbatim; otherwise the URI is minted from osdf_namespace_template
        against the new row's id — same as the job path — and returned to the
        caller so it knows where to upload. Runs the same verify+publish
        pipeline as a normal upload-complete.
        """
        # 1. source must exist and be enabled
        en = await self.settings_service.source_enabled(req.source)
        if en is None:
            raise SourceNotEnabled(f"unknown source: {req.source!r}")
        if not en:
            raise SourceNotEnabled(f"source {req.source!r} is not enabled")

        # 2. resolve seq_hash, seq_length, requested_sequence
        if req.sequence:
            norm = normalize_sequence(req.sequence)
            seq_hash = sequence_hash(norm, already_normalized=True)
            seq_length = len(norm)
            requested_sequence = norm
        else:
            seq_hash = req.seq_hash
            seq_length = req.seq_length
            requested_sequence = None

        # 3. reject-unless-stale (same rule as the job upload path). An admin
        #    ingest is always public, so only public entries stand in its way.
        live = (
            await self.session.execute(
                text(
                    f"""
                    select e.osdf_uri
                    from public.msa_cache_entries e
                    join public.msa_sequences sq on sq.id = e.sequence_id
                    join public.msa_sources s on s.name = e.source
                    where sq.seq_hash = :h and e.source = :src
                      and e.db_version = :dv and e.status = 'active'
                      and (s.idle_ttl_days is null
                           or e.last_accessed_at
                              > now() - make_interval(days => s.idle_ttl_days))
                      and {public_sql("e")}
                    limit 1
                    """
                ),
                {"h": seq_hash, "src": req.source, "dv": req.db_version},
            )
        ).scalar_one_or_none()
        if live is not None:
            raise AlreadyCached(
                f"{req.source} a3m for this sequence (db_version="
                f"{req.db_version}) is already cached",
                extra={"osdf_uri": live, "source": req.source,
                       "db_version": req.db_version},
            )

        # 4. insert ingestion row (publish_source stays NULL: an admin ingest
        #    names its source explicitly, there is nothing to flip). Admin
        #    asserts the file exists (or will exist,
        #    with skip_verify) at osdf_uri; no real token is issued, so token_*
        #    are sentinel values (jti NULL, expires_at now()). When the caller
        #    omitted osdf_uri we mint it here, after the id — the row id IS the
        #    filename, same as the job upload path.
        ingestion_id = str(uuid.uuid4())
        if req.osdf_uri:
            osdf_uri = req.osdf_uri
        else:
            eff = await self.settings_service.effective()
            osdf_uri = await self._mint_osdf_uri(
                eff.osdf_namespace_template, ingestion_id, seq_hash, req.source
            )
        try:
            async with self.session.begin_nested():
                await self.session.execute(
                    text(
                        """
                        insert into public.msa_ingestions
                          (id, status, seq_hash, seq_length, molecule_type,
                           source, db_version, requested_sequence,
                           declared_size_bytes, declared_sha256, osdf_uri,
                           namespace,
                           token_ref, token_claim_jti, token_expires_at,
                           requester)
                        values
                          (:id, 'uploaded', :h, :len, :mt, :src, :dv, :rseq,
                           :sz, :sha, :uri, :ns,
                           :ref, null, now(), :req)
                        """
                    ),
                    {
                        "id": ingestion_id, "h": seq_hash, "len": seq_length,
                        "ns": self._namespace_of(osdf_uri),
                        "mt": req.molecule_type, "src": req.source,
                        "dv": req.db_version, "rseq": requested_sequence,
                        "sz": req.declared_size_bytes,
                        "sha": req.declared_sha256, "uri": osdf_uri,
                        "ref": uuid.uuid4().hex, "req": req.requester,
                    },
                )
        except IntegrityError as e:
            raise AlreadyCached(
                "another in-flight ingestion exists for "
                f"({req.source}, {req.db_version})",
                extra={"source": req.source, "db_version": req.db_version},
            ) from e

        row = (
            await self.session.execute(
                text(
                    f"select {_INGESTION_COLUMNS} "
                    "from public.msa_ingestions where id = :id"
                ),
                {"id": ingestion_id},
            )
        ).one()
        log.info(
            "admin-ingest ingestion=%s source=%s db_version=%s uri=%s minted=%s",
            ingestion_id, req.source, req.db_version, osdf_uri,
            not req.osdf_uri,
        )
        overrides = PublishOverrides(
            species=req.species,
            query_name=req.query_name,
            n_sequences=req.n_sequences,
        )
        return await self._verify_and_publish(
            ingestion_id, row, overrides,
            skip_verify=bool(getattr(req, "skip_verify", False)),
        )
