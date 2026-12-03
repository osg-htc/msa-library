"""Similarity search and private entries.

A caller who may read a private entry gets it as a similar hit on the same
terms as a public one. Everyone else gets, byte for byte, the response they
got before the private entry existed, even when the private sequence would
have ranked first and the public hits already fill the cap.

The route runs the REAL SimilarityService (dump from Postgres, per-request
workdir, ranking, cap) over the fake `mmseqs` of tests/similarity_fakes.py,
which answers with fixed rows per target database. The fake cannot tell what
a target contains, so what these tests pin is which targets are built and
searched for whom, and what was dumped into them. tests/
test_similarity_integration.py repeats the core cases against a real binary.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from app.core.hashing import sequence_hash
from app.main import app
from app.services.deps import get_similarity_service
from app.services.entry_access import NO_VIEWER, Viewer
from app.services.similarity.database import (
    dump_active_targets,
    dump_delta_targets,
    dump_private_targets,
)
from app.services.similarity.service import SimilarityRuntime, SimilarityService
from tests import test_entry_visibility as vis
from tests.fake_cilogon import ISSUER, USERS, base_auth_doc
from tests.similarity_fakes import argv_lines, fake_mmseqs, m8_row, make_config
from tests.test_entries import _patch
from tests.test_entry_visibility import ANON, KEY, _upload
from tests.test_query import _seed_entry, _seed_sequence
from tests.test_similarity_service import _publish

osdf_stub = vis.osdf_stub

QUERY = "MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQAPILSRVGDGTQDNLSGAEKAVQVKVKALPDAQFEVVHSLAKWKR"
PUBLIC = [QUERY[:-1] + c for c in "ACDEF"]  # five public neighbours: the cap
PRIVATE = QUERY[:-2] + "WW"  # alice's private neighbour
PRIVATE_DB = "privateTargetDB"
SUB = "http://cilogon.org/serverE/users/{}"


def _fasta_hashes(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {ln[1:] for ln in path.read_text().splitlines() if ln.startswith(">")}


@pytest.fixture
def callers(install_auth, fake_cilogon):
    """The shipped policy, enforcing, with /v2/query also open to API keys and
    anonymous callers so their view can be compared too."""
    doc = base_auth_doc()
    v2 = next(r for r in doc["routes"] if r["match"]["path"] == "/v2/query")
    v2["tiers"][0]["credentials"] = ["bearer", "device", "api_key"]
    v2["tiers"].append({"who": "anonymous"})
    v2["on_no_credential"] = "anonymous"
    install_auth(doc)

    def _user(n: int) -> dict[str, str]:
        token = fake_cilogon.issue_token(
            [USERS], sub=SUB.format(n), eppn=f"user{n}@example.edu",
            email=f"user{n}@example.edu",
        )
        return {"Authorization": f"Bearer {token}"}

    class Callers:
        alice = _user(1)
        bob = _user(2)

    return Callers


@pytest.fixture(params=["ephemeral", "snapshot"])
def search(request, tmp_path, db_session):
    """Install the real service over the fake binary in one of the two modes.

    Public target(s) answer with `search.public_m8`, the private target with
    `search.private_m8` (both rewritable mid-test). `search.copies` holds the
    FASTA every target was built from, named after the target."""
    mode = request.param
    copies = tmp_path / "copies"
    needle = "nightly-build-" if mode == "snapshot" else "/targetDB"
    binary, log = fake_mmseqs(
        tmp_path, m8_by_target={PRIVATE_DB: "", needle: ""}, fasta_copy_dir=copies
    )
    cfg = make_config(binary, tmp_path, db_mode=mode, ephemeral_index=False)
    if mode == "snapshot":
        _publish(tmp_path / "db", "nightly", "nightly-build-20260901T020000Z-DB", count=5)
    rt = SimilarityRuntime(cfg)
    app.dependency_overrides[get_similarity_service] = lambda: SimilarityService(db_session, rt)

    class Search:
        pass

    s = Search()
    s.mode = mode
    s.log = log
    s.copies = copies
    s.private_m8 = tmp_path / "mmseqs.m8" / "t0.m8"
    s.public_m8 = tmp_path / "mmseqs.m8" / "t1.m8"
    s.workdirs = lambda: sorted((tmp_path / "tmp").glob("query_similarity_*"))
    s.private_builds = lambda: [
        row for row in argv_lines(log, "createdb") if row[2].endswith(PRIVATE_DB)
    ]
    yield s
    app.dependency_overrides.pop(get_similarity_service, None)


async def _seed_public(db_session) -> list[str]:
    hashes = []
    for i, seq in enumerate(PUBLIC):
        h, sid = await _seed_sequence(db_session, seq)
        await _seed_entry(db_session, sid, "OSG-Generated", f"osdf:///pub{i}.a3m")
        hashes.append(h)
    return hashes


async def _similar(client, headers):
    r = await client.post(
        "/v2/query", json={"sequence": QUERY, "similarity_search": True}, headers=headers
    )
    assert r.status_code == 200, r.text
    return r


def _hits(r) -> list[dict]:
    return r.json()["results"][0]["hits"]


async def test_owner_finds_it_and_everyone_else_sees_no_change(
    client, db_session, osdf_stub, callers, search
):
    public = await _seed_public(db_session)
    # five public neighbours, 95 % .. 91 %: exactly the cap
    search.public_m8.write_text(
        "\n".join(m8_row(h, fident=0.95 - i / 100) for i, h in enumerate(public))
    )
    others = {"bob": callers.bob, "key": KEY, "anon": ANON}
    before = {name: (await _similar(client, h)).content for name, h in others.items()}
    assert [h["seq_hash"] for h in _hits(await _similar(client, callers.bob))] == public
    owner_before = [h["seq_hash"] for h in _hits(await _similar(client, callers.alice))]
    assert owner_before == public and search.private_builds() == []

    # Alice uploads a private neighbour that outranks every public one.
    req = await _upload(client, osdf_stub, callers.alice, sequence=PRIVATE, visibility="private")
    private_hash = sequence_hash(PRIVATE)
    search.private_m8.write_text(m8_row(private_hash, fident=1.0, bits=400.0))

    # --- the owner: it ranks first and takes a slot, like a public entry would
    owner = _hits(await _similar(client, callers.alice))
    assert [h["seq_hash"] for h in owner] == [private_hash, *public[:4]]
    top = owner[0]
    assert top["visibility"] == "private"
    assert top["entry_id"] == await _entry_id_of(client, callers.alice, req["osdf_uri"])
    assert top["osdf_uri"] == req["osdf_uri"]
    assert top["similarity"]["source_database"] == "private"
    assert top["similarity"]["percent_identity"] == pytest.approx(100.0)
    assert {h["visibility"] for h in owner[1:]} == {"public"}
    assert len(search.private_builds()) == 1
    # her private target held her private sequence and nothing else
    assert _fasta_hashes(search.copies / f"{PRIVATE_DB}.fa") == {private_hash}

    # --- everyone else: byte-identical, and no private target was even built
    for name, headers in others.items():
        assert (await _similar(client, headers)).content == before[name], name
    assert len(search.private_builds()) == 1  # still only Alice's
    # the private sequence never entered a public target
    if search.mode == "ephemeral":
        assert private_hash not in _fasta_hashes(search.copies / "targetDB.fa")
    assert search.workdirs() == []  # private FASTA and DB went with the workdir


async def _entry_id_of(client, headers, osdf_uri) -> str:
    """entry_id of the caller's exact-match hit for PRIVATE at `osdf_uri`."""
    hits = await vis._hits(client, headers, sequence=PRIVATE)
    return next(h["entry_id"] for h in hits if h["osdf_uri"] == osdf_uri)


