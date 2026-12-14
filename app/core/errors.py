"""Typed application exceptions mapped to HTTP responses."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.core.metrics import record_app_error


class AppError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        extra: dict | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.extra = extra or {}
        self.headers = headers or {}

    def body(self) -> dict:
        """The response envelope; also written in-band by the device-flow stream."""
        out = {"code": self.code, "message": self.message}
        out.update(self.extra)
        return {"error": out}


class Unauthenticated(AppError):
    """No usable credential: missing, rejected by the identity provider, or
    expired. A job re-reads its sandbox token file and retries."""

    status_code = 401
    code = "unauthenticated"


class LoginRejected(AppError):
    """A device login that was waiting for approval was rejected on the
    approval page (POST /v1/device/{user_code}/reject). Reported in-band on
    the held connection, like every device-login failure. Running the request
    again starts a new login."""

    status_code = 401
    code = "login_rejected"


class Forbidden(AppError):
    """Valid identity, but no access tier of the route is satisfied. `extra`
    carries the enrollment flow. Retrying does not help."""

    status_code = 403
    code = "forbidden"


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"


class LoginUnavailable(AppError):
    """The identity provider refused this service's own client, so no device
    login can be started. A deployment fault; the caller cannot fix it."""

    status_code = 503
    code = "login_unavailable"


class IdpUnavailable(AppError):
    """The token could not be verified because the identity provider is
    unreachable. Distinct from 401 so clients can tell an outage from a bad
    token."""

    status_code = 503
    code = "idp_unavailable"


class UploadTooLarge(AppError):
    status_code = 413
    code = "upload_too_large"


class SourceNotEnabled(AppError):
    status_code = 422
    code = "source_not_enabled"


class IngestionNotFound(AppError):
    status_code = 404
    code = "ingestion_not_found"


class OsdfUnavailable(AppError):
    """Transient: object store unreachable / pelican missing. Caller may retry."""

    status_code = 503
    code = "osdf_unavailable"


class TokenIssuanceError(AppError):
    """Failed to mint the scoped write token (e.g. pelican CLI missing /
    misconfigured). Server/infra problem — the job got no token, may retry."""

    status_code = 503
    code = "token_issuance_failed"


class NamespaceFull(AppError):
    """Every enabled OSDF namespace is within its capacity headroom, so no
    write token can be minted for a NEW upload. 507 (not 503) on purpose:
    space does not free within a client retry window, so retrying is noise.
    `extra` carries per-namespace usage so the job log says which store and
    how full. Re-requests for rows that already exist are never refused."""

    status_code = 507
    code = "namespace_full"


class AlreadyCached(AppError):
    """A live (active, non-idle) entry already exists for this
    (seq_hash, source, db_version). `extra` carries the existing osdf_uri so the
    job uses the cache instead of recomputing."""

    status_code = 409
    code = "already_cached"


class PrivateRequiresIdentity(AppError):
    """`visibility: private` on an upload from a caller with no user identity
    (API key, admin key, or any caller while token auth is disabled). A
    private entry is readable by its owner only, so one without an owner
    could never be read by anyone."""

    status_code = 400
    code = "private_requires_identity"


class PrivateUploadsUnavailable(AppError):
    """This deployment's object-name template would give a private upload a
    guessable name (no {ingestion_id}). A deployment fault; nothing the
    caller can fix."""

    status_code = 503
    code = "private_uploads_unavailable"


class EntryNotFound(AppError):
    """No entry with this id, OR one the caller may not read. Deliberately
    one response for both, so it never confirms a private entry exists."""

    status_code = 404
    code = "entry_not_found"


class NotEntryOwner(AppError):
    """The caller can read the entry but does not own it."""

    status_code = 403
    code = "not_entry_owner"


class VisibilityChangeNotAllowed(AppError):
    """Public -> private was requested; visibility only moves to public."""

    status_code = 409
    code = "visibility_change_not_allowed"


class ReadTokensDisabled(AppError):
    """Read tokens exist as a feature but are switched off on this
    deployment (`read_tokens.enabled` in the namespaces file). Only ever
    answered to a caller who may read the entry; anyone else gets
    entry_not_found first. Retrying does not help."""

    status_code = 409
    code = "read_tokens_disabled"


class ReadTokenUnsupported(AppError):
    """The entry's object is in a store this Library holds no signing key
    for (not in the namespaces file), so it cannot mint a token for it."""

    status_code = 409
    code = "read_token_unsupported"


class QueryTooShort(AppError):
    """A text search term too short to be served from the trigram indexes.
    `extra.min_length` says how long it must be."""

    status_code = 400
    code = "query_too_short"


class InvalidCursor(AppError):
    """A pagination cursor this API did not issue."""

    status_code = 400
    code = "invalid_cursor"


class SequenceNotFound(AppError):
    status_code = 404
    code = "sequence_not_found"


class SequenceHashMismatch(AppError):
    """Caller's sequence_hash disagrees with msa_sequences.seq_hash for the
    given id — the caller's id↔hash pairing is stale or transposed; nothing
    is updated."""

    status_code = 409
    code = "sequence_hash_mismatch"


class SimilarityDisabled(AppError):
    """Caller opted into similarity_search but SIMILARITY_SEARCH_ENABLED is
    false on this deployment. The exact-match part of the query still ran."""

    status_code = 409
    code = "similarity_disabled"


class SimilarityUnavailable(AppError):
    """Transient: mmseqs missing/failed/timed out, queue full, or (snapshot
    mode) no active nightly generation. Caller may retry without the flag."""

    status_code = 503
    code = "similarity_unavailable"


class SimilarityBuildDisabled(AppError):
    """Nightly/delta build requested while its *_BUILD_ENABLED flag is false."""

    status_code = 409
    code = "similarity_build_disabled"


class SimilarityBuildInProgress(AppError):
    """Another nightly/delta build holds the process-level build lock."""

    status_code = 409
    code = "similarity_build_in_progress"


class SimilarityBuildFailed(AppError):
    """A nightly/delta build failed before promotion; the active generation
    is untouched."""

    status_code = 500
    code = "similarity_build_failed"


class ReclassJobExists(AppError):
    """POST /v1/admin/classification/jobs with a job_id already recorded."""

    status_code = 409
    code = "reclass_job_exists"


class ReclassJobNotFound(AppError):
    status_code = 404
    code = "reclass_job_not_found"


class ReclassRemoteUnavailable(AppError):
    """ssh/scp to the NR-BLAST box failed, or its tools returned something we
    cannot use. Nothing was recorded; the caller may retry."""

    status_code = 503
    code = "reclass_remote_unavailable"


class ReclassSubmitInProgress(AppError):
    """Another POST .../jobs/submit holds the process-level submit lock."""

    status_code = 409
    code = "reclass_submit_in_progress"


class ReclassNothingPending(AppError):
    """The export matched zero sequences, so no job was submitted."""

    status_code = 409
    code = "reclass_nothing_pending"


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _handle(_: Request, exc: AppError) -> JSONResponse:
        # Until now these were counted and logged NOWHERE: a storm of 503
        # osdf_unavailable or token_issuance_failed was completely invisible,
        # visible only as a status code in uvicorn's access log.
        record_app_error(exc.code)
        return JSONResponse(
            status_code=exc.status_code, content=exc.body(), headers=exc.headers or None
        )
