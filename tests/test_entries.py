"""PATCH /v1/entries/{entry_id}: the owner makes a private entry public.

Also the rule every /v1/entries route follows: an unknown id and the id of an
entry the caller may not read get the same 404.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from app.core.hashing import sequence_hash
from app.services.similarity.database import dump_delta_targets
from tests import test_entry_visibility as vis
from tests.test_entry_visibility import ANON, KEY, SEQ, _hits, _upload

# the same fixtures as the visibility tests
osdf_stub = vis.osdf_stub
people = vis.people


async def _entry_id(client, headers, osdf_uri) -> str:
    (h,) = [h for h in await _hits(client, headers) if h["osdf_uri"] == osdf_uri]
    return h["entry_id"]


async def _patch(client, entry_id, headers, visibility="public"):
    return await client.patch(
        f"/v1/entries/{entry_id}", json={"visibility": visibility}, headers=headers
    )


async def test_owner_makes_a_private_entry_public(
    client, db_session, osdf_stub, people, tmp_path
):
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    assert await _hits(client, people.bob) == []

    r = await _patch(client, eid, people.alice)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["visibility"] == "public" and body["entry_id"] == eid
    assert body["osdf_uri"] == req["osdf_uri"] and body["seq_hash"] == sequence_hash(SEQ)

    for headers in (people.alice, people.bob, KEY, ANON):
        (h,) = await _hits(client, headers)
        assert (h["entry_id"], h["visibility"]) == (eid, "public")
    # the upload record follows its entry
    assert (
        await db_session.execute(
            text("select visibility from public.msa_ingestions where id = :id"),
            {"id": req["ingestion_id"]},
        )
    ).scalar_one() == "public"
    # and the sequence is picked up by the next delta refresh
    fasta = tmp_path / "delta.fa"
    since = (await db_session.execute(text("select now() - interval '1 second'"))).scalar_one()
    await dump_delta_targets(db_session, fasta, hwm=10**12, since=since)
    assert f">{sequence_hash(SEQ)}" in fasta.read_text()

    again = await _patch(client, eid, people.alice)  # idempotent
    assert again.status_code == 200 and again.json() == body


async def test_other_callers_get_the_same_answer_as_for_an_unknown_id(
    client, osdf_stub, people
):
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    unknown = str(uuid.uuid4())

    for headers, status in ((people.bob, 404), (people.admin, 404), (KEY, 403), (ANON, 401)):
        r = await _patch(client, eid, headers)
        missing = await _patch(client, unknown, headers)
        assert r.status_code == missing.status_code == status, r.text
        assert r.content.replace(eid.encode(), b"X") == missing.content.replace(
            unknown.encode(), b"X"
        )
    assert (await _patch(client, eid, people.bob)).json()["error"]["code"] == "entry_not_found"
    (h,) = await _hits(client, people.alice)
    assert h["visibility"] == "private"  # nothing changed


async def test_visibility_only_moves_to_public(client, osdf_stub, people):
    req = await _upload(client, osdf_stub, people.alice)  # public, owned by alice
    eid = await _entry_id(client, people.alice, req["osdf_uri"])

    r = await _patch(client, eid, people.alice, "private")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "visibility_change_not_allowed"

    # a reader who is not the owner cannot change it either way
    for visibility in ("public", "private"):
        r = await _patch(client, eid, people.bob, visibility)
        assert r.status_code == 403 and r.json()["error"]["code"] == "not_entry_owner"

    (h,) = await _hits(client, ANON)
    assert h["visibility"] == "public"


async def test_private_to_private_is_a_no_op(client, osdf_stub, people):
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    r = await _patch(client, eid, people.alice, "private")
    assert r.status_code == 200 and r.json()["visibility"] == "private"


async def test_public_twin_blocks_making_public(client, osdf_stub, people):
    mine = await _upload(client, osdf_stub, people.alice, visibility="private", tag="-a")
    theirs = await _upload(client, osdf_stub, people.bob, tag="-b")
    eid = await _entry_id(client, people.alice, mine["osdf_uri"])

    r = await _patch(client, eid, people.alice)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "already_cached"
    assert err["osdf_uri"] == theirs["osdf_uri"] and err["visibility"] == "public"
    assert err["entry_id"] == await _entry_id(client, people.bob, theirs["osdf_uri"])

    assert {h["visibility"] for h in await _hits(client, people.alice)} == {"private", "public"}
    assert [h["osdf_uri"] for h in await _hits(client, people.bob)] == [theirs["osdf_uri"]]


async def test_malformed_ids_and_bodies_are_rejected(client, people):
    assert (await _patch(client, "not-a-uuid", people.alice)).status_code == 422
    r = await client.patch(
        f"/v1/entries/{uuid.uuid4()}", json={"visibility": "secret"}, headers=people.alice
    )
    assert r.status_code == 422


async def test_with_token_auth_disabled_nobody_owns_anything(client, osdf_stub):
    # `enabled: false` (the default harness policy): no caller has an identity.
    req = await _upload(client, osdf_stub, KEY)
    eid = await _entry_id(client, KEY, req["osdf_uri"])
    for headers in (KEY, ANON):
        r = await _patch(client, eid, headers)
        assert r.status_code == 403 and r.json()["error"]["code"] == "not_entry_owner"
    assert (await _patch(client, str(uuid.uuid4()), ANON)).status_code == 404
