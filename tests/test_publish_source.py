"""msa_ingestions.publish_source (migration 0018): the API decides, from the
caller's VERIFIED identity, which source a community upload publishes under;
the database only carries and applies that decision.

Three layers, all against the real triggers in the test database:

* trigger: publish_source naming an enabled source flips the entry (and the
  audit row follows); NULL / disabled / nonexistent leaves it community; the
  0017 name patterns are dead.
* service: IngestionService.request_upload(verified_requester=, publish_source=)
  stores both and prefers the verified requester over the body's.
* nightly safety net: deploy/jetstream2/helpers/promote_requester_source.sql
  agrees with the trigger. No test runs that file through psql (it carries
  its own begin/commit and a psql :'from_source' variable), so the file's own
  statements are executed here on the rolled-back test session with the
  variable substituted and the transaction control dropped.
"""

from __future__ import annotations

import hashlib
import logging
import pathlib

import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.schemas.ingestion import DEFAULT_SOURCE as COMMUNITY
from app.schemas.ingestion import UploadRequest
from app.services.deps import (
    get_a3m_validator,
    get_capacity_gate,
    get_classifier,
    get_namespace_registry,
    get_token_issuer,
)
from app.services.ingestion_service import IngestionService
from app.services.osdf_client import StubOsdfClient
from app.services.sequence_service import SequenceService
from app.services.settings_service import SettingsService
from app.services.token_issuer import TokenIssuer
from tests.test_requester_source_rules import (
    _SEQS,
    OSG,
    _a3m,
    _complete,
    _rows,
    _upload,
    dryrun_osdf,  # noqa: F401  (fixture)
    osdf_stub,  # noqa: F401  (fixture)
)
from tests.test_upload_complete import DV

OLD_PATTERN_REQUESTER = "damorales4@wisc.edu"
PROMOTE_SQL = (
    pathlib.Path(__file__).resolve().parents[1]
    / "deploy/jetstream2/helpers/promote_requester_source.sql"
)


# ---- trigger ----------------------------------------------------------------


async def test_publish_source_publishes_as_that_source_and_syncs_ingestion(
    client, db_session, osdf_stub  # noqa: F811
):
    req = await _upload(
        client, osdf_stub, requester="someone@else.edu",
        db_session=db_session, publish_source=OSG,
    )
    row = await _rows(db_session, req["ingestion_id"])
    assert row.status == "available" and row.cache_entry_id is not None
    assert row.entry_source == OSG
    assert row.ingestion_source == OSG  # synced back in the publish transaction
    assert row.entry_uri == req["osdf_uri"]


async def test_null_publish_source_stays_community(client, db_session, osdf_stub):  # noqa: F811
    req = await _upload(client, osdf_stub, requester="someone@else.edu")
    row = await _rows(db_session, req["ingestion_id"])
    assert row.status == "available"
    assert row.entry_source == COMMUNITY and row.ingestion_source == COMMUNITY


async def test_disabled_publish_source_stays_community(client, db_session, osdf_stub):  # noqa: F811
    await db_session.execute(
        text("update public.msa_sources set enabled = false where name = :n"), {"n": OSG}
    )
    req = await _upload(
        client, osdf_stub, requester=None, db_session=db_session, publish_source=OSG
    )
    row = await _rows(db_session, req["ingestion_id"])
    assert row.status == "available"
    assert row.entry_source == COMMUNITY and row.ingestion_source == COMMUNITY


async def test_nonexistent_publish_source_stays_community(client, db_session, osdf_stub):  # noqa: F811
    """No FK on publish_source: a bad name degrades to community, the upload
    is not rejected."""
    req = await _upload(
        client, osdf_stub, requester=None,
        db_session=db_session, publish_source="No Such Source",
    )
    row = await _rows(db_session, req["ingestion_id"])
    assert row.status == "available"
    assert row.entry_source == COMMUNITY and row.ingestion_source == COMMUNITY


async def test_old_requester_patterns_are_dead(client, db_session, osdf_stub):  # noqa: F811
    patterns = (
        await db_session.execute(
            text("select authorized_requesters from public.msa_sources order by name")
        )
    ).scalars().all()
    assert patterns and all(p == [] for p in patterns)

    req = await _upload(client, osdf_stub, requester=OLD_PATTERN_REQUESTER)
    row = await _rows(db_session, req["ingestion_id"])
    assert row.status == "available"
    assert row.entry_source == COMMUNITY and row.ingestion_source == COMMUNITY


async def test_patterns_are_ignored_even_if_someone_refills_the_column(
    client, db_session, osdf_stub  # noqa: F811
):
    """The function no longer reads authorized_requesters at all."""
    await db_session.execute(
        text(
            "update public.msa_sources set authorized_requesters = array['damorales4%'] "
            "where name = :n"
        ),
        {"n": OSG},
    )
    req = await _upload(client, osdf_stub, requester=OLD_PATTERN_REQUESTER)
    row = await _rows(db_session, req["ingestion_id"])
    assert row.entry_source == COMMUNITY and row.ingestion_source == COMMUNITY