async def test_after_publishing_it_is_an_ordinary_public_neighbour(
    client, db_session, osdf_stub, callers, search, tmp_path
):
    public = await _seed_public(db_session)
    rows = [m8_row(h, fident=0.95 - i / 100) for i, h in enumerate(public)]
    search.public_m8.write_text("\n".join(rows))
    req = await _upload(client, osdf_stub, callers.alice, sequence=PRIVATE, visibility="private")
    private_hash = sequence_hash(PRIVATE)
    search.private_m8.write_text(m8_row(private_hash, fident=1.0, bits=400.0))
    assert _hits(await _similar(client, callers.alice))[0]["seq_hash"] == private_hash
    assert len(search.private_builds()) == 1

    eid = await _entry_id_of(client, callers.alice, req["osdf_uri"])
    assert (await _patch(client, eid, callers.alice)).status_code == 200

    # No longer in anyone's private target ...
    assert (await dump_private_targets(
        db_session, tmp_path / "p.fa", Viewer(issuer=ISSUER, sub=SUB.format(1))
    )).sequence_count == 0
    await _similar(client, callers.alice)
    assert len(search.private_builds()) == 1  # not rebuilt: nothing private left
    # ... and part of what the public builds dump (full dump, and the delta)
    await dump_active_targets(db_session, tmp_path / "full.fa")
    since = (await db_session.execute(text("select now() - interval '1 second'"))).scalar_one()
    await dump_delta_targets(db_session, tmp_path / "delta.fa", hwm=10**12, since=since)
    assert private_hash in _fasta_hashes(tmp_path / "full.fa")
    assert private_hash in _fasta_hashes(tmp_path / "delta.fa")

    # Once the public index contains it, every caller gets it, marked public.
    search.public_m8.write_text("\n".join([m8_row(private_hash, fident=1.0, bits=400.0), *rows]))
    for headers in (callers.alice, callers.bob, KEY, ANON):
        hits = _hits(await _similar(client, headers))
        assert [h["seq_hash"] for h in hits] == [private_hash, *public[:4]]
        assert hits[0]["visibility"] == "public" and hits[0]["entry_id"] == eid
        assert hits[0]["similarity"]["source_database"] != "private"


