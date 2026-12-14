"""Private entries: visible to their owner, and to nobody else, anywhere.

The rule under test is "someone else querying the same sequence gets the same
answer as if the private entry did not exist". So most tests take a response
BEFORE a private entry is created and compare the bytes AFTER, for a second
signed-in user, an API-key caller and an anonymous caller, on every path an
entry can surface through: exact query (v1, v2), similarity (the route and the
SQL that feeds the ephemeral, nightly and delta indexes), /v1/stats, the
upload-request "already cached" answer, in-flight reuse and /complete.

Uploads are driven end to end (request -> object in the stub OSDF ->
complete -> inline verify -> publish) under the shipped policy, enforcing,
against the fake CILogon.
"""

from __future__ import annotations

import hashlib
import importlib
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.hashing import sequence_hash
from app.main import app
from app.services.deps import get_osdf_client, get_similarity_service
from app.services.osdf_client import StubOsdfClient
from app.services.similarity.database import dump_active_targets, dump_delta_targets
from app.services.similarity.service import StubSimilarityService
from tests.fake_cilogon import ADMINS, ISSUER, USERS
from tests.similarity_fakes import hit

KEY = {"X-API-Key": "test-key"}
ANON: dict[str, str] = {}
SEQ = "MKTAYIAKQRQISFVKSHFSRQ"
NEIGHBOUR = "MKTAYIAKQRQISFVKSHFSRK"
DV = "uniref-2026-01"
COMMUNITY = "Community Contributed - Cached"


def _a3m(sequence: str, tag: str = "") -> bytes:
    return f">query{tag}\n{sequence}\n>UniRef100_h1\n{sequence}\n".encode()


@pytest.fixture
def osdf_stub():
    stub = StubOsdfClient()
    app.dependency_overrides[get_osdf_client] = lambda: stub
    yield stub
    app.dependency_overrides.pop(get_osdf_client, None)


@pytest.fixture
def sim_stub():
    s = StubSimilarityService()
    app.dependency_overrides[get_similarity_service] = lambda: s
    yield s
    app.dependency_overrides.pop(get_similarity_service, None)


@pytest.fixture
def people(install_auth, fake_cilogon):
    """The shipped policy, enforcing, and three signed-in callers."""
    install_auth()

    def _user(n: int, groups=(USERS,)) -> dict[str, str]:
        token = fake_cilogon.issue_token(
            list(groups),
            sub=f"http://cilogon.org/serverE/users/{n}",
            eppn=f"user{n}@example.edu",
            email=f"user{n}@example.edu",
        )
        return {"Authorization": f"Bearer {token}"}

    class People:
        alice = _user(1)
        bob = _user(2)
        admin = _user(9, groups=(USERS, ADMINS))
        alice_sub = "http://cilogon.org/serverE/users/1"
        bob_sub = "http://cilogon.org/serverE/users/2"

    return People


async def _request(client, headers, *, sequence=SEQ, visibility=None, tag="", expect=200):
    data = _a3m(sequence, tag)
    body = {
        "sequence": sequence,
        "db_version": DV,
        "declared_size_bytes": len(data),
        "declared_sha256": hashlib.sha256(data).hexdigest(),
    }
    if visibility is not None:
        body["visibility"] = visibility
    r = await client.post("/v1/uploads/request", json=body, headers=headers)
    assert r.status_code == expect, r.text
    return r.json()


async def _upload(client, osdf_stub, headers, *, sequence=SEQ, visibility=None, tag=""):
    """Request, put the object, complete (verified inline). Returns the
    upload-request body."""
    req = await _request(client, headers, sequence=sequence, visibility=visibility, tag=tag)
    osdf_stub.objects[req["osdf_uri"]] = _a3m(sequence, tag)
    r = await client.post(f"/v1/uploads/{req['ingestion_id']}/complete", headers=headers)
    assert r.status_code == 200, r.text
    return req


