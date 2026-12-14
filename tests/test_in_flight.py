"""In-flight alignment claims: claim / heartbeat / release, the redacted view
in query results, close-out at upload request, admin endpoints, prune, config
overrides, the exporter query, the migration's table properties and -- most
importantly -- the best-effort ISOLATION contract: a failing or slow in-flight
statement must never affect a query, an upload or a claim POST.

Every test runs inside one rolled-back transaction (see conftest), so `now()`
is constant for the whole test: `expires_at - now()` comparisons are exact.

Settings reach InFlightService through a direct `get_settings()` call in
app/services/deps.py (not a FastAPI dependency), so tests that need a
different setting monkeypatch the attribute on the lru_cached Settings
instance itself; monkeypatch restores it afterwards.
"""

from __future__ import annotations

import logging
import pathlib
import time
import uuid
from datetime import datetime, timedelta

import pytest
import yaml
from prometheus_client import REGISTRY
from sqlalchemy import text

import app.services.in_flight_service as ifs
from app.core.config import get_settings
from app.core.hashing import sequence_hash
from app.services.in_flight_service import InFlightService
from app.services.settings_service import SettingsService

USER = {"X-API-Key": "test-key"}
ADMIN = {"X-API-Key": "admin-test-key"}
WRONG = {"X-API-Key": "definitely-not-a-configured-key"}
SHA = "a" * 64
DV = "uniref-2026-01"
COMMUNITY = "Community Contributed - Cached"

CLAIMS = "/v1/in-flight/claims"
ADMIN_CLAIMS = "/v1/admin/in-flight/claims"
PRUNE = "/v1/admin/maintenance/prune-in-flight"

# The redacted public shape: exactly these keys, nothing identifying.
REDACTED_KEYS = {
    "status", "db_version", "seq_length", "expected_duration_seconds",
    "started_at", "last_heartbeat_at", "expires_at", "age_seconds",
}
SECRET_KEYS = {"id", "in_flight_claim_id", "requester", "job_id", "seq_hash"}
CLAIM_RESPONSE_KEYS = {
    "in_flight_claim_id", "reason", "seq_hash", "db_version", "status",
    "started_at", "expires_at", "others",
}
ADMIN_KEYS = {
    "id", "seq_hash", "seq_length", "db_version", "status", "requester",
    "job_id", "expected_duration_seconds", "started_at", "last_heartbeat_at",
    "expires_at", "age_seconds", "expired",
}

ALL_OPS = ("lookup", "claim", "heartbeat", "release", "close")
# Every SQL constant a non-admin InFlightService method can issue.
NON_ADMIN_SQL = (
    "_SET_TIMEOUT_SQL", "_RESET_TIMEOUT_SQL", "_INSERT_SQL", "_OTHERS_SQL",
    "_LOOKUP_SQL", "_HEARTBEAT_SQL", "_RELEASE_SQL", "_CLOSE_SQL",
)
BAD_SQL = "select 1 from public.in_flight_table_that_does_not_exist"
SLEEP_SECONDS = 3
SLEEP_SQL = f"select pg_sleep({SLEEP_SECONDS})"


# --- helpers -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _closed_lookup_breaker():
    """The lookup circuit breaker is process-wide state: a test that breaks the
    lookup would otherwise silence it for the next 30 s of tests."""
    ifs.reset_lookup_breaker()
    yield
    ifs.reset_lookup_breaker()


async def _claim(client, seq: str = "MKINFLIGHT", **over) -> dict:
    body = {"sequence": seq, "db_version": DV}
    body.update(over)
    r = await client.post(CLAIMS, json=body, headers=USER)
    assert r.status_code == 200, r.text
    return r.json()


async def _claim_ids(db_session) -> set[str]:
    rows = await db_session.execute(
        text("select id::text from public.msa_in_flight_claims")
    )
    return {r[0] for r in rows}


async def _expire(db_session, claim_id: str) -> None:
    await db_session.execute(
        text(
            "update public.msa_in_flight_claims "
            "set expires_at = now() - interval '1 minute' "
            "where id = cast(:id as uuid)"
        ),
        {"id": claim_id},
    )


async def _seconds_left(db_session, claim_id: str) -> float:
    return float(
        (
            await db_session.execute(
                text(
                    "select extract(epoch from expires_at - now())::float8 "
                    "from public.msa_in_flight_claims where id = cast(:id as uuid)"
                ),
                {"id": claim_id},
            )
        ).scalar_one()
    )


async def _seed_hit(db_session, seq: str, uri: str = "osdf:///hit.a3m") -> None:
    """A live cache entry for `seq` (same idiom as test_upload_request)."""
    sid = (
        await db_session.execute(
            text(
                "insert into public.msa_sequences (seq_hash, sequence, seq_length) "
                "values (:h,:s,:l) returning id"
            ),
            {"h": sequence_hash(seq), "s": seq, "l": len(seq)},
        )
    ).scalar_one()
    await db_session.execute(
        text(
            "insert into public.msa_cache_entries "
            "(sequence_id, source, db_version, osdf_uri) "
            "values (:sid, :src, :dv, :uri)"
        ),
        {"sid": sid, "src": COMMUNITY, "dv": DV, "uri": uri},
    )


def _upload_body(seq: str, **over) -> dict:
    body = {"sequence": seq, "db_version": DV, "declared_size_bytes": 10,
            "declared_sha256": SHA}
    body.update(over)
    return body


async def _ingestion_claim_col(db_session, ingestion_id: str) -> str | None:
    return (
        await db_session.execute(
            text(
                "select in_flight_claim_id::text from public.msa_ingestions "
                "where id = :id"
            ),
            {"id": ingestion_id},
        )
    ).scalar_one()


async def _ingestion_count(db_session, seq: str) -> int:
    return int(
        (
            await db_session.execute(
                text("select count(*) from public.msa_ingestions where seq_hash = :h"),
                {"h": sequence_hash(seq)},
            )
        ).scalar_one()
    )


def _errors(op: str) -> float:
    return REGISTRY.get_sample_value(
        "af3cache_in_flight_errors_total", {"op": op}
    ) or 0.0


def _events(event: str) -> float:
    return REGISTRY.get_sample_value(
        "af3cache_in_flight_claims_total", {"event": event}
    ) or 0.0


async def _stmt_timeout(db_session) -> str:
    return (
        await db_session.execute(text("select current_setting('statement_timeout')"))
    ).scalar_one()


def _service(db_session, **over) -> InFlightService:
    """Built as app/services/deps.py::get_in_flight_service does."""
    s = get_settings().model_copy(update=over) if over else get_settings()
    return InFlightService(db_session, s, SettingsService(db_session, s))


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --- claim -------------------------------------------------------------------


async def test_claim_requires_upload_credential(client, db_session):
    r = await client.post(
        CLAIMS, json={"sequence": "MKAUTH", "db_version": DV}, headers=WRONG
    )
    assert r.status_code == 401
    r = await client.post(f"{CLAIMS}/{uuid.uuid4()}/heartbeat", headers=WRONG)
    assert r.status_code == 401
    r = await client.delete(f"{CLAIMS}/{uuid.uuid4()}", headers=WRONG)
    assert r.status_code == 401
    assert await _claim_ids(db_session) == set()