# ---- service ----------------------------------------------------------------


class _SpyIssuer(TokenIssuer):
    """Records the subject each token was minted for; delegates the minting."""

    def __init__(self, inner: TokenIssuer):
        self.inner = inner
        self.subjects: list[str] = []

    async def issue(self, *, subject: str, object_uri: str, ttl_seconds: int):
        self.subjects.append(subject)
        return await self.inner.issue(
            subject=subject, object_uri=object_uri, ttl_seconds=ttl_seconds
        )


def _service(db_session) -> tuple[IngestionService, _SpyIssuer]:
    """The collaborators app/services/deps.py:get_ingestion_service wires,
    bound to the rolled-back test session, with a spying token issuer."""
    spy = _SpyIssuer(get_token_issuer())
    svc = IngestionService(
        db_session,
        spy,
        SettingsService(db_session, get_settings()),
        StubOsdfClient(),
        get_a3m_validator(),
        SequenceService(db_session),
        get_classifier(),
        get_namespace_registry(),
        get_capacity_gate(),
    )
    return svc, spy


def _upload_request(sequence: str, requester: str | None) -> UploadRequest:
    a3m = _a3m(sequence)
    return UploadRequest(
        sequence=sequence,
        db_version=DV,
        declared_size_bytes=len(a3m),
        declared_sha256=hashlib.sha256(a3m).hexdigest(),
        requester=requester,
    )


async def _ingestion(db_session, iid):
    return (
        await db_session.execute(
            text(
                "select requester, publish_source, source, status, token_ref "
                "from public.msa_ingestions where id = :id"
            ),
            {"id": iid},
        )
    ).one()


async def test_request_upload_stores_verified_requester_and_publish_source(
    db_session, caplog
):
    svc, spy = _service(db_session)
    with caplog.at_level(logging.INFO, logger="af3cache.ingestion"):
        resp = await svc.request_upload(
            _upload_request(next(_SEQS), "damorales4@spoofed"),
            verified_requester="a@b.edu",
            publish_source=OSG,
        )
    row = await _ingestion(db_session, resp.ingestion_id)
    assert row.requester == "a@b.edu"  # not the body's value
    assert row.publish_source == OSG
    assert row.source == COMMUNITY and row.status == "pending"  # flip is at publish
    assert spy.subjects == ["a@b.edu"]
    ignored = [r for r in caplog.records if "ignored" in r.getMessage()]
    assert len(ignored) == 1
    assert "damorales4@spoofed" in ignored[0].getMessage()
    assert "a@b.edu" in ignored[0].getMessage()


async def test_request_upload_verified_requester_same_as_body_logs_nothing(
    db_session, caplog
):
    svc, _ = _service(db_session)
    with caplog.at_level(logging.INFO, logger="af3cache.ingestion"):
        await svc.request_upload(
            _upload_request(next(_SEQS), "a@b.edu"), verified_requester="a@b.edu"
        )
        await svc.request_upload(
            _upload_request(next(_SEQS), None), verified_requester="a@b.edu"
        )
    assert not [r for r in caplog.records if "ignored" in r.getMessage()]


@pytest.mark.parametrize(
    ("body_requester", "subject"),
    [("job@host", "job@host"), (None, "af3-cache-job")],
)
async def test_request_upload_without_keywords_is_unchanged(
    db_session, body_requester, subject
):
    svc, spy = _service(db_session)
    resp = await svc.request_upload(_upload_request(next(_SEQS), body_requester))
    row = await _ingestion(db_session, resp.ingestion_id)
    assert row.requester == body_requester
    assert row.publish_source is None
    assert spy.subjects == [subject]


async def test_rerequest_of_inflight_row_keeps_publish_source(db_session):
    svc, _ = _service(db_session)
    seq = next(_SEQS)
    first = await svc.request_upload(
        _upload_request(seq, None), verified_requester="a@b.edu", publish_source=OSG
    )
    before = await _ingestion(db_session, first.ingestion_id)

    # same in-flight row re-requested with nothing, then with something else
    again = await svc.request_upload(_upload_request(seq, "other@host"))
    assert again.ingestion_id == first.ingestion_id
    row = await _ingestion(db_session, first.ingestion_id)
    assert row.publish_source == OSG and row.requester == "a@b.edu"
    assert row.token_ref != before.token_ref  # the re-request did refresh the token

    third = await svc.request_upload(
        _upload_request(seq, None), verified_requester="c@d.edu", publish_source="GDM"
    )
    assert third.ingestion_id == first.ingestion_id
    row = await _ingestion(db_session, first.ingestion_id)
    assert row.publish_source == OSG and row.requester == "a@b.edu"