async def _query(client, headers, *, sequence=SEQ, path="/v1/query", **extra):
    r = await client.post(path, json={"sequence": sequence, **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r


async def _hits(client, headers, **kw):
    return (await _query(client, headers, **kw)).json()["results"][0]["hits"]


async def _entry_row(db_session, osdf_uri):
    return (
        await db_session.execute(
            text(
                "select id, visibility, owner_issuer, owner_sub, entry_id::text as entry_id, "
                "last_accessed_at from public.msa_cache_entries where osdf_uri = :u"
            ),
            {"u": osdf_uri},
        )
    ).one()


# --- the default: nothing changes for callers that send nothing new ---------------


async def test_upload_without_visibility_is_public_for_a_key_caller(
    client, db_session, osdf_stub
):
    # Default harness policy (`enabled: false`): the pre-OIDC API-key flow.
    req = await _upload(client, osdf_stub, KEY)
    assert req["visibility"] == "public"
    row = await _entry_row(db_session, req["osdf_uri"])
    assert (row.visibility, row.owner_issuer, row.owner_sub) == ("public", None, None)
    for headers in (KEY, ANON):
        (h,) = await _hits(client, headers)
        assert h["visibility"] == "public" and h["osdf_uri"] == req["osdf_uri"]
        assert h["entry_id"] == row.entry_id


async def test_upload_without_visibility_is_public_and_records_the_owner(
    client, db_session, osdf_stub, people
):
    req = await _upload(client, osdf_stub, people.alice)
    row = await _entry_row(db_session, req["osdf_uri"])
    assert (row.visibility, row.owner_issuer, row.owner_sub) == (
        "public", ISSUER, people.alice_sub,
    )
    ing = (
        await db_session.execute(
            text(
                "select visibility, owner_issuer, owner_sub from public.msa_ingestions "
                "where id = :id"
            ),
            {"id": req["ingestion_id"]},
        )
    ).one()
    assert tuple(ing) == ("public", ISSUER, people.alice_sub)
    for headers in (people.alice, people.bob, KEY, ANON):
        (h,) = await _hits(client, headers)
        assert h["visibility"] == "public"


# --- exact query -------------------------------------------------------------------


async def test_private_entry_is_returned_to_its_owner_only(
    client, db_session, osdf_stub, people
):
    others = {"bob": people.bob, "key": KEY, "anon": ANON, "admin": people.admin}
    before = {k: (await _query(client, h)).content for k, h in others.items()}
    before_v2 = (await _query(client, people.bob, path="/v2/query")).content

    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    assert req["visibility"] == "private"
    row = await _entry_row(db_session, req["osdf_uri"])
    assert (row.visibility, row.owner_sub) == ("private", people.alice_sub)

    (h,) = await _hits(client, people.alice)
    assert h["visibility"] == "private"
    assert h["entry_id"] == row.entry_id
    assert h["osdf_uri"] == req["osdf_uri"]
    (h2,) = await _hits(client, people.alice, path="/v2/query")
    assert h2["visibility"] == "private" and h2["entry_id"] == row.entry_id

    for k, headers in others.items():
        assert (await _query(client, headers)).content == before[k], k
    assert (await _query(client, people.bob, path="/v2/query")).content == before_v2
    # by hash, too
    r = await client.post(
        "/v1/query", json={"seq_hashes": [sequence_hash(SEQ)]}, headers=people.bob
    )
    assert r.json()["results"][0] == {
        "seq_hash": sequence_hash(SEQ), "found": False, "hits": [], "in_flight": [],
    }


async def test_private_and_public_copies_of_one_sequence_coexist(
    client, db_session, osdf_stub, people
):
    """Alice holds it privately; Bob then uploads it publicly. Bob's upload
    behaves as if Alice's did not exist, and both entries live on."""
    mine = await _upload(client, osdf_stub, people.alice, visibility="private", tag="-a")
    theirs = await _upload(client, osdf_stub, people.bob, tag="-b")
    assert theirs["ingestion_id"] != mine["ingestion_id"]
    assert theirs["osdf_uri"] != mine["osdf_uri"]

    alice_hits = await _hits(client, people.alice)
    assert {(h["visibility"], h["osdf_uri"]) for h in alice_hits} == {
        ("private", mine["osdf_uri"]), ("public", theirs["osdf_uri"]),
    }
    for headers in (people.bob, KEY, ANON):
        (h,) = await _hits(client, headers)
        assert (h["visibility"], h["osdf_uri"]) == ("public", theirs["osdf_uri"])
    # each object kept its own content
    shas = {h["osdf_uri"]: h["a3m_sha256"] for h in alice_hits}
    assert shas[mine["osdf_uri"]] == hashlib.sha256(_a3m(SEQ, "-a")).hexdigest()
    assert shas[theirs["osdf_uri"]] == hashlib.sha256(_a3m(SEQ, "-b")).hexdigest()


async def test_two_users_can_each_hold_the_same_sequence_privately(
    client, osdf_stub, people
):
    a = await _upload(client, osdf_stub, people.alice, visibility="private", tag="-a")
    b = await _upload(client, osdf_stub, people.bob, visibility="private", tag="-b")
    assert [h["osdf_uri"] for h in await _hits(client, people.alice)] == [a["osdf_uri"]]
    assert [h["osdf_uri"] for h in await _hits(client, people.bob)] == [b["osdf_uri"]]
    assert await _hits(client, ANON) == []


async def test_a_strangers_query_does_not_keep_a_private_entry_alive(
    client, db_session, osdf_stub, people
):
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    await db_session.execute(
        text(
            "update public.msa_cache_entries set last_accessed_at = now() - interval '3 days' "
            "where osdf_uri = :u"
        ),
        {"u": req["osdf_uri"]},
    )
    old = (await _entry_row(db_session, req["osdf_uri"])).last_accessed_at
    await _upload(client, osdf_stub, people.bob, tag="-b")  # a public twin to hit
    for headers in (people.bob, KEY, ANON):
        assert len(await _hits(client, headers)) == 1
    assert (await _entry_row(db_session, req["osdf_uri"])).last_accessed_at == old
    assert len(await _hits(client, people.alice)) == 2
    assert (await _entry_row(db_session, req["osdf_uri"])).last_accessed_at > old


# --- similarity --------------------------------------------------------------------


async def test_private_sequence_is_never_a_neighbour_hit(
    client, osdf_stub, sim_stub, people
):
    """Even if an index somehow returned the private sequence's hash, the
    entry lookup drops it for everyone but the owner."""
    await _upload(client, osdf_stub, people.alice, sequence=NEIGHBOUR, visibility="private")
    sim_stub.hits = [hit(sequence_hash(NEIGHBOUR))]
    r = await _query(client, people.bob, path="/v2/query", similarity_search=True)
    assert r.json()["results"][0] == {
        "seq_hash": sequence_hash(SEQ), "found": False, "hits": [], "in_flight": [],
    }


async def test_similarity_index_dumps_exclude_private_sequences(
    client, db_session, osdf_stub, people, tmp_path
):
    """The SQL behind the ephemeral and nightly dumps and the delta refresh:
    a sequence held only privately is not a target; it becomes one when a
    public entry for it exists."""
    public_seq = "MKTAYIAKQRQISFVKSHFSRA"
    await _upload(client, osdf_stub, people.bob, sequence=public_seq)
    await _upload(client, osdf_stub, people.alice, sequence=NEIGHBOUR, visibility="private")

    async def dumped(delta: bool) -> set[str]:
        path = tmp_path / f"{uuid.uuid4().hex}.fa"
        if delta:
            # everything counts as "new since the nightly"
            since = (
                await db_session.execute(text("select now() - interval '1 day'"))
            ).scalar_one()
            await dump_delta_targets(db_session, path, hwm=0, since=since)
        else:
            await dump_active_targets(db_session, path)
        return {ln[1:] for ln in path.read_text().splitlines() if ln.startswith(">")}

    for delta in (False, True):
        hashes = await dumped(delta)
        assert sequence_hash(public_seq) in hashes
        assert sequence_hash(NEIGHBOUR) not in hashes

    await _upload(client, osdf_stub, people.bob, sequence=NEIGHBOUR, tag="-pub")
    for delta in (False, True):
        assert sequence_hash(NEIGHBOUR) in await dumped(delta)


# --- stats -------------------------------------------------------------------------


async def test_stats_do_not_move_for_a_private_entry(client, osdf_stub, people):
    await _upload(client, osdf_stub, people.bob, sequence=NEIGHBOUR)

    async def counts():
        d = (await client.get("/v1/stats")).json()["data"]
        return {k: d[k] for k in (
            "alignmentsCached", "uniqueProteins", "species", "communityContributed",
            "osgGenerated",
        )}

    before = await counts()
    assert before["alignmentsCached"] >= 1 and before["uniqueProteins"] >= 1
    await _upload(client, osdf_stub, people.alice, visibility="private")
    assert await counts() == before
    await _upload(client, osdf_stub, people.bob, tag="-b")
    after = await counts()
    assert after["alignmentsCached"] == before["alignmentsCached"] + 1
    assert after["uniqueProteins"] == before["uniqueProteins"] + 1


# --- upload request ----------------------------------------------------------------


async def test_already_cached_only_for_an_entry_the_caller_can_see(
    client, osdf_stub, people
):
    mine = await _upload(client, osdf_stub, people.alice, visibility="private")

    # Bob and a key caller: as if nothing were cached.
    for headers in (people.bob, KEY):
        req = await _request(client, headers)
        assert req["osdf_uri"] != mine["osdf_uri"]

    # Alice is told about her own entry, whichever visibility she asks for.
    for visibility in (None, "private"):
        r = await _request(client, people.alice, visibility=visibility, expect=409)
        err = r["error"]
        assert err["code"] == "already_cached"
        assert err["osdf_uri"] == mine["osdf_uri"] and err["visibility"] == "private"
        assert err["entry_id"]


async def test_already_cached_for_a_public_entry_is_unchanged(client, osdf_stub, people):
    theirs = await _upload(client, osdf_stub, people.bob)
    for headers, visibility in ((people.alice, None), (people.alice, "private"), (KEY, None)):
        r = await _request(client, headers, visibility=visibility, expect=409)
        assert r["error"]["osdf_uri"] == theirs["osdf_uri"]
        assert r["error"]["visibility"] == "public"


async def test_in_flight_private_upload_is_reused_by_its_owner_only(
    client, db_session, people
):
    mine = await _request(client, people.alice, visibility="private")
    again = await _request(client, people.alice, visibility="private")
    assert again["ingestion_id"] == mine["ingestion_id"]
    assert again["osdf_uri"] == mine["osdf_uri"]

    bob_private = await _request(client, people.bob, visibility="private")
    bob_public = await _request(client, people.bob)
    key_public = await _request(client, KEY)
    alice_public = await _request(client, people.alice)
    ids = {mine["ingestion_id"], bob_private["ingestion_id"], bob_public["ingestion_id"]}
    assert len(ids) == 3
    # public in-flight rows are shared, as before
    assert key_public["ingestion_id"] == bob_public["ingestion_id"]
    assert alice_public["ingestion_id"] == bob_public["ingestion_id"]
    uris = {mine["osdf_uri"], bob_private["osdf_uri"], bob_public["osdf_uri"]}
    assert len(uris) == 3


async def test_private_needs_a_user_identity(client, people):
    r = await _request(client, KEY, visibility="private", expect=400)
    assert r["error"]["code"] == "private_requires_identity"


async def test_private_needs_a_user_identity_with_token_auth_disabled(client):
    # `enabled: false`: no token is ever looked up, so nobody has an identity.
    r = await _request(client, KEY, visibility="private", expect=400)
    assert r["error"]["code"] == "private_requires_identity"


async def test_unknown_visibility_is_rejected(client, people):
    await _request(client, people.alice, visibility="secret", expect=422)


async def test_private_upload_refused_when_object_names_are_guessable(
    client, db_session, people
):
    from app.core.config import get_settings
    from app.services.settings_service import SettingsService

    await SettingsService(db_session, get_settings()).set(
        "osdf_namespace_template", "osdf:///af3-msa-library/by-hash/{seq_hash}.a3m", "test"
    )
    r = await _request(client, people.alice, visibility="private", expect=503)
    assert r["error"]["code"] == "private_uploads_unavailable"
    await _request(client, people.alice)  # public uploads are unaffected


# --- /complete ---------------------------------------------------------------------


async def test_complete_on_a_private_upload_answers_owner_and_admin_only(
    client, osdf_stub, people
):
    req = await _request(client, people.alice, visibility="private")
    iid = req["ingestion_id"]
    unknown = str(uuid.uuid4())

    for headers in (people.bob, KEY):
        r = await client.post(f"/v1/uploads/{iid}/complete", headers=headers)
        missing = await client.post(f"/v1/uploads/{unknown}/complete", headers=headers)
        assert r.status_code == missing.status_code == 404
        assert r.json()["error"]["code"] == "ingestion_not_found"
        assert r.content.replace(iid.encode(), b"X") == missing.content.replace(
            unknown.encode(), b"X"
        )

    osdf_stub.objects[req["osdf_uri"]] = _a3m(SEQ)
    r = await client.post(f"/v1/uploads/{iid}/complete", headers=people.alice)
    assert r.status_code == 200 and r.json()["osdf_uri"] == req["osdf_uri"]

    # the stored verdict: still owner and admins only
    for headers in (people.bob, KEY):
        r = await client.post(f"/v1/uploads/{iid}/complete", headers=headers)
        assert r.status_code == 404
    # (the shipped policy does not admit the admin key to /v1/uploads at all)
    for headers in (people.alice, people.admin):
        r = await client.post(f"/v1/uploads/{iid}/complete", headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "available"


async def test_complete_on_a_public_upload_is_unchanged(client, osdf_stub, people):
    req = await _request(client, people.alice)
    osdf_stub.objects[req["osdf_uri"]] = _a3m(SEQ)
    # another admitted caller may complete a shared public upload, as before
    r = await client.post(f"/v1/uploads/{req['ingestion_id']}/complete", headers=KEY)
    assert r.status_code == 200
    r = await client.post(f"/v1/uploads/{req['ingestion_id']}/complete", headers=people.bob)
    assert r.json()["status"] == "available"


# --- schema ------------------------------------------------------------------------


async def test_legacy_view_and_anon_role_see_public_entries_only(
    client, db_session, osdf_stub, people
):
    private = await _upload(client, osdf_stub, people.alice, visibility="private")
    public = await _upload(client, osdf_stub, people.bob, sequence=NEIGHBOUR)

    uris = set(
        (await db_session.execute(text("select osdf_uri from public.msa_cache_lookup"))).scalars()
    )
    assert public["osdf_uri"] in uris and private["osdf_uri"] not in uris

    await db_session.execute(text("set local role anon"))
    try:
        uris = set(
            (
                await db_session.execute(text("select osdf_uri from public.msa_cache_entries"))
            ).scalars()
        )
        hashes = set(
            (
                await db_session.execute(text("select seq_hash from public.msa_sequences"))
            ).scalars()
        )
    finally:
        await db_session.execute(text("reset role"))
    assert public["osdf_uri"] in uris and private["osdf_uri"] not in uris
    assert sequence_hash(NEIGHBOUR) in hashes and sequence_hash(SEQ) not in hashes


async def test_a_private_entry_must_have_an_owner(db_session):
    from tests.test_query import _seed_sequence

    _, sid = await _seed_sequence(db_session, SEQ)
    with pytest.raises(DBAPIError, match="private_owner_check"):
        await db_session.execute(
            text(
                "insert into public.msa_cache_entries "
                "(sequence_id, source, db_version, osdf_uri, visibility) "
                "values (:sid, 'OSG-Generated', 'db1', 'osdf:///x.a3m', 'private')"
            ),
            {"sid": sid},
        )


async def test_downgrade_refuses_while_private_rows_exist(
    client, db_session, osdf_stub, people
):
    mig = importlib.import_module("migrations.versions.0019_entry_visibility_ownership")
    await db_session.execute(text(mig._DOWNGRADE_GUARD))  # nothing private: passes
    await _upload(client, osdf_stub, people.alice, visibility="private")
    with pytest.raises(DBAPIError, match="refusing to downgrade 0019"):
        async with db_session.begin_nested():
            await db_session.execute(text(mig._DOWNGRADE_GUARD))


async def test_bulk_ingest_sql_upserts_against_the_public_key(db_session):
    """scripts/bulk_ingest_sql.py writes msa_cache_entries directly; its ON
    CONFLICT target has to name the public unique index."""
    from scripts.bulk_ingest_sql import emit_block

    kw = dict(
        seq_hash=sequence_hash(SEQ), sequence=SEQ, seq_length=len(SEQ),
        molecule_type="protein", source="OSG-Generated", db_version="db1",
        size_bytes=10, file_sha256="a" * 64,
    )
    for uri in ("osdf:///one.a3m", "osdf:///two.a3m"):
        for stmt in emit_block(osdf_uri=uri, **kw).split(";\n"):
            if stmt.strip():
                await db_session.execute(text(stmt.replace(":", r"\:")))
    rows = (
        await db_session.execute(
            text(
                "select e.osdf_uri, e.visibility from public.msa_cache_entries e "
                "join public.msa_sequences s on s.id = e.sequence_id where s.seq_hash = :h"
            ),
            {"h": sequence_hash(SEQ)},
        )
    ).all()
    assert [tuple(r) for r in rows] == [("osdf:///two.a3m", "public")]