async def test_claim_returns_uuid_id_and_row(client, db_session):
    j = await _claim(
        client, "mk inflight", requester="alice", job_id="123.0",
        expected_duration_seconds=7200,
    )
    assert set(j) == CLAIM_RESPONSE_KEYS
    cid = j["in_flight_claim_id"]
    assert str(uuid.UUID(cid)) == cid
    assert j["reason"] is None
    assert j["seq_hash"] == sequence_hash("MKINFLIGHT")  # normalized
    assert j["db_version"] == DV
    assert j["status"] == "claimed"
    assert j["others"] == []
    # default max age: 24h after the start
    assert _dt(j["expires_at"]) - _dt(j["started_at"]) == timedelta(hours=24)

    row = (
        await db_session.execute(
            text(
                "select seq_hash, seq_length, db_version, status, requester, "
                "job_id, expected_duration_seconds, last_heartbeat_at "
                "from public.msa_in_flight_claims where id = cast(:id as uuid)"
            ),
            {"id": cid},
        )
    ).one()
    assert row.seq_hash == sequence_hash("MKINFLIGHT")
    assert row.seq_length == 10
    assert row.db_version == DV
    assert row.status == "claimed"
    assert row.requester == "alice"
    assert row.job_id == "123.0"
    assert row.expected_duration_seconds == 7200
    assert row.last_heartbeat_at is None


async def test_claim_by_seq_hash(client, db_session):
    h = sequence_hash("MKBYHASH")
    j = await _claim(client, sequence=None, seq_hash=h, seq_length=8)
    assert j["seq_hash"] == h and j["in_flight_claim_id"]
    q = await client.post("/v1/query", json={"seq_hashes": [h]}, headers=USER)
    assert [c["seq_length"] for c in q.json()["results"][0]["in_flight"]] == [8]


async def test_second_claim_lists_first_in_others_redacted(client):
    first = await _claim(
        client, requester="alice", job_id="111.0", expected_duration_seconds=3600
    )
    second = await _claim(client, requester="bob", job_id="222.0")
    # duplicates are always allowed: two distinct ids
    assert second["in_flight_claim_id"]
    assert second["in_flight_claim_id"] != first["in_flight_claim_id"]

    assert len(second["others"]) == 1
    other = second["others"][0]
    assert set(other) == REDACTED_KEYS  # exact: no id / requester / job_id
    assert not SECRET_KEYS & set(other)
    assert other["status"] == "claimed"
    assert other["db_version"] == DV
    assert other["seq_length"] == 10
    assert other["expected_duration_seconds"] == 3600
    assert other["started_at"] == first["started_at"]
    assert other["expires_at"] == first["expires_at"]
    assert other["last_heartbeat_at"] is None
    assert other["age_seconds"] >= 0
    # the secret values appear nowhere in the `others` payload
    blob = repr(second["others"])
    for secret in (first["in_flight_claim_id"], "alice", "111.0"):
        assert secret not in blob

    # a third claim sees both, never itself; a different sequence sees none
    third = await _claim(client)
    assert len(third["others"]) == 2
    assert (await _claim(client, "MKOTHERSEQ"))["others"] == []


async def test_others_excludes_expired_claims(client, db_session):
    first = await _claim(client)
    await _expire(db_session, first["in_flight_claim_id"])
    assert (await _claim(client))["others"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"sequence": "MK"},  # missing db_version
        {"db_version": DV},  # neither sequence nor seq_hash
        {"sequence": "MK", "seq_hash": "a" * 64, "db_version": DV},  # both
        {"seq_hash": "nothex", "db_version": DV},  # bad hash
        {"seq_hash": "A" * 63, "db_version": DV},
        {"sequence": "MK", "db_version": ""},
        {"sequence": "MK", "db_version": DV, "expected_duration_seconds": 0},
    ],
)
async def test_claim_validation_is_still_422(client, db_session, payload):
    r = await client.post(CLAIMS, json=payload, headers=USER)
    assert r.status_code == 422
    assert await _claim_ids(db_session) == set()


# --- query results -----------------------------------------------------------


@pytest.mark.parametrize("url", ["/v1/query", "/v2/query"])
@pytest.mark.parametrize("by", ["sequence", "seq_hashes"])
async def test_query_shows_open_claims_and_hides_expired(client, db_session, url, by):
    seq, other_seq = "MKQUERYCLAIM", "MKQUERYNOCLAIM"
    h, other_h = sequence_hash(seq), sequence_hash(other_seq)
    a = await _claim(client, seq, requester="alice", job_id="111.0",
                     expected_duration_seconds=900)
    b = await _claim(client, seq, requester="bob", job_id="222.0",
                     db_version="other-db")

    if by == "sequence":
        body = {"sequence": seq}
        expect = [h]
    else:
        body = {"seq_hashes": [other_h, h]}
        expect = [other_h, h]

    async def _q() -> dict[str, dict]:
        r = await client.post(url, json=body, headers=USER)
        assert r.status_code == 200, r.text
        results = r.json()["results"]
        assert [x["seq_hash"] for x in results] == expect
        return {x["seq_hash"]: x for x in results}

    res = await _q()
    # claims are filed under the right hash only
    if by == "seq_hashes":
        assert res[other_h]["in_flight"] == []
        assert res[other_h]["found"] is False
    mine = res[h]
    assert mine["found"] is False and mine["hits"] == []  # claims are not hits
    assert len(mine["in_flight"]) == 2
    for item in mine["in_flight"]:
        assert set(item) == REDACTED_KEYS  # exact: no id / requester / job_id
        assert item["status"] == "claimed"
        assert item["seq_length"] == len(seq)
    assert {i["db_version"] for i in mine["in_flight"]} == {DV, "other-db"}
    by_dv = {i["db_version"]: i for i in mine["in_flight"]}
    assert by_dv[DV]["expected_duration_seconds"] == 900
    assert by_dv[DV]["expires_at"] == a["expires_at"]
    blob = repr(res)
    for secret in (a["in_flight_claim_id"], b["in_flight_claim_id"],
                   "alice", "bob", "111.0", "222.0"):
        assert secret not in blob

    # expire one: hidden at once, the other stays
    await _expire(db_session, a["in_flight_claim_id"])
    mine = (await _q())[h]
    assert [i["db_version"] for i in mine["in_flight"]] == ["other-db"]

    # expire both: nothing in flight, and the rows are still physically there
    await _expire(db_session, b["in_flight_claim_id"])
    mine = (await _q())[h]
    assert mine["in_flight"] == [] and mine["found"] is False
    assert await _claim_ids(db_session) == {
        a["in_flight_claim_id"], b["in_flight_claim_id"]
    }


@pytest.mark.parametrize("url", ["/v1/query", "/v2/query"])
async def test_query_hit_and_claim_coexist(client, db_session, url):
    seq = "MKHITANDCLAIM"
    await _seed_hit(db_session, seq)
    await _claim(client, seq, db_version="newer-db")
    r = await client.post(url, json={"sequence": seq}, headers=USER)
    res = r.json()["results"][0]
    assert res["found"] is True
    assert [h["osdf_uri"] for h in res["hits"]] == ["osdf:///hit.a3m"]
    assert [i["db_version"] for i in res["in_flight"]] == ["newer-db"]


# --- heartbeat ---------------------------------------------------------------


