"""GET /v1/user/contributions: the caller's own uploads, newest first.

Includes uploads still being verified and rejected ones; never shows another
user's upload, public or private; cursor-paginated.
"""

from __future__ import annotations

from sqlalchemy import text

from app.core.hashing import sequence_hash
from tests import test_entry_visibility as vis
from tests.fake_cilogon import MEMBERS_ALL
from tests.test_entries import _entry_id, _patch
from tests.test_entry_visibility import ANON, DV, KEY, _a3m, _request, _upload

osdf_stub = vis.osdf_stub
people = vis.people

URL = "/v1/user/contributions"
SEQS = [f"MKTAYIAKQRQISFVKSHFSR{c}" for c in "ACDEFGHIKL"]


async def _list(client, headers, **params):
    r = await client.get(URL, headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _age(db_session, ingestion_id, minutes):
    """Tests run in one transaction, where now() never moves: give a row its
    own created_at."""
    await db_session.execute(
        text(
            "update public.msa_ingestions set created_at = now() - make_interval(mins => :m) "
            "where id = :id"
        ),
        {"m": minutes, "id": ingestion_id},
    )


async def test_lists_every_state_of_the_callers_uploads_newest_first(
    client, db_session, osdf_stub, people
):
    private = await _upload(client, osdf_stub, people.alice, sequence=SEQS[0],
                            visibility="private")
    public = await _upload(client, osdf_stub, people.alice, sequence=SEQS[1])
    # rejected: the object's bytes do not match the declared sha
    rejected = await _request(client, people.alice, sequence=SEQS[2])
    osdf_stub.objects[rejected["osdf_uri"]] = _a3m(SEQS[2], "-other-bytes")
    await client.post(f"/v1/uploads/{rejected['ingestion_id']}/complete", headers=people.alice)
    # uploaded: completion reported, the object cannot be fetched yet
    uploaded = await _request(client, people.alice, sequence=SEQS[3])
    await client.post(f"/v1/uploads/{uploaded['ingestion_id']}/complete", headers=people.alice)
    # pending: token issued, nothing reported
    pending = await _request(client, people.alice, sequence=SEQS[4], visibility="private")

    order = [pending, uploaded, rejected, public, private]  # newest first
    for age, req in enumerate(order):
        await _age(db_session, req["ingestion_id"], age)

    body = await _list(client, people.alice)
    assert body["next_cursor"] is None
    items = body["items"]
    assert [i["ingestion_id"] for i in items] == [r["ingestion_id"] for r in order]
    assert [i["status"] for i in items] == [
        "pending", "uploaded", "rejected", "available", "available",
    ]
    assert [i["visibility"] for i in items] == [
        "private", "public", "public", "public", "private",
    ]
    assert [i["reject_reason"] for i in items] == [None, None, "sha256_mismatch", None, None]
    for i, seq in zip(items, [SEQS[4], SEQS[3], SEQS[2], SEQS[1], SEQS[0]], strict=True):
        assert i["seq_hash"] == sequence_hash(seq)
        assert i["db_version"] == DV and i["seq_length"] == len(seq)
        assert i["source"] == "Community Contributed - Cached"
        assert i["created_at"]

    # entry fields: only once published
    for i in items[:3]:
        assert all(i[k] is None for k in (
            "entry_id", "osdf_uri", "species", "query_name", "a3m_size_bytes", "n_sequences",
        ))
    for i, req, seq in ((items[3], public, SEQS[1]), (items[4], private, SEQS[0])):
        assert i["osdf_uri"] == req["osdf_uri"]
        assert i["entry_id"] == await _entry_id_for(client, people.alice, seq, req["osdf_uri"])
        assert i["a3m_size_bytes"] == len(_a3m(seq)) and i["n_sequences"] == 2
        assert i["species"] == i["query_name"] == "Pending Classification"


async def _entry_id_for(client, headers, sequence, osdf_uri):
    hits = await vis._hits(client, headers, sequence=sequence)
    return next(h["entry_id"] for h in hits if h["osdf_uri"] == osdf_uri)


async def test_a_second_user_sees_none_of_it(client, osdf_stub, people):
    theirs = await _upload(client, osdf_stub, people.bob, sequence=SEQS[5])
    before = (await client.get(URL, headers=people.bob)).content

    mine = [
        await _upload(client, osdf_stub, people.alice, sequence=SEQS[0], visibility="private"),
        await _upload(client, osdf_stub, people.alice, sequence=SEQS[1]),
        await _request(client, people.alice, sequence=SEQS[2], visibility="private"),
    ]

    after = await client.get(URL, headers=people.bob)
    assert after.content == before
    assert [i["ingestion_id"] for i in after.json()["items"]] == [theirs["ingestion_id"]]
    for req in mine:
        assert req["ingestion_id"].encode() not in after.content
        assert req["osdf_uri"].encode() not in after.content
    # an admin has no view of other people's contributions here either
    assert (await _list(client, people.admin))["items"] == []
    assert len((await _list(client, people.alice))["items"]) == 3


async def test_uploads_without_an_owner_are_nobodys(client, osdf_stub, people):
    await _upload(client, osdf_stub, KEY, sequence=SEQS[0])  # API key: no owner
    for headers in (people.alice, people.bob, people.admin):
        assert (await _list(client, headers))["items"] == []


async def test_needs_a_signed_in_user(client, people, fake_cilogon):
    assert (await client.get(URL, headers=KEY)).status_code == 403  # tokens only
    assert (await client.get(URL, headers=ANON)).status_code == 401
    # any valid token will do: a member who went inactive still sees their own
    inactive = fake_cilogon.issue_token(
        [MEMBERS_ALL], sub="http://cilogon.org/serverE/users/77", eppn="gone@example.edu"
    )
    body = await _list(client, {"Authorization": f"Bearer {inactive}"})
    assert body == {"items": [], "next_cursor": None}


async def test_needs_a_signed_in_user_with_token_auth_disabled(client):
    # `enabled: false`: nobody has an identity, so there is nobody to list for
    for headers in (KEY, ANON):
        r = await client.get(URL, headers=headers)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"


async def test_cursor_pagination_walks_everything_once(client, db_session, people):
    reqs = [await _request(client, people.alice, sequence=s) for s in SEQS[:5]]
    for age, req in enumerate(reqs):
        # two rows share a timestamp: the id breaks the tie
        await _age(db_session, req["ingestion_id"], age // 2)

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        body = await _list(client, people.alice, **params)
        seen += [i["ingestion_id"] for i in body["items"]]
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
        assert len(body["items"]) == 2
    assert pages == 3
    assert sorted(seen) == sorted(r["ingestion_id"] for r in reqs) and len(set(seen)) == 5
    assert seen == [i["ingestion_id"] for i in (await _list(client, people.alice))["items"]]

    # a cursor is only a position: it shows another user nothing
    first = await _list(client, people.alice, limit=2)
    assert (await _list(client, people.bob, cursor=first["next_cursor"]))["items"] == []


async def test_bad_paging_arguments(client, people):
    r = await client.get(URL, headers=people.alice, params={"cursor": "not-a-cursor"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_cursor"
    for limit in (0, 201, "x"):
        r = await client.get(URL, headers=people.alice, params={"limit": limit})
        assert r.status_code == 422


async def test_visibility_follows_the_entry(client, osdf_stub, people):
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    assert (await _list(client, people.alice))["items"][0]["visibility"] == "private"
    assert (await _patch(client, eid, people.alice)).status_code == 200
    (item,) = (await _list(client, people.alice))["items"]
    assert item["visibility"] == "public" and item["entry_id"] == eid


async def test_entry_fields_vanish_when_the_entry_holds_someone_elses_file(
    client, db_session, osdf_stub, people
):
    """Alice's public entry goes stale and Bob re-uploads the same sequence:
    the entry row now points at Bob's object, which is not Alice's
    contribution."""
    mine = await _upload(client, osdf_stub, people.alice, tag="-a")
    await db_session.execute(
        text("update public.msa_cache_entries set status = 'stale', stale_since = now() "
             "where osdf_uri = :u"),
        {"u": mine["osdf_uri"]},
    )
    theirs = await _upload(client, osdf_stub, people.bob, tag="-b")

    (a,) = (await _list(client, people.alice))["items"]
    assert a["status"] == "available"
    assert a["osdf_uri"] is None and a["entry_id"] is None
    (b,) = (await _list(client, people.bob))["items"]
    assert b["osdf_uri"] == theirs["osdf_uri"]
    assert b["a3m_size_bytes"] == len(_a3m(vis.SEQ, "-b"))
