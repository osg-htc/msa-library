"""GET /v1/uploads/{ingestion_id}: the completion verdict, read-only.

Same body as POST /v1/uploads/{id}/complete, but it changes nothing; and only
the uploader and admins may read it (anyone else: the 404 of an unknown id).
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from app.schemas.ingestion import PENDING_VERIFICATION_STATUS as PENDING_VERIFICATION
from tests import test_entry_visibility as vis
from tests.test_entry_visibility import ANON, KEY, SEQ, _a3m, _request

osdf_stub = vis.osdf_stub
people = vis.people


async def _get(client, iid, headers):
    return await client.get(f"/v1/uploads/{iid}", headers=headers)


async def _complete(client, iid, headers):
    return await client.post(f"/v1/uploads/{iid}/complete", headers=headers)


async def _db_row(db_session, iid):
    return tuple(
        (
            await db_session.execute(
                text(
                    "select status::text, updated_at, cache_entry_id, reject_reason "
                    "from public.msa_ingestions where id = :id"
                ),
                {"id": iid},
            )
        ).one()
    )


async def test_status_through_the_life_of_an_upload_and_it_changes_nothing(
    client, db_session, osdf_stub, inline_verifier, monkeypatch
):
    # Default harness policy: the API-key flow existing jobs use.
    submitted: list[str] = []
    real_submit = inline_verifier.submit

    async def spy_submit(ingestion_id, svc):
        submitted.append(ingestion_id)
        return await real_submit(ingestion_id, svc)

    monkeypatch.setattr(inline_verifier, "submit", spy_submit)

    req = await _request(client, KEY)
    iid = req["ingestion_id"]

    # pending: the object is even already there, and still nothing happens
    osdf_stub.objects[req["osdf_uri"]] = _a3m(SEQ)
    before = await _db_row(db_session, iid)
    for _ in range(2):
        r = await _get(client, iid, KEY)
        assert r.status_code == 200
        assert r.json() == {
            "ingestion_id": iid, "status": "pending", "reject_reason": None,
            "osdf_uri": req["osdf_uri"],
        }
    assert await _db_row(db_session, iid) == before
    assert submitted == []

    # completion reported and verified: GET now equals the stored verdict
    await _complete(client, iid, KEY)
    assert submitted == [iid]
    verdict = (await _complete(client, iid, KEY)).json()
    assert verdict["status"] == "available"
    assert (await _get(client, iid, KEY)).json() == verdict
    assert submitted == [iid]


async def test_status_while_verification_is_outstanding(client, db_session, osdf_stub):
    req = await _request(client, KEY)
    iid = req["ingestion_id"]
    first = await _complete(client, iid, KEY)  # object not fetchable: stays 'uploaded'
    assert first.json()["status"] == PENDING_VERIFICATION
    before = await _db_row(db_session, iid)
    assert before[0] == "uploaded"

    r = await _get(client, iid, KEY)
    assert r.json() == first.json()
    assert await _db_row(db_session, iid) == before


async def test_status_of_a_rejected_upload_matches_the_verdict(client, osdf_stub):
    req = await _request(client, KEY)
    iid = req["ingestion_id"]
    osdf_stub.objects[req["osdf_uri"]] = _a3m(SEQ, "-other-bytes")
    await _complete(client, iid, KEY)
    verdict = (await _complete(client, iid, KEY)).json()
    assert verdict["status"] == "rejected" and verdict["reject_reason"] == "sha256_mismatch"
    assert verdict["osdf_uri"] is None
    assert (await _get(client, iid, KEY)).json() == verdict


async def test_only_the_uploader_and_admins_may_read_it(client, people):
    unknown = str(uuid.uuid4())
    for visibility in ("private", None):
        req = await _request(
            client, people.alice, visibility=visibility,
            sequence=SEQ if visibility else vis.NEIGHBOUR,
        )
        iid = req["ingestion_id"]

        for headers in (people.alice, people.admin):
            r = await _get(client, iid, headers)
            assert r.status_code == 200 and r.json()["osdf_uri"] == req["osdf_uri"]

        for headers in (people.bob, KEY):
            r = await _get(client, iid, headers)
            missing = await _get(client, unknown, headers)
            assert r.status_code == missing.status_code == 404
            assert r.json()["error"]["code"] == "ingestion_not_found"
            assert r.content.replace(iid.encode(), b"X") == missing.content.replace(
                unknown.encode(), b"X"
            )
        # no credential (asking not to be sent into the device-login stream)
        assert (await _get(client, iid, {"X-AF3-Auth": "none"})).status_code == 401


async def test_an_api_key_upload_is_readable_by_key_callers_and_admins(client, people):
    req = await _request(client, KEY)
    iid = req["ingestion_id"]
    for headers in (KEY, people.admin):
        assert (await _get(client, iid, headers)).status_code == 200
    for headers in (people.alice, people.bob):
        assert (await _get(client, iid, headers)).status_code == 404


async def test_a_user_who_joined_a_shared_public_upload_is_not_its_uploader(client, people):
    mine = await _request(client, people.alice)
    joined = await _request(client, people.bob)  # same in-flight row
    assert joined["ingestion_id"] == mine["ingestion_id"]
    assert (await _get(client, mine["ingestion_id"], people.alice)).status_code == 200
    assert (await _get(client, mine["ingestion_id"], people.bob)).status_code == 404


async def test_unknown_and_malformed_ids(client):
    assert (await _get(client, str(uuid.uuid4()), KEY)).status_code == 404
    assert (await _get(client, "not-a-uuid", KEY)).status_code == 422
    # token auth disabled: uploads still need the key, as before
    assert (await _get(client, str(uuid.uuid4()), ANON)).status_code == 401