async def test_heartbeat_extends_expiry_and_sets_status(client, db_session):
    j = await _claim(client)
    cid = j["in_flight_claim_id"]
    assert await _seconds_left(db_session, cid) == 24 * 3600

    r = await client.post(
        f"{CLAIMS}/{cid}/heartbeat",
        json={"status": "running", "expected_duration_seconds": 1234},
        headers=USER,
    )
    assert r.status_code == 200, r.text
    hb = r.json()
    assert set(hb) == {"active", "status", "expires_at", "last_heartbeat_at"}
    assert hb["active"] is True
    assert hb["status"] == "running"
    assert hb["last_heartbeat_at"] is not None
    # expires_at = now + in_flight_heartbeat_timeout_minutes (default 60):
    # a heartbeating job is dropped 60 min after it stops, not after 24 h
    assert _dt(hb["expires_at"]) - _dt(hb["last_heartbeat_at"]) == timedelta(minutes=60)
    assert await _seconds_left(db_session, cid) == 60 * 60

    row = (
        await db_session.execute(
            text(
                "select status, expected_duration_seconds, "
                "last_heartbeat_at = now() as beat_now "
                "from public.msa_in_flight_claims where id = cast(:id as uuid)"
            ),
            {"id": cid},
        )
    ).one()
    assert row.status == "running"
    assert row.expected_duration_seconds == 1234
    assert row.beat_now is True

    # visible on the query side too
    q = await client.post("/v1/query", json={"sequence": "MKINFLIGHT"}, headers=USER)
    item = q.json()["results"][0]["in_flight"][0]
    assert item["status"] == "running"
    assert item["last_heartbeat_at"] == hb["last_heartbeat_at"]
    assert item["expires_at"] == hb["expires_at"]


async def test_heartbeat_without_body_keeps_status(client, db_session):
    cid = (await _claim(client, expected_duration_seconds=50))["in_flight_claim_id"]
    r = await client.post(f"{CLAIMS}/{cid}/heartbeat", headers=USER)
    assert r.status_code == 200, r.text
    assert r.json()["active"] is True
    assert r.json()["status"] == "claimed"
    assert await _seconds_left(db_session, cid) == 60 * 60
    eta = (
        await db_session.execute(
            text("select expected_duration_seconds from public.msa_in_flight_claims "
                 "where id = cast(:id as uuid)"),
            {"id": cid},
        )
    ).scalar_one()
    assert eta == 50  # untouched


async def test_heartbeat_honours_timeout_setting(client, db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "in_flight_heartbeat_timeout_minutes", 7)
    cid = (await _claim(client))["in_flight_claim_id"]
    r = await client.post(f"{CLAIMS}/{cid}/heartbeat", headers=USER)
    assert r.json()["active"] is True
    assert await _seconds_left(db_session, cid) == 7 * 60


async def test_heartbeat_unknown_malformed_and_expired_are_inactive(client, db_session):
    for bad in (str(uuid.uuid4()), "not-a-uuid", "12345"):
        r = await client.post(
            f"{CLAIMS}/{bad}/heartbeat", json={"status": "running"}, headers=USER
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"active": False, "status": None, "expires_at": None,
                            "last_heartbeat_at": None}

    cid = (await _claim(client))["in_flight_claim_id"]
    await _expire(db_session, cid)
    r = await client.post(
        f"{CLAIMS}/{cid}/heartbeat", json={"status": "running"}, headers=USER
    )
    assert r.status_code == 200
    assert r.json()["active"] is False
    # an expired claim is NOT revived or modified by a late heartbeat
    row = (
        await db_session.execute(
            text("select status, last_heartbeat_at, expires_at < now() as expired "
                 "from public.msa_in_flight_claims where id = cast(:id as uuid)"),
            {"id": cid},
        )
    ).one()
    assert row.status == "claimed"
    assert row.last_heartbeat_at is None
    assert row.expired is True


async def test_heartbeat_bad_status_is_422(client):
    cid = (await _claim(client))["in_flight_claim_id"]
    r = await client.post(
        f"{CLAIMS}/{cid}/heartbeat", json={"status": "done"}, headers=USER
    )
    assert r.status_code == 422


# --- release -----------------------------------------------------------------


async def test_release_is_204_and_idempotent(client, db_session):
    keep = (await _claim(client))["in_flight_claim_id"]
    cid = (await _claim(client))["in_flight_claim_id"]

    r = await client.delete(f"{CLAIMS}/{cid}", headers=USER)
    assert r.status_code == 204 and r.content == b""
    assert await _claim_ids(db_session) == {keep}  # only its own row

    for again in (cid, str(uuid.uuid4()), "not-a-uuid"):
        r = await client.delete(f"{CLAIMS}/{again}", headers=USER)
        assert r.status_code == 204
    assert await _claim_ids(db_session) == {keep}

    q = await client.post("/v1/query", json={"sequence": "MKINFLIGHT"}, headers=USER)
    assert len(q.json()["results"][0]["in_flight"]) == 1


# --- close-out at upload request ---------------------------------------------


async def test_upload_request_closes_claim_and_records_id(client, db_session):
    seq = "MKCLOSEOUT"
    other = (await _claim(client, seq))["in_flight_claim_id"]  # someone else's
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    closed_before = _events("closed")

    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    assert r.status_code == 200, r.text
    assert r.json()["write_token"].startswith("stub.")
    assert await _claim_ids(db_session) == {other}  # only the named claim
    assert await _ingestion_claim_col(db_session, r.json()["ingestion_id"]) == cid
    assert _events("closed") - closed_before == 1


async def test_upload_request_without_claim_id_touches_nothing(client, db_session):
    seq = "MKNOCLAIMID"
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    r = await client.post("/v1/uploads/request", json=_upload_body(seq), headers=USER)
    assert r.status_code == 200, r.text
    assert await _claim_ids(db_session) == {cid}
    assert await _ingestion_claim_col(db_session, r.json()["ingestion_id"]) is None


async def test_upload_request_reused_row_also_closes_claim(client, db_session):
    seq = "MKREUSEDROW"
    r1 = await client.post("/v1/uploads/request", json=_upload_body(seq), headers=USER)
    assert r1.status_code == 200
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    r2 = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["ingestion_id"] == r1.json()["ingestion_id"]  # reused
    assert await _claim_ids(db_session) == set()


async def test_upload_request_unknown_uuid_is_ignored(client, db_session):
    seq = "MKUNKNOWNCLAIM"
    bystander = (await _claim(client, seq))["in_flight_claim_id"]
    unknown = str(uuid.uuid4())
    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=unknown),
        headers=USER,
    )
    assert r.status_code == 200, r.text
    assert r.json()["write_token"]
    # the link is written only when a claim was really closed
    assert await _ingestion_claim_col(db_session, r.json()["ingestion_id"]) is None
    assert await _claim_ids(db_session) == {bystander}


@pytest.mark.parametrize("junk", ["not-a-uuid", "1234", "   ", "x" * 300])
async def test_upload_request_non_uuid_claim_id_is_ignored(client, db_session, junk):
    seq = "MKJUNKCLAIM"
    bystander = (await _claim(client, seq))["in_flight_claim_id"]
    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=junk),
        headers=USER,
    )
    assert r.status_code == 200, r.text  # never a 422, never a failed upload
    assert r.json()["write_token"]
    assert await _ingestion_claim_col(db_session, r.json()["ingestion_id"]) is None
    assert await _claim_ids(db_session) == {bystander}