async def test_private_only_library_still_answers_the_owner(
    client, db_session, osdf_stub, callers, search
):
    """No public sequence at all (ephemeral: no public target to build)."""
    if search.mode != "ephemeral":
        pytest.skip("snapshot mode needs a published nightly")
    req = await _upload(client, osdf_stub, callers.alice, sequence=PRIVATE, visibility="private")
    search.private_m8.write_text(m8_row(sequence_hash(PRIVATE), fident=0.97))
    (hit,) = _hits(await _similar(client, callers.alice))
    assert hit["osdf_uri"] == req["osdf_uri"] and hit["visibility"] == "private"
    for headers in (callers.bob, KEY, ANON):
        assert _hits(await _similar(client, headers)) == []


async def test_private_target_dump_is_exactly_what_the_viewer_may_read(db_session, tmp_path):
    alice = Viewer(issuer=ISSUER, sub=SUB.format(1))
    bob = Viewer(issuer=ISSUER, sub=SUB.format(2))

    async def seed(seq, *, owner=None, visibility="public", status="active"):
        h, sid = await _seed_sequence(db_session, seq)
        await db_session.execute(
            text(
                "insert into public.msa_cache_entries (sequence_id, source, db_version, "
                "osdf_uri, visibility, owner_issuer, owner_sub, status) "
                "values (:sid, 'OSG-Generated', 'db1', :uri, :vis, :oiss, :osub, :st)"
            ),
            {"sid": sid, "uri": f"osdf:///{h[:8]}.a3m", "vis": visibility,
             "oiss": owner.issuer if owner else None, "osub": owner.sub if owner else None,
             "st": status},
        )
        return h

    mine = await seed(PUBLIC[0], owner=alice, visibility="private")
    await seed(PUBLIC[1], owner=bob, visibility="private")  # someone else's
    await seed(PUBLIC[2])  # public, nobody's
    await seed(PUBLIC[3], owner=alice)  # mine but public: the shared index has it
    await seed(PUBLIC[4], owner=alice, visibility="private", status="stale")

    async def dumped(viewer) -> set[str]:
        path = tmp_path / f"{viewer.sub or 'none'}".replace("/", "_")
        stats = await dump_private_targets(db_session, path, viewer)
        hashes = _fasta_hashes(path)
        assert stats.sequence_count == len(hashes)
        return hashes

    assert await dumped(alice) == {mine}
    assert await dumped(bob) == {sequence_hash(PUBLIC[1])}
    # no identity: nothing, and not even a file
    assert await dumped(NO_VIEWER) == set()
    assert not (tmp_path / "none").exists()