async def test_rerequest_does_not_add_publish_source_to_a_plain_row(db_session):
    svc, _ = _service(db_session)
    seq = next(_SEQS)
    first = await svc.request_upload(_upload_request(seq, "job@host"))
    again = await svc.request_upload(
        _upload_request(seq, None), verified_requester="a@b.edu", publish_source=OSG
    )
    assert again.ingestion_id == first.ingestion_id
    row = await _ingestion(db_session, first.ingestion_id)
    assert row.publish_source is None and row.requester == "job@host"


async def test_service_request_then_publish_end_to_end(client, db_session, dryrun_osdf):  # noqa: F811
    """What request_upload wrote is what the trigger reads at publish."""
    svc, _ = _service(db_session)
    resp = await svc.request_upload(
        _upload_request(next(_SEQS), None), verified_requester="a@b.edu", publish_source=OSG
    )
    r = await _complete(client, resp.ingestion_id)
    assert r.status_code == 200, r.text
    row = await _rows(db_session, resp.ingestion_id)
    assert row.status == "available"
    assert row.entry_source == OSG and row.ingestion_source == OSG


# ---- nightly safety net -----------------------------------------------------


def _promote_statements(from_source: str) -> list[str]:
    """The statements of promote_requester_source.sql as psql would send them,
    minus begin/commit (the test session owns the transaction) and with the
    psql variable :'from_source' substituted as a quoted literal."""
    lines = [
        ln for ln in PROMOTE_SQL.read_text().splitlines() if not ln.lstrip().startswith("--")
    ]
    literal = "'" + from_source.replace("'", "''") + "'"
    stmts = [
        s.strip().replace(":'from_source'", literal) for s in "\n".join(lines).split(";")
    ]
    stmts = [s for s in stmts if s and s.lower() not in ("begin", "commit")]
    assert len(stmts) == 4, stmts  # create temp table, 2 updates, summary select
    return stmts


async def _run_promote(db_session) -> str:
    conn = await db_session.connection()
    summary = None
    for stmt in _promote_statements(COMMUNITY):
        res = await conn.exec_driver_sql(stmt)
        if res.returns_rows:
            summary = res.scalar_one()
    # the file relies on `on commit drop`; the test transaction never commits
    await conn.exec_driver_sql("drop table _reclass_ids")
    return summary


async def test_promote_sql_follows_publish_source(client, db_session, osdf_stub):  # noqa: F811
    # stray: published as community while OSG-Generated was disabled, with
    # publish_source set -> slipped past the trigger
    await db_session.execute(
        text("update public.msa_sources set enabled = false where name = :n"), {"n": OSG}
    )
    stray = await _upload(
        client, osdf_stub, requester=None, db_session=db_session, publish_source=OSG
    )
    await db_session.execute(
        text("update public.msa_sources set enabled = true where name = :n"), {"n": OSG}
    )
    # left alone: no publish_source (old-pattern requester), and a bad name
    plain = await _upload(client, osdf_stub, requester=OLD_PATTERN_REQUESTER)
    bogus = await _upload(
        client, osdf_stub, requester=None,
        db_session=db_session, publish_source="No Such Source",
    )
    for r in (stray, plain, bogus):
        assert (await _rows(db_session, r["ingestion_id"])).entry_source == COMMUNITY

    assert await _run_promote(db_session) == "1 0 -"

    row = await _rows(db_session, stray["ingestion_id"])
    assert row.entry_source == OSG and row.ingestion_source == OSG
    for r in (plain, bogus):
        row = await _rows(db_session, r["ingestion_id"])
        assert row.entry_source == COMMUNITY and row.ingestion_source == COMMUNITY

    # idempotent
    assert await _run_promote(db_session) == "0 0 -"


async def test_promote_sql_skips_disabled_target_and_collisions(
    client, db_session, osdf_stub  # noqa: F811
):
    # an OSG entry already exists for this sequence ...
    first = await _upload(
        client, osdf_stub, requester=None, db_session=db_session, publish_source=OSG
    )
    # ... and a community sibling for the same sequence appears while OSG is
    # disabled, with publish_source set
    await db_session.execute(
        text("update public.msa_sources set enabled = false where name = :n"), {"n": OSG}
    )
    sibling = await _upload(
        client, osdf_stub, requester=None, sequence=first["sequence"],
        db_session=db_session, publish_source=OSG,
    )
    sib = await _rows(db_session, sibling["ingestion_id"])
    assert sib.entry_source == COMMUNITY

    # target still disabled -> not even a candidate
    assert await _run_promote(db_session) == "0 0 -"

    await db_session.execute(
        text("update public.msa_sources set enabled = true where name = :n"), {"n": OSG}
    )
    # enabled again -> candidate, but it collides with the OSG entry: skipped
    assert await _run_promote(db_session) == f"0 1 {sib.cache_entry_id}"
    assert (await _rows(db_session, sibling["ingestion_id"])).entry_source == COMMUNITY