async def test_upload_request_does_not_close_another_sequences_claim(client, db_session):
    foreign = (await _claim(client, "MKSOMEONEELSE"))["in_flight_claim_id"]
    r = await client.post(
        "/v1/uploads/request",
        json=_upload_body("MKMYSEQUENCE", in_flight_claim_id=foreign),
        headers=USER,
    )
    assert r.status_code == 200, r.text
    assert await _claim_ids(db_session) == {foreign}  # seq_hash mismatch: kept
    q = await client.post("/v1/query", json={"sequence": "MKSOMEONEELSE"}, headers=USER)
    assert len(q.json()["results"][0]["in_flight"]) == 1


async def test_upload_request_already_cached_closes_claim(client, db_session):
    seq = "MKALREADYCACHED"
    await _seed_hit(db_session, seq, "osdf:///live.a3m")
    other = (await _claim(client, seq))["in_flight_claim_id"]
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "already_cached"
    assert r.json()["error"]["osdf_uri"] == "osdf:///live.a3m"
    assert await _claim_ids(db_session) == {other}  # the alignment exists: moot
    assert await _ingestion_count(db_session, seq) == 0


async def test_upload_request_oversize_leaves_claim(client, db_session):
    seq = "MKOVERSIZE"
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    r = await client.post(
        "/v1/uploads/request",
        json=_upload_body(seq, declared_size_bytes=999_999_999_999,
                          in_flight_claim_id=cid),
        headers=USER,
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "upload_too_large"
    # the job will retry; waiters must still see the claim
    assert await _claim_ids(db_session) == {cid}
    assert await _ingestion_count(db_session, seq) == 0
    q = await client.post("/v1/query", json={"sequence": seq}, headers=USER)
    assert len(q.json()["results"][0]["in_flight"]) == 1


# --- isolation: in-flight SQL forced to fail ---------------------------------


@pytest.fixture(params=["error", "timeout"])
def breakage(request, monkeypatch, caplog):
    """Returns `break_(*sql_constant_names)` which makes those in-flight
    statements fail in one of two ways:

    * error   -- the statement references a table that does not exist;
    * timeout -- the statement sleeps for SLEEP_SECONDS while
                 in_flight_statement_timeout_ms is 50, so Postgres cancels it.

    `break_.check()` asserts the failure really was of that kind (from the
    warning the service logs) and, for the timeout, that the request did not
    wait for the sleep to finish.
    """
    mode = request.param
    caplog.set_level(logging.WARNING, logger="af3cache.in_flight")
    state = {"t0": None}

    def break_(*names: str) -> None:
        assert names
        if mode == "timeout":
            monkeypatch.setattr(get_settings(), "in_flight_statement_timeout_ms", 50)
        for name in names:
            assert isinstance(getattr(ifs, name), str)
            monkeypatch.setattr(ifs, name, BAD_SQL if mode == "error" else SLEEP_SQL)
        state["t0"] = time.monotonic()

    def check() -> None:
        elapsed = time.monotonic() - state["t0"]
        logged = caplog.text
        if mode == "error":
            assert "in_flight_table_that_does_not_exist" in logged
        else:
            assert "statement timeout" in logged
            assert elapsed < SLEEP_SECONDS - 0.5, elapsed

    break_.check = check
    break_.mode = mode
    return break_


@pytest.mark.parametrize("url", ["/v1/query", "/v2/query"])
@pytest.mark.parametrize("by", ["sequence", "seq_hashes"])
async def test_isolation_query_still_returns_hits(client, db_session, breakage, url, by):
    seq = "MKISOLATEDQUERY"
    h = sequence_hash(seq)
    await _seed_hit(db_session, seq)
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    body = {"sequence": seq} if by == "sequence" else {"seq_hashes": [h]}

    # sanity: with healthy SQL the claim IS visible
    ok = await client.post(url, json=body, headers=USER)
    assert len(ok.json()["results"][0]["in_flight"]) == 1

    timeout_before = await _stmt_timeout(db_session)
    before = _errors("lookup")
    breakage("_LOOKUP_SQL")
    r = await client.post(url, json=body, headers=USER)
    breakage.check()

    assert r.status_code == 200, r.text
    res = r.json()["results"][0]
    assert res["seq_hash"] == h
    assert res["found"] is True
    assert [x["osdf_uri"] for x in res["hits"]] == ["osdf:///hit.a3m"]
    assert res["in_flight"] == []  # dropped, with no flag
    assert _errors("lookup") - before == 1
    # the request's transaction is still usable and its timeout is unchanged
    assert await _stmt_timeout(db_session) == timeout_before
    assert await _claim_ids(db_session) == {cid}


async def test_isolation_upload_request_still_succeeds(client, db_session, breakage):
    seq = "MKISOLATEDUPLOAD"
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    timeout_before = await _stmt_timeout(db_session)
    before = _errors("close")
    breakage("_CLOSE_SQL")
    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    breakage.check()

    assert r.status_code == 200, r.text
    j = r.json()
    assert j["write_token"].startswith("stub.")
    row = (
        await db_session.execute(
            text("select status, seq_hash, in_flight_claim_id::text as claim "
                 "from public.msa_ingestions where id = :id"),
            {"id": j["ingestion_id"]},
        )
    ).one()
    assert row.status == "pending"
    assert row.seq_hash == sequence_hash(seq)
    # the link is written by the (failed, rolled-back) close, never by the
    # ingestion INSERT itself, so the upload has no in-flight dependency
    assert row.claim is None
    assert _errors("close") - before == 1
    assert await _stmt_timeout(db_session) == timeout_before
    # the close failed, so the claim simply stays until it expires
    assert await _claim_ids(db_session) == {cid}


async def test_isolation_already_cached_still_409(client, db_session, breakage):
    seq = "MKISOLATEDCACHED"
    await _seed_hit(db_session, seq, "osdf:///live.a3m")
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    before = _errors("close")
    breakage("_CLOSE_SQL")
    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    breakage.check()
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "already_cached"
    assert r.json()["error"]["osdf_uri"] == "osdf:///live.a3m"
    assert _errors("close") - before == 1
    assert await _claim_ids(db_session) == {cid}


async def test_isolation_claim_post_soft_fails(client, db_session, breakage):
    before = _errors("claim")
    created_before = _events("created")
    breakage("_INSERT_SQL")
    r = await client.post(
        CLAIMS, json={"sequence": "MKISOLATEDCLAIM", "db_version": DV,
                      "requester": "alice"},
        headers=USER,
    )
    breakage.check()
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["in_flight_claim_id"] is None
    assert j["reason"] == ifs.UNAVAILABLE_REASON
    assert j["seq_hash"] == sequence_hash("MKISOLATEDCLAIM")
    assert j["db_version"] == DV
    assert j["others"] == []
    assert _errors("claim") - before == 1
    assert _events("created") == created_before
    assert await _claim_ids(db_session) == set()


async def test_isolation_claim_post_soft_fails_when_others_lookup_breaks(
    client, db_session, breakage
):
    """The insert works but the follow-up `others` select fails: the whole
    claim is rolled back with its savepoint, so no row exists whose id the
    job was never told."""
    before = _errors("claim")
    breakage("_OTHERS_SQL")
    r = await client.post(
        CLAIMS, json={"sequence": "MKISOLATEDOTHERS", "db_version": DV}, headers=USER
    )
    breakage.check()
    assert r.status_code == 200, r.text
    assert r.json()["in_flight_claim_id"] is None
    assert r.json()["reason"]
    assert _errors("claim") - before == 1
    assert await _claim_ids(db_session) == set()


async def test_isolation_heartbeat_and_release_soft_fail(client, db_session, breakage):
    cid = (await _claim(client))["in_flight_claim_id"]
    hb_before, rel_before = _errors("heartbeat"), _errors("release")
    breakage("_HEARTBEAT_SQL", "_RELEASE_SQL")

    r = await client.post(
        f"{CLAIMS}/{cid}/heartbeat", json={"status": "running"}, headers=USER
    )
    assert r.status_code == 200, r.text
    assert r.json()["active"] is False
    r = await client.delete(f"{CLAIMS}/{cid}", headers=USER)
    assert r.status_code == 204
    breakage.check()

    assert _errors("heartbeat") - hb_before == 1
    assert _errors("release") - rel_before == 1
    assert await _claim_ids(db_session) == {cid}


async def test_isolation_timeout_setup_failure_is_contained(
    client, db_session, monkeypatch
):
    """Even the statement that installs the time limit failing is contained."""
    seq = "MKSETUPFAIL"
    await _seed_hit(db_session, seq)
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    before = {op: _errors(op) for op in ("lookup", "close")}
    monkeypatch.setattr(ifs, "_SET_TIMEOUT_SQL", BAD_SQL)

    q = await client.post("/v1/query", json={"sequence": seq}, headers=USER)
    assert q.status_code == 200
    assert q.json()["results"][0]["found"] is True
    assert q.json()["results"][0]["in_flight"] == []

    # a different db_version, so the seeded hit does not make this a 409
    r = await client.post(
        "/v1/uploads/request",
        json=_upload_body(seq, db_version="another-db", in_flight_claim_id=cid),
        headers=USER,
    )
    assert r.status_code == 200, r.text
    assert await _ingestion_count(db_session, seq) == 1
    assert _errors("lookup") - before["lookup"] == 1
    assert _errors("close") - before["close"] == 1


# --- isolation: the statement timeout never leaks ----------------------------

DISTINCT_TIMEOUT = "7777ms"


async def _set_outer_timeout(db_session) -> None:
    """Give the surrounding transaction a recognisable statement_timeout so
    'restored to what it was' is distinguishable from 'reset to default'."""
    await db_session.execute(
        text("select set_config('statement_timeout', :v, true)"),
        {"v": DISTINCT_TIMEOUT},
    )
    assert await _stmt_timeout(db_session) == DISTINCT_TIMEOUT


@pytest.mark.parametrize("outer", ["default", "custom"])
async def test_statement_timeout_restored_after_successful_ops(db_session, outer):
    if outer == "custom":
        await _set_outer_timeout(db_session)
    before = await _stmt_timeout(db_session)
    svc = _service(db_session, in_flight_statement_timeout_ms=50)
    from app.schemas.in_flight import ClaimRequest, HeartbeatRequest

    seq = "MKTIMEOUTOK"
    h = sequence_hash(seq)

    resp = await svc.claim(ClaimRequest(sequence=seq, db_version=DV))
    assert resp.in_flight_claim_id  # the operation really ran
    assert await _stmt_timeout(db_session) == before

    found = await svc.lookup([h])
    assert len(found[h]) == 1
    assert await _stmt_timeout(db_session) == before

    hb = await svc.heartbeat(resp.in_flight_claim_id, HeartbeatRequest(status="running"))
    assert hb.active is True
    assert await _stmt_timeout(db_session) == before

    assert await svc.close_for_upload(resp.in_flight_claim_id, h, why="test") is True
    assert await _stmt_timeout(db_session) == before

    other = await svc.claim(ClaimRequest(sequence=seq, db_version=DV))
    assert await svc.release(other.in_flight_claim_id) is True
    assert await _stmt_timeout(db_session) == before

    # behavioural proof: a later statement far longer than the 50 ms in-flight
    # limit runs to completion on the same session
    assert (
        await db_session.execute(text("select pg_sleep(0.4), 'done'"))
    ).one()[1] == "done"


@pytest.mark.parametrize("outer", ["default", "custom"])
@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_statement_timeout_restored_after_failed_ops(
    db_session, monkeypatch, outer, failure
):
    from app.schemas.in_flight import ClaimRequest

    seq = "MKTIMEOUTFAIL"
    h = sequence_hash(seq)
    healthy = _service(db_session)
    cid = (await healthy.claim(ClaimRequest(sequence=seq, db_version=DV))).in_flight_claim_id
    assert cid

    if outer == "custom":
        await _set_outer_timeout(db_session)
    before = await _stmt_timeout(db_session)

    svc = _service(db_session, in_flight_statement_timeout_ms=50)
    broken = BAD_SQL if failure == "error" else SLEEP_SQL
    for name in ("_LOOKUP_SQL", "_CLOSE_SQL", "_INSERT_SQL"):
        monkeypatch.setattr(ifs, name, broken)
    errs = {op: _errors(op) for op in ("lookup", "close", "claim")}

    t0 = time.monotonic()
    assert await svc.lookup([h]) == {}
    assert await _stmt_timeout(db_session) == before
    assert await svc.close_for_upload(cid, h, why="test") is False
    assert await _stmt_timeout(db_session) == before
    soft = await svc.claim(ClaimRequest(sequence=seq, db_version=DV))
    assert soft.in_flight_claim_id is None and soft.reason
    assert await _stmt_timeout(db_session) == before
    if failure == "timeout":
        assert time.monotonic() - t0 < SLEEP_SECONDS - 0.5

    for op, was in errs.items():
        assert _errors(op) - was == 1, op

    # the session is not in a failed-transaction state, the 50 ms limit is
    # gone, and earlier work in the same transaction survived the rollbacks
    assert (
        await db_session.execute(text("select pg_sleep(0.4), 'done'"))
    ).one()[1] == "done"
    assert await _claim_ids(db_session) == {cid}


async def test_statement_timeout_not_left_on_request_session(client, db_session):
    """Through the real routes: after a query (lookup) and an upload request
    (close), the shared request session has no in-flight time limit on it."""
    seq = "MKREQUESTTIMEOUT"
    await _set_outer_timeout(db_session)
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    assert await _stmt_timeout(db_session) == DISTINCT_TIMEOUT
    q = await client.post("/v1/query", json={"sequence": seq}, headers=USER)
    assert len(q.json()["results"][0]["in_flight"]) == 1
    assert await _stmt_timeout(db_session) == DISTINCT_TIMEOUT
    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    assert r.status_code == 200, r.text
    assert await _stmt_timeout(db_session) == DISTINCT_TIMEOUT


# --- in_flight_enabled = false -----------------------------------------------


async def test_disabled_issues_no_in_flight_sql(client, db_session, monkeypatch):
    seq = "MKDISABLED"
    h = sequence_hash(seq)
    await _seed_hit(db_session, seq)
    cid = (await _claim(client, seq))["in_flight_claim_id"]  # an OPEN claim row

    monkeypatch.setattr(get_settings(), "in_flight_enabled", False)
    # Any in-flight statement issued from here on would fail and be counted.
    for name in NON_ADMIN_SQL:
        monkeypatch.setattr(ifs, name, BAD_SQL)
    before = {op: _errors(op) for op in ALL_OPS}

    for url in ("/v1/query", "/v2/query"):
        for body in ({"sequence": seq}, {"seq_hashes": [h]}):
            q = await client.post(url, json=body, headers=USER)
            assert q.status_code == 200, q.text
            res = q.json()["results"][0]
            assert res["found"] is True and len(res["hits"]) == 1
            assert res["in_flight"] == []  # despite the open claim

    up = await client.post(
        "/v1/uploads/request",
        json=_upload_body(seq, db_version="another-db", in_flight_claim_id=cid),
        headers=USER,
    )
    assert up.status_code == 200, up.text
    assert up.json()["write_token"]
    assert await _ingestion_count(db_session, seq) == 1

    # AlreadyCached path (same db_version as the seeded hit) skips it too
    dup = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    assert dup.status_code == 409

    c = await client.post(
        CLAIMS, json={"sequence": seq, "db_version": DV}, headers=USER
    )
    assert c.status_code == 200, c.text
    assert c.json()["in_flight_claim_id"] is None
    assert c.json()["reason"] == ifs.DISABLED_REASON
    assert c.json()["seq_hash"] == h
    assert c.json()["others"] == []

    hb = await client.post(f"{CLAIMS}/{cid}/heartbeat", headers=USER)
    assert hb.status_code == 200 and hb.json()["active"] is False

    rel = await client.delete(f"{CLAIMS}/{cid}", headers=USER)
    assert rel.status_code == 204

    # malformed bodies are still client bugs
    bad = await client.post(CLAIMS, json={"sequence": seq}, headers=USER)
    assert bad.status_code == 422

    assert {op: _errors(op) for op in ALL_OPS} == before  # no SQL was attempted
    assert await _claim_ids(db_session) == {cid}  # untouched by all of the above
    assert await _seconds_left(db_session, cid) == 24 * 3600


async def test_disabled_service_methods_short_circuit(db_session, monkeypatch):
    from app.schemas.in_flight import ClaimRequest

    h = sequence_hash("MKDISABLEDSVC")
    cid = (
        await _service(db_session).claim(
            ClaimRequest(sequence="MKDISABLEDSVC", db_version=DV)
        )
    ).in_flight_claim_id
    svc = _service(db_session, in_flight_enabled=False)
    for name in NON_ADMIN_SQL:
        monkeypatch.setattr(ifs, name, BAD_SQL)
    before = {op: _errors(op) for op in ALL_OPS}

    assert await svc.lookup([h]) == {}
    assert await svc.close_for_upload(cid, h, why="test") is False
    assert (await svc.heartbeat(cid, None)).active is False
    assert await svc.release(cid) is False
    soft = await svc.claim(ClaimRequest(sequence="MKDISABLEDSVC", db_version=DV))
    assert soft.in_flight_claim_id is None and soft.reason == ifs.DISABLED_REASON

    assert {op: _errors(op) for op in ALL_OPS} == before
    assert await _claim_ids(db_session) == {cid}


# --- admin: list / delete ----------------------------------------------------


async def test_admin_endpoints_reject_non_admin_key(client, db_session):
    cid = (await _claim(client))["in_flight_claim_id"]
    await _expire(db_session, cid)
    for headers in (USER, WRONG):
        assert (await client.get(ADMIN_CLAIMS, headers=headers)).status_code == 401
        assert (
            await client.delete(f"{ADMIN_CLAIMS}/{cid}", headers=headers)
        ).status_code == 401
        assert (await client.post(PRUNE, headers=headers)).status_code == 401
    assert (await client.get(ADMIN_CLAIMS)).status_code == 401
    assert await _claim_ids(db_session) == {cid}  # nothing deleted or pruned


async def test_admin_list_shows_all_fields_and_filters(client, db_session):
    a = await _claim(client, "MKADMINA", requester="alice", job_id="111.0",
                     expected_duration_seconds=600)
    b = await _claim(client, "MKADMINB", requester="bob", job_id="222.0")
    gone = await _claim(client, "MKADMINA", requester="carol", job_id="333.0")
    await _expire(db_session, gone["in_flight_claim_id"])

    r = await client.get(ADMIN_CLAIMS, headers=ADMIN)
    assert r.status_code == 200, r.text
    rows = {x["id"]: x for x in r.json()}
    assert set(rows) == {a["in_flight_claim_id"], b["in_flight_claim_id"]}
    row = rows[a["in_flight_claim_id"]]
    assert set(row) == ADMIN_KEYS
    assert row["requester"] == "alice"
    assert row["job_id"] == "111.0"
    assert row["seq_hash"] == sequence_hash("MKADMINA")
    assert row["seq_length"] == 8
    assert row["db_version"] == DV
    assert row["status"] == "claimed"
    assert row["expected_duration_seconds"] == 600
    assert row["expired"] is False
    assert rows[b["in_flight_claim_id"]]["requester"] == "bob"

    # seq_hash filter
    r = await client.get(
        ADMIN_CLAIMS, params={"seq_hash": sequence_hash("MKADMINB")}, headers=ADMIN
    )
    assert [x["id"] for x in r.json()] == [b["in_flight_claim_id"]]
    r = await client.get(
        ADMIN_CLAIMS, params={"seq_hash": sequence_hash("MKNOBODY")}, headers=ADMIN
    )
    assert r.json() == []

    # include_expired
    r = await client.get(ADMIN_CLAIMS, params={"include_expired": "true"}, headers=ADMIN)
    rows = {x["id"]: x for x in r.json()}
    assert set(rows) == {a["in_flight_claim_id"], b["in_flight_claim_id"],
                         gone["in_flight_claim_id"]}
    assert rows[gone["in_flight_claim_id"]]["expired"] is True
    assert rows[gone["in_flight_claim_id"]]["requester"] == "carol"
    assert rows[a["in_flight_claim_id"]]["expired"] is False

    # both together
    r = await client.get(
        ADMIN_CLAIMS,
        params={"seq_hash": sequence_hash("MKADMINA"), "include_expired": "true"},
        headers=ADMIN,
    )
    assert {x["id"] for x in r.json()} == {a["in_flight_claim_id"],
                                           gone["in_flight_claim_id"]}

    # limit
    r = await client.get(
        ADMIN_CLAIMS, params={"include_expired": "true", "limit": 1}, headers=ADMIN
    )
    assert len(r.json()) == 1
    assert (
        await client.get(ADMIN_CLAIMS, params={"limit": 0}, headers=ADMIN)
    ).status_code == 422


async def test_admin_delete_removes_and_404s_on_unknown(client, db_session):
    keep = (await _claim(client))["in_flight_claim_id"]
    cid = (await _claim(client))["in_flight_claim_id"]

    r = await client.delete(f"{ADMIN_CLAIMS}/{cid}", headers=ADMIN)
    assert r.status_code == 204
    assert await _claim_ids(db_session) == {keep}

    for unknown in (cid, str(uuid.uuid4()), "not-a-uuid"):
        r = await client.delete(f"{ADMIN_CLAIMS}/{unknown}", headers=ADMIN)
        assert r.status_code == 404, unknown
    assert await _claim_ids(db_session) == {keep}


async def test_admin_can_delete_an_expired_claim(client, db_session):
    cid = (await _claim(client))["in_flight_claim_id"]
    await _expire(db_session, cid)
    r = await client.delete(f"{ADMIN_CLAIMS}/{cid}", headers=ADMIN)
    assert r.status_code == 204
    assert await _claim_ids(db_session) == set()


# --- admin: prune ------------------------------------------------------------


async def test_prune_deletes_only_expired_and_dry_run_deletes_nothing(client, db_session):
    live = (await _claim(client, "MKPRUNEA"))["in_flight_claim_id"]
    beating = (await _claim(client, "MKPRUNEB"))["in_flight_claim_id"]
    await client.post(f"{CLAIMS}/{beating}/heartbeat", headers=USER)
    dead1 = (await _claim(client, "MKPRUNEA"))["in_flight_claim_id"]
    dead2 = (await _claim(client, "MKPRUNEC"))["in_flight_claim_id"]
    await _expire(db_session, dead1)
    await _expire(db_session, dead2)
    everything = {live, beating, dead1, dead2}
    pruned_before = _events("pruned")

    r = await client.post(PRUNE, json={"dry_run": True}, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json() == {"dry_run": True, "expired": 2, "deleted": 0}
    assert await _claim_ids(db_session) == everything
    assert _events("pruned") == pruned_before

    r = await client.post(PRUNE, json={"dry_run": False}, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json() == {"dry_run": False, "expired": 2, "deleted": 2}
    assert await _claim_ids(db_session) == {live, beating}
    assert _events("pruned") - pruned_before == 2

    # idempotent; the body is optional (the cron helper may send none)
    r = await client.post(PRUNE, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json() == {"dry_run": False, "expired": 0, "deleted": 0}
    assert await _claim_ids(db_session) == {live, beating}

    r = await client.post(PRUNE, json={"dryrun": True}, headers=ADMIN)
    assert r.status_code == 422  # extra="forbid": a typo must not prune for real


# --- admin: config overrides -------------------------------------------------


async def test_admin_config_round_trips_in_flight_keys(client, db_session):
    r = await client.get("/v1/admin/config", headers=ADMIN)
    assert r.json()["in_flight_max_age_hours"] == 24
    assert r.json()["in_flight_heartbeat_timeout_minutes"] == 60

    r = await client.put(
        "/v1/admin/config",
        json={"in_flight_max_age_hours": 2, "in_flight_heartbeat_timeout_minutes": 5},
        headers=ADMIN,
    )
    assert r.status_code == 200, r.text
    assert r.json()["in_flight_max_age_hours"] == 2
    assert r.json()["in_flight_heartbeat_timeout_minutes"] == 5
    r = await client.get("/v1/admin/config", headers=ADMIN)
    assert r.json()["in_flight_max_age_hours"] == 2
    assert r.json()["in_flight_heartbeat_timeout_minutes"] == 5

    # each key can be set on its own without disturbing the other
    r = await client.put(
        "/v1/admin/config", json={"in_flight_max_age_hours": 3}, headers=ADMIN
    )
    assert r.json()["in_flight_max_age_hours"] == 3
    assert r.json()["in_flight_heartbeat_timeout_minutes"] == 5

    # the override takes effect on the next claim and the next heartbeat
    j = await _claim(client)
    cid = j["in_flight_claim_id"]
    assert _dt(j["expires_at"]) - _dt(j["started_at"]) == timedelta(hours=3)
    assert await _seconds_left(db_session, cid) == 3 * 3600
    hb = await client.post(f"{CLAIMS}/{cid}/heartbeat", headers=USER)
    assert hb.json()["active"] is True
    assert await _seconds_left(db_session, cid) == 5 * 60


@pytest.mark.parametrize(
    "payload",
    [
        {"in_flight_max_age_hours": 0},
        {"in_flight_max_age_hours": -1},
        {"in_flight_heartbeat_timeout_minutes": 0},
    ],
)
async def test_admin_config_rejects_non_positive_in_flight_values(client, payload):
    r = await client.put("/v1/admin/config", json=payload, headers=ADMIN)
    assert r.status_code == 422


# --- logs --------------------------------------------------------------------


async def test_logs_never_carry_the_full_claim_id(client, db_session, caplog):
    caplog.set_level(logging.DEBUG, logger="af3cache")
    seq = "MKLOGGING"
    released = (await _claim(client, seq))["in_flight_claim_id"]
    closed = (await _claim(client, seq))["in_flight_claim_id"]
    mismatched = (await _claim(client, "MKLOGGINGOTHER"))["in_flight_claim_id"]
    await client.post(f"{CLAIMS}/{released}/heartbeat", headers=USER)
    await client.delete(f"{CLAIMS}/{released}", headers=USER)
    await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=closed),
        headers=USER,
    )
    await client.post(
        "/v1/uploads/request",
        json=_upload_body("MKLOGGINGTHIRD", in_flight_claim_id=mismatched),
        headers=USER,
    )
    await client.delete(f"{ADMIN_CLAIMS}/{mismatched}", headers=ADMIN)

    logged = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("af3cache")
    )
    assert closed[:8] in logged  # the service did log these events ...
    for cid in (released, closed, mismatched):
        assert cid not in logged  # ... but only ever the 8-char prefix


# --- exporter query ----------------------------------------------------------


async def test_exporter_in_flight_claims_query_runs(client, db_session):
    path = pathlib.Path(__file__).parent.parent / (
        "deploy/jetstream2/monitoring/postgres_queries.yaml"
    )
    spec = yaml.safe_load(path.read_text())["af3cache_in_flight_claims"]
    q = spec["query"]
    assert [next(iter(m)) for m in spec["metrics"]] == ["status", "state", "count"]

    assert (await db_session.execute(text(q))).all() == []  # empty table: no rows

    await _claim(client, "MKEXPORTA")
    await _claim(client, "MKEXPORTB")
    running = (await _claim(client, "MKEXPORTA"))["in_flight_claim_id"]
    await client.post(
        f"{CLAIMS}/{running}/heartbeat", json={"status": "running"}, headers=USER
    )
    expired = (await _claim(client, "MKEXPORTC"))["in_flight_claim_id"]
    await _expire(db_session, expired)
    expired_running = (await _claim(client, "MKEXPORTC"))["in_flight_claim_id"]
    await client.post(
        f"{CLAIMS}/{expired_running}/heartbeat", json={"status": "running"},
        headers=USER,
    )
    await _expire(db_session, expired_running)

    rows = {
        (r.status, r.state): r.count for r in (await db_session.execute(text(q))).all()
    }
    assert rows == {
        ("claimed", "open"): 2,
        ("running", "open"): 1,
        ("claimed", "expired"): 1,
        ("running", "expired"): 1,
    }


# --- migration 0021 ----------------------------------------------------------


async def test_migration_table_is_unlogged_with_rls(db_session):
    row = (
        await db_session.execute(
            text(
                "select relpersistence::text as persistence, relrowsecurity, "
                "reloptions from pg_class "
                "where oid = 'public.msa_in_flight_claims'::regclass"
            )
        )
    ).one()
    assert row.persistence == "u"  # UNLOGGED
    assert row.relrowsecurity is True
    assert "fillfactor=70" in row.reloptions
    assert "autovacuum_vacuum_scale_factor=0.05" in row.reloptions
    assert "autovacuum_analyze_scale_factor=0.05" in row.reloptions

    # RLS with no policy at all: deny by default for non-owner roles
    n_policies = (
        await db_session.execute(
            text("select count(*) from pg_policies "
                 "where schemaname = 'public' and tablename = 'msa_in_flight_claims'")
        )
    ).scalar_one()
    assert n_policies == 0


async def test_migration_indexes_and_constraints(db_session):
    # exactly one secondary index (seq_hash); expires_at is deliberately NOT
    # indexed so a heartbeat stays a HOT update
    idx = {
        r.indexname: r.indexdef
        for r in (
            await db_session.execute(
                text("select indexname, indexdef from pg_indexes "
                     "where schemaname = 'public' "
                     "and tablename = 'msa_in_flight_claims'")
            )
        ).all()
    }
    secondary = {k: v for k, v in idx.items() if not k.endswith("_pkey")}
    assert list(secondary) == ["msa_in_flight_claims_seq_hash_idx"]
    assert "(seq_hash)" in secondary["msa_in_flight_claims_seq_hash_idx"]
    assert len(idx) == 2

    # the link column on msa_ingestions: nullable uuid, no foreign key
    col = (
        await db_session.execute(
            text("select data_type, is_nullable from information_schema.columns "
                 "where table_schema = 'public' and table_name = 'msa_ingestions' "
                 "and column_name = 'in_flight_claim_id'")
        )
    ).one()
    assert (col.data_type, col.is_nullable) == ("uuid", "YES")
    fks = (
        await db_session.execute(
            text("select count(*) from pg_constraint "
                 "where contype = 'f' "
                 "and confrelid = 'public.msa_in_flight_claims'::regclass")
        )
    ).scalar_one()
    assert fks == 0


@pytest.mark.parametrize(
    "cols, vals",
    [
        ("seq_hash, db_version, expires_at", "'nothex', 'v1', now()"),
        ("seq_hash, db_version, status, expires_at",
         f"'{'a' * 64}', 'v1', 'done', now()"),
        ("seq_hash, expires_at", f"'{'a' * 64}', now()"),  # db_version not null
        ("seq_hash, db_version", f"'{'a' * 64}', 'v1'"),  # expires_at not null
    ],
)
async def test_migration_check_constraints(db_session, cols, vals):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.execute(
                text(f"insert into public.msa_in_flight_claims ({cols}) values ({vals})")
            )


# --- post-review hardening ----------------------------------------------------


async def test_lookup_breaker_skips_sql_after_a_failure(client, db_session, monkeypatch):
    seq = "MKBREAKER"
    await _claim(client, seq)
    monkeypatch.setattr(ifs, "_LOOKUP_SQL", "select * from public.no_such_in_flight_table")
    before = _errors("lookup")
    for _ in range(3):
        r = await client.post("/v1/query", json={"sequence": seq})
        assert r.status_code == 200
        assert r.json()["results"][0]["in_flight"] == []
    # one failure opened the breaker; the next two queries issued no in-flight SQL
    assert _errors("lookup") - before == 1

    # a healthy lookup is still skipped while the breaker is open ...
    monkeypatch.undo()
    r = await client.post("/v1/query", json={"sequence": seq})
    assert r.json()["results"][0]["in_flight"] == []
    # ... and resumes once it closes
    ifs.reset_lookup_breaker()
    r = await client.post("/v1/query", json={"sequence": seq})
    assert len(r.json()["results"][0]["in_flight"]) == 1


async def test_claims_per_sequence_are_capped(client, db_session, monkeypatch):
    monkeypatch.setattr(ifs, "MAX_CLAIMS_PER_SEQUENCE", 3)
    seq, other = "MKCAPPED", "MKCAPPEDOTHER"
    for _ in range(5):
        last = await _claim(client, seq)
    await _claim(client, other)
    assert len(last["others"]) == 3
    r = await client.post(
        "/v1/query", json={"seq_hashes": [sequence_hash(seq), sequence_hash(other)]}
    )
    by_hash = {x["seq_hash"]: x["in_flight"] for x in r.json()["results"]}
    # the cap is per sequence, so a flooded hash cannot crowd out another
    assert len(by_hash[sequence_hash(seq)]) == 3
    assert len(by_hash[sequence_hash(other)]) == 1


@pytest.mark.parametrize("junk", [12345, True, {"id": "x"}, ["a"], 1.5])
async def test_upload_request_non_string_claim_id_is_ignored(client, db_session, junk):
    r = await client.post(
        "/v1/uploads/request",
        json=_upload_body("MKNONSTRINGCLAIM", in_flight_claim_id=junk),
        headers=USER,
    )
    assert r.status_code == 200, r.text
    assert await _ingestion_claim_col(db_session, r.json()["ingestion_id"]) is None


async def test_upload_survives_a_failing_ingestion_link(client, db_session, monkeypatch):
    seq = "MKLINKFAILS"
    cid = (await _claim(client, seq))["in_flight_claim_id"]
    monkeypatch.setattr(
        ifs, "_LINK_INGESTION_SQL", "update public.no_such_in_flight_table set x = 1"
    )
    r = await client.post(
        "/v1/uploads/request", json=_upload_body(seq, in_flight_claim_id=cid),
        headers=USER,
    )
    assert r.status_code == 200, r.text
    assert await _ingestion_count(db_session, seq) == 1
    # delete + link share one savepoint: the claim is not half-closed
    assert await _claim_ids(db_session) == {cid}


@pytest.mark.parametrize("bad", ["not-a-number", "", "-5", "0", "99999999999999999999"])
async def test_bad_in_flight_override_never_fails_an_upload(client, db_session, bad):
    for key in ("in_flight_max_age_hours", "in_flight_heartbeat_timeout_minutes"):
        await db_session.execute(
            text("insert into public.app_settings(key, value) values (:k, :v)"),
            {"k": key, "v": bad},
        )
    r = await client.post(
        "/v1/uploads/request", json=_upload_body("MKBADOVERRIDE"), headers=USER
    )
    assert r.status_code == 200, r.text
    # and claims fall back to the env defaults (24 h)
    j = await _claim(client, "MKBADOVERRIDE")
    assert j["in_flight_claim_id"]
    left = await _seconds_left(db_session, j["in_flight_claim_id"])
    assert 23.9 * 3600 < left <= 24 * 3600


async def test_failure_logs_carry_no_bound_parameters(client, db_session, monkeypatch, caplog):
    monkeypatch.setattr(ifs, "_INSERT_SQL", ifs._INSERT_SQL.replace(
        "public.msa_in_flight_claims", "public.no_such_in_flight_table"))
    with caplog.at_level(logging.WARNING, logger="af3cache.in_flight"):
        r = await client.post(
            "/v1/in-flight/claims",
            json={"sequence": "MKLOGPARAMS", "db_version": "v1",
                  "requester": "secret-requester@example.org", "job_id": "secret-job-42"},
            headers=USER,
        )
    assert r.status_code == 200 and r.json()["in_flight_claim_id"] is None
    assert "in-flight claim failed" in caplog.text
    assert "secret-requester" not in caplog.text
    assert "secret-job-42" not in caplog.text


@pytest.mark.parametrize("field", ["seq_length", "expected_duration_seconds"])
async def test_claim_rejects_out_of_range_integers(client, field):
    body = {"seq_hash": "a" * 64, "db_version": "v1", field: 2**31}
    r = await client.post("/v1/in-flight/claims", json=body, headers=USER)
    assert r.status_code == 422
