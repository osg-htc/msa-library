"""GET /v1/entries: browse and text-search, newest first, cursor-paginated.

The property that matters most: for a caller who may not read a private
entry, the listing AND its paging are byte-identical to what they were before
that entry existed.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.core.hashing import normalize_sequence, sequence_hash
from app.main import app
from app.services import entry_browse
from tests import test_entry_visibility as vis
from tests.fake_cilogon import base_auth_doc
from tests.test_entry_visibility import ANON, KEY, _upload

osdf_stub = vis.osdf_stub
people = vis.people

URL = "/v1/entries"
PENDING = "Pending Classification"
HIT_FIELDS = {
    "entry_id", "seq_hash", "source", "osdf_uri", "db_version", "species", "query_name",
    "a3m_size_bytes", "a3m_sha256", "n_sequences", "seq_length", "visibility", "created_at",
}

# (sequence tail, species, query_name, source, minutes old)
LIBRARY = [
    ("A", "Homo sapiens", "Serine/threonine-protein kinase PLK1", "OSG-Generated", 10),
    ("C", "Escherichia coli", "Nitrogenase iron protein", "GDM", 20),
    ("D", "Homo sapiens", "Hemoglobin subunit alpha", "OSG-Generated", 30),
    ("E", "Mus musculus", "Tyrosine-protein KINASE Fyn", "GDM", 40),
    ("F", PENDING, PENDING, "Community Contributed - Cached", 50),
    ("G", "Azotobacter vinelandii", "Ferredoxin", "OSG-Generated", 60),
    ("H", "Unclassified", "Unclassified", "OSG-Generated", 70),
]


def _seq(tail: str) -> str:
    return "MKTAYIAKQRQISFVKSHFSR" + tail


async def _seed(db_session, tail, species, name, source, minutes, *, status="active") -> str:
    norm = normalize_sequence(_seq(tail))
    h = sequence_hash(norm, already_normalized=True)
    sid = (
        await db_session.execute(
            text(
                "insert into public.msa_sequences (seq_hash, sequence, seq_length) "
                "values (:h, :s, :l) returning id"
            ),
            {"h": h, "s": norm, "l": len(norm)},
        )
    ).scalar_one()
    await db_session.execute(
        text(
            "insert into public.msa_cache_entries (sequence_id, source, db_version, osdf_uri, "
            "a3m_size_bytes, a3m_sha256, n_sequences, species, query_name, status, created_at) "
            "values (:sid, :src, 'db1', :uri, 100, :sha, 7, :sp, :qn, :st, "
            "now() - make_interval(mins => :m))"
        ),
        {"sid": sid, "src": source, "uri": f"osdf:///lib/{tail}.a3m", "sha": "a" * 64,
         "sp": species, "qn": name, "st": status, "m": minutes},
    )
    return h


@pytest.fixture
async def library(db_session) -> dict[str, str]:
    """Seven public entries of known age; returns {tail: seq_hash}."""
    return {row[0]: await _seed(db_session, *row) for row in LIBRARY}


async def _get(client, headers=ANON, **params):
    r = await client.get(URL, headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r


def _tails(body, library) -> str:
    by_hash = {h: t for t, h in library.items()}
    return "".join(by_hash.get(i["seq_hash"], "?") for i in body["items"])


async def _walk(client, headers, **params) -> list[bytes]:
    """Every page of a listing, as raw response bodies."""
    pages, cursor = [], None
    while True:
        r = await _get(client, headers, **params, **({"cursor": cursor} if cursor else {}))
        pages.append(r.content)
        cursor = r.json()["next_cursor"]
        if cursor is None:
            return pages
        assert len(pages) < 50


# --- shape, order, paging ------------------------------------------------------------


async def test_lists_everything_newest_first_in_the_hit_shape(client, library):
    body = (await _get(client)).json()
    assert _tails(body, library) == "ACDEFGH" and body["next_cursor"] is None
    first = body["items"][0]
    assert set(first) == HIT_FIELDS
    assert first["species"] == "Homo sapiens" and first["source"] == "OSG-Generated"
    assert first["osdf_uri"] == "osdf:///lib/A.a3m" and first["visibility"] == "public"
    assert first["seq_length"] == len(_seq("A")) and first["n_sequences"] == 7
    # the same entry, field for field, as a query hit (which has no created_at)
    hit = (
        await client.post("/v1/query", json={"sequence": _seq("A")})
    ).json()["results"][0]["hits"][0]
    assert {k: v for k, v in first.items() if k != "created_at"} == hit
    assert (await _get(client, q="")).json() == body  # an empty q lists everything


async def test_cursor_paging_walks_everything_once(client, library):
    seen = ""
    cursor = None
    for expected_len in (3, 3, 1):
        body = (await _get(client, limit=3, **({"cursor": cursor} if cursor else {}))).json()
        assert len(body["items"]) == expected_len
        seen += _tails(body, library)
        cursor = body["next_cursor"]
    assert seen == "ACDEFGH" and cursor is None


async def test_paging_is_stable_while_entries_are_added(client, db_session, library):
    first = (await _get(client, limit=3)).json()
    assert _tails(first, library) == "ACD"
    # two entries arrive: one newer than everything, one sharing C's timestamp
    library["K"] = await _seed(db_session, "K", "Homo sapiens", "New arrival", "GDM", 0)
    library["L"] = await _seed(db_session, "L", "Homo sapiens", "Same instant as C", "GDM", 20)
    rest = ""
    cursor = first["next_cursor"]
    while cursor:
        body = (await _get(client, limit=3, cursor=cursor)).json()
        rest += _tails(body, library)
        cursor = body["next_cursor"]
    # nothing repeated, nothing skipped among the entries that existed
    assert rest.replace("L", "") == "EFGH"
    assert _tails((await _get(client)).json(), library).startswith("KA")


async def test_only_what_a_query_could_return_is_listed(client, db_session, library):
    await _seed(db_session, "K", "Homo sapiens", "Stale one", "GDM", 5, status="stale")
    await _seed(db_session, "L", "Homo sapiens", "Held one", "GDM", 6, status="held")
    assert _tails((await _get(client)).json(), library) == "ACDEFGH"
    await db_session.execute(
        text("update public.msa_sources set enabled = false where name = 'GDM'")
    )
    assert _tails((await _get(client)).json(), library) == "ADFGH"


# --- q and the filters -----------------------------------------------------------------


async def test_text_search_over_name_and_species(client, library):
    for q, expected in (
        ("kinase", "AE"),  # case-insensitive, in query_name
        ("KINASE", "AE"),
        ("sapiens", "AD"),  # in species
        ("nitrogen", "C"),
        ("coli", "C"),
        ("zzzqqq", ""),
    ):
        assert _tails((await _get(client, q=q)).json(), library) == expected, q


async def test_hash_prefix_finds_an_entry(client, library):
    h = library["G"]
    for q in (h[:3], h[:12], h, h[:12].upper()):
        assert "G" in _tails((await _get(client, q=q)).json(), library), q
    assert _tails((await _get(client, q=h[:16])).json(), library) == "G"


async def test_unclassified_entries_are_listed_but_never_matched_by_name(client, library):
    assert "F" in _tails((await _get(client)).json(), library)
    for q in ("class", "pending", "Unclassified", "Pending Classification"):
        assert (await _get(client, q=q)).json()["items"] == [], q
    assert _tails((await _get(client, classified="false")).json(), library) == "FH"
    assert _tails((await _get(client, classified="true")).json(), library) == "ACDEG"
    # still reachable by hash
    assert _tails((await _get(client, q=library["F"][:10])).json(), library) == "F"


async def test_exact_filters_combine_with_q(client, library):
    assert _tails((await _get(client, species="Homo sapiens")).json(), library) == "AD"
    assert _tails((await _get(client, species="homo sapiens")).json(), library) == ""  # exact
    assert _tails((await _get(client, source="GDM")).json(), library) == "CE"
    assert _tails((await _get(client, source="Viro3D")).json(), library) == ""
    assert _tails((await _get(client, q="kinase", species="Mus musculus")).json(), library) == "E"
    assert _tails((await _get(client, q="protein", source="GDM")).json(), library) == "CE"
    assert _tails((await _get(client, visibility="public", source="GDM")).json(), library) == "CE"


async def test_wildcards_in_q_are_literal(client, library):
    for q in ("%%%", "___", "kin%se", "a\\b"):
        assert (await _get(client, q=q)).json()["items"] == [], q


async def test_both_search_strategies_return_the_same_page(client, library, monkeypatch):
    """`q` is answered filter-first or by walking the date index, depending
    on how many rows the planner expects to match. Same result either way."""
    pages = {}
    for name, threshold in (("filter", 10**9), ("walk", -1)):
        monkeypatch.setattr(entry_browse, "_FILTER_FIRST_MAX_ROWS", threshold)
        pages[name] = [
            await _walk(client, ANON, q=q, limit=1) for q in ("kinase", "sapiens", "protein")
        ]
    assert pages["filter"] == pages["walk"]
    assert len(pages["filter"][0]) == 2  # two kinases, one per page


async def test_bad_arguments(client, library):
    for q in ("k", "ki", " ki "):
        r = await client.get(URL, params={"q": q})
        assert r.status_code == 400, q
        assert r.json()["error"]["code"] == "query_too_short"
        assert r.json()["error"]["min_length"] == 3
    r = await client.get(URL, params={"cursor": "not-a-cursor"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_cursor"
    for params in ({"limit": 0}, {"limit": 201}, {"visibility": "secret"}, {"classified": "x"}):
        assert (await client.get(URL, params=params)).status_code == 422, params


# --- visibility ----------------------------------------------------------------------


async def test_a_private_entry_changes_nothing_for_anyone_else(
    client, db_session, osdf_stub, people, library, install_auth
):
    """Listing, text search, filters and every page of a paged walk: the same
    bytes for a second user, an API key and an anonymous caller, before and
    after another user's private upload that sorts first."""
    views = [
        dict(limit=2),  # a full paged walk
        dict(),  # one page
        dict(q="kinase"),
        dict(q="sapiens", limit=1),
        dict(source="Community Contributed - Cached"),
        dict(classified="false", limit=1),
        dict(visibility="private"),
        dict(visibility="public", limit=3),
    ]
    others = {"bob": people.bob, "key": KEY, "anon": ANON}
    # The shipped policy, with room for this test's many anonymous requests.
    doc = base_auth_doc()
    browse = next(r for r in doc["routes"] if r["match"]["path"] == "/v1/entries")
    browse["tiers"][-1]["rate_limit"] = {"per_minute": 60000, "burst": 10000, "key": "ip"}
    install_auth(doc)

    async def snapshot():
        return {
            (name, i): await _walk(client, headers, **view)
            for name, headers in others.items()
            for i, view in enumerate(views)
        }

    before = await snapshot()

    # Alice's private upload: the newest entry, in the community source, pending.
    req = await _upload(client, osdf_stub, people.alice, sequence=_seq("W"), visibility="private")
    private_hash = sequence_hash(_seq("W"))

    after = await snapshot()
    assert after == before
    for pages in after.values():
        assert not any(private_hash.encode() in p or req["osdf_uri"].encode() in p for p in pages)

    # --- the owner sees it, first
    mine = (await _get(client, people.alice)).json()
    assert mine["items"][0]["seq_hash"] == private_hash
    assert mine["items"][0]["visibility"] == "private"
    assert mine["items"][0]["osdf_uri"] == req["osdf_uri"]
    assert len(mine["items"]) == len(LIBRARY) + 1
    only = (await _get(client, people.alice, visibility="private")).json()
    assert [i["seq_hash"] for i in only["items"]] == [private_hash]
    public_only = (await _get(client, people.alice, visibility="public")).json()
    assert private_hash not in {i["seq_hash"] for i in public_only["items"]}
    by_hash = (await _get(client, people.alice, q=private_hash[:10])).json()
    assert [i["seq_hash"] for i in by_hash["items"]] == [private_hash]
    # her paged walk has one more item than Bob's, and Bob's is unchanged
    alice_pages = await _walk(client, people.alice, limit=2)
    assert len(alice_pages) == len(before[("bob", 0)])  # 8 items vs 7: still 4 pages
    assert alice_pages != before[("bob", 0)]


async def test_private_filter_is_empty_without_an_identity(client, osdf_stub, people, library):
    await _upload(client, osdf_stub, people.alice, sequence=_seq("W"), visibility="private")
    for headers in (people.bob, KEY, ANON):
        body = (await _get(client, headers, visibility="private")).json()
        assert body == {"items": [], "next_cursor": None}


async def test_once_public_everyone_lists_it(client, osdf_stub, people, library):
    from tests.test_entries import _patch

    await _upload(client, osdf_stub, people.alice, sequence=_seq("W"), visibility="private")
    entry_id = (await _get(client, people.alice, visibility="private")).json()["items"][0][
        "entry_id"
    ]
    assert (await _patch(client, entry_id, people.alice)).status_code == 200
    for headers in (people.bob, KEY, ANON):
        top = (await _get(client, headers)).json()["items"][0]
        assert top["entry_id"] == entry_id and top["visibility"] == "public"


# --- access ------------------------------------------------------------------------------


async def test_browsing_has_the_standing_of_querying(client, install_auth, fake_cilogon, library):
    """Under the shipped policy: members and API keys, and anonymous callers
    too (rate-limited), exactly like POST /v1/query."""
    from tests.fake_cilogon import USERS

    install_auth()
    bound = app.state.auth.bound
    assert bound[("/v1/entries", "GET")].match.path == "/v1/entries"
    assert bound[("/v1/entries/{entry_id}", "PATCH")].match.path == "/v1/entries/**"
    query_tiers = bound[("/v1/query", "POST")].tiers
    assert bound[("/v1/entries", "GET")].tiers == query_tiers

    member = {"Authorization": f"Bearer {fake_cilogon.issue_token([USERS])}"}
    outsider = {"Authorization": f"Bearer {fake_cilogon.issue_token(['CO:members:active'])}"}
    for headers in (ANON, KEY, member, outsider):
        r = await client.get(URL, headers=headers)
        assert r.status_code == 200 and len(r.json()["items"]) == len(LIBRARY)
    # the anonymous tier is rate-limited by IP (burst 20 in the shipped policy)
    statuses = [(await client.get(URL)).status_code for _ in range(25)]
    assert 429 in statuses and (await client.get(URL, headers=member)).status_code == 200
