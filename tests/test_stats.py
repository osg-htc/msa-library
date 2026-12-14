"""GET /v1/stats — public counts snapshot."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import text

from app.core.hashing import sequence_hash


async def test_stats_is_public_and_shape_is_exactly_the_spec(client):
    # no headers — true "empty curl"
    r = await client.get("/v1/stats")
    assert r.status_code == 200
    j = r.json()
    assert set(j.keys()) == {"data"}
    d = j["data"]
    assert set(d.keys()) == {
        "date",
        "alignmentsCached",
        "uniqueProteins",
        "species",
        "communityContributed",
        "osgGenerated",
        "queriesToday",
        "queriesTotal",
        "queriesWithHitsToday",
        "queriesWithHitsTotal",
    }
    assert d["date"] == datetime.now(UTC).date().isoformat()
    # types are ints (Pydantic enforces); just sanity-check
    for k in ("alignmentsCached", "uniqueProteins", "species",
              "communityContributed", "osgGenerated", "queriesToday", "queriesTotal",
              "queriesWithHitsToday", "queriesWithHitsTotal"):
        assert isinstance(d[k], int)


async def test_stats_queries_today_counts_v1_query_calls(client, db_session):
    # ensure today's bucket starts at a known value
    await db_session.execute(
        text("delete from public.query_metrics where day = current_date")
    )
    await db_session.commit()

    r0 = await client.get("/v1/stats")
    assert r0.json()["data"]["queriesToday"] == 0

    KEY = {"X-API-Key": "test-key"}
    for _ in range(3):
        await client.post("/v1/query", json={"sequence": "MKTAYIAKQR"}, headers=KEY)

    r1 = await client.get("/v1/stats")
    assert r1.json()["data"]["queriesToday"] == 3, r1.text

    # a batch query (multiple seq_hashes in one request) is still ONE call
    await client.post(
        "/v1/query",
        json={"seq_hashes": [sequence_hash("MKAB"), sequence_hash("MKCD")]},
        headers=KEY,
    )
    r2 = await client.get("/v1/stats")
    assert r2.json()["data"]["queriesToday"] == 4, r2.text


async def test_stats_queries_total_sums_all_days(client, db_session):
    """queriesTotal aggregates every row in query_metrics, not just today's."""
    await db_session.execute(text("delete from public.query_metrics"))
    # seed three historical days that don't overlap with `current_date`
    await db_session.execute(
        text(
            "insert into public.query_metrics (day, count, hit_count) values "
            "(current_date - 1, 7, 3), (current_date - 2, 11, 5), "
            "(current_date - 10, 4, 0)"
        )
    )
    await db_session.commit()

    # no requests yet today
    d0 = (await client.get("/v1/stats")).json()["data"]
    assert d0["queriesToday"] == 0
    assert d0["queriesTotal"] == 22       # 7 + 11 + 4
    assert d0["queriesWithHitsToday"] == 0
    assert d0["queriesWithHitsTotal"] == 8  # 3 + 5 + 0

    # fire two query calls -> today=2, total = 22 + 2 = 24
    KEY = {"X-API-Key": "test-key"}
    for _ in range(2):
        await client.post("/v1/query", json={"sequence": "MKTAYIAKQR"}, headers=KEY)

    d1 = (await client.get("/v1/stats")).json()["data"]
    assert d1["queriesToday"] == 2
    assert d1["queriesTotal"] == 24
    # both calls missed the cache -> the hit counters don't move
    assert d1["queriesWithHitsToday"] == 0
    assert d1["queriesWithHitsTotal"] == 8


async def test_stats_queries_with_hits_counts_sequences_not_requests(
    client, db_session
):
    """hit_count is per *sequence* served, while queriesToday is per request."""
    await db_session.execute(text("delete from public.query_metrics"))

    # two cached sequences (one with hits from two sources) + one uncached
    hashes = []
    for s, sources in (("MKHITONE", ("GDM",)), ("MKHITTWO", ("GDM", "OSG-Generated"))):
        h = sequence_hash(s)
        sid = (
            await db_session.execute(
                text(
                    "insert into public.msa_sequences (seq_hash, sequence, seq_length) "
                    "values (:h,:s,:l) returning id"
                ),
                {"h": h, "s": s, "l": len(s)},
            )
        ).scalar_one()
        for src in sources:
            await db_session.execute(
                text(
                    "insert into public.msa_cache_entries "
                    "(sequence_id, source, db_version, osdf_uri, species, query_name) "
                    "values (:sid,:src,'v1',:uri,'Homo sapiens','whatever')"
                ),
                {"sid": sid, "src": src, "uri": f"osdf:///{h}-{src}.a3m"},
            )
        hashes.append(h)

    KEY = {"X-API-Key": "test-key"}
    # one request, three sequences: 2 hit (one of them twice over), 1 misses
    r = await client.post(
        "/v1/query",
        json={"seq_hashes": [*hashes, sequence_hash("MKNOTHERE")]},
        headers=KEY,
    )
    assert r.status_code == 200, r.text

    d = (await client.get("/v1/stats")).json()["data"]
    assert d["queriesToday"] == 1            # one POST /v1/query
    assert d["queriesWithHitsToday"] == 2    # two sequences served, not 3 and not 4
    assert d["queriesWithHitsTotal"] == 2

    # a miss-only request bumps queriesToday but not the hit counters
    await client.post(
        "/v1/query", json={"seq_hashes": [sequence_hash("MKNOTHERE")]}, headers=KEY
    )
    d2 = (await client.get("/v1/stats")).json()["data"]
    assert d2["queriesToday"] == 2
    assert d2["queriesWithHitsToday"] == 2


async def test_stats_counts_reflect_seeded_rows(client, db_session):
    # baseline (the rolled-back test DB starts empty)
    base = (await client.get("/v1/stats")).json()["data"]

    # 2 unique sequences; 3 cache entries; species = {Homo sapiens, Mus musculus};
    # 1 community-contributed row
    seq_ids = []
    for s in ("MKABCDEF", "QRSTVWYI"):
        sid = (
            await db_session.execute(
                text(
                    "insert into public.msa_sequences "
                    "(seq_hash, sequence, seq_length) "
                    "values (:h,:s,:l) returning id"
                ),
                {"h": sequence_hash(s), "s": s, "l": len(s)},
            )
        ).scalar_one()
        seq_ids.append(sid)
    rows = [
        (seq_ids[0], "GDM",                              "Homo sapiens",
         "osdf:///a.a3m"),
        (seq_ids[0], "Community Contributed - Cached",  "Mus musculus",
         "osdf:///b.a3m"),
        (seq_ids[1], "OSG-Generated",                    "Homo sapiens",
         "osdf:///c.a3m"),
    ]
    for sid, src, sp, uri in rows:
        await db_session.execute(
            text(
                "insert into public.msa_cache_entries "
                "(sequence_id, source, db_version, osdf_uri, species, query_name) "
                "values (:s,:src,'v1',:uri,:sp,'whatever')"
            ),
            {"s": sid, "src": src, "uri": uri, "sp": sp},
        )

    d = (await client.get("/v1/stats")).json()["data"]
    assert d["alignmentsCached"]      == base["alignmentsCached"] + 3
    assert d["uniqueProteins"]        == base["uniqueProteins"] + 2
    # species += {Homo sapiens, Mus musculus} - whatever was already there
    assert d["species"]                >= base["species"]
    assert d["communityContributed"]  == base["communityContributed"] + 1
    assert d["osgGenerated"]          == base["osgGenerated"] + 1


# --- the library-counts cache ---------------------------------------------------------


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


async def _add_public_entry(db_session, sequence: str, species: str) -> None:
    sid = (
        await db_session.execute(
            text(
                "insert into public.msa_sequences (seq_hash, sequence, seq_length) "
                "values (:h, :s, :l) returning id"
            ),
            {"h": sequence_hash(sequence), "s": sequence, "l": len(sequence)},
        )
    ).scalar_one()
    await db_session.execute(
        text(
            "insert into public.msa_cache_entries (sequence_id, source, db_version, osdf_uri, "
            "species) values (:sid, 'OSG-Generated', 'db1', :uri, :sp)"
        ),
        {"sid": sid, "uri": f"osdf:///{sequence}.a3m", "sp": species},
    )


async def test_library_counts_are_cached_and_query_counters_stay_live(
    client, db_session, monkeypatch
):
    from app.api import routes_stats
    from app.core.config import Settings, get_settings
    from app.main import app

    clock = _Clock()
    cache = routes_stats.LibraryCountsCache(clock=clock)
    monkeypatch.setattr(routes_stats, "library_counts_cache", cache)
    computed = 0
    real = routes_stats.compute_library_counts

    async def counting(session):
        nonlocal computed
        computed += 1
        return await real(session)

    monkeypatch.setattr(routes_stats, "compute_library_counts", counting)
    app.dependency_overrides[get_settings] = lambda: Settings(stats_cache_seconds=60)
    try:
        d0 = (await client.get("/v1/stats")).json()["data"]
        await _add_public_entry(db_session, "MKTAYIAKQRCACHED", "Cachedia testii")
        await client.post("/v1/query", json={"sequence": "MKTAYIAKQRCACHED"})

        d1 = (await client.get("/v1/stats")).json()["data"]
        assert computed == 1
        for k in ("alignmentsCached", "uniqueProteins", "species", "osgGenerated"):
            assert d1[k] == d0[k], k  # still the cached numbers
        assert d1["queriesTotal"] == d0["queriesTotal"] + 1  # read live

        clock.t += 59
        await client.get("/v1/stats")
        assert computed == 1
        clock.t += 2  # past the 60 s
        d2 = (await client.get("/v1/stats")).json()["data"]
        assert computed == 2
        for k in ("alignmentsCached", "uniqueProteins", "species", "osgGenerated"):
            assert d2[k] == d0[k] + 1, k
    finally:
        app.dependency_overrides.pop(get_settings, None)


async def test_concurrent_callers_share_one_refresh(db_session, monkeypatch):
    import asyncio

    from app.api import routes_stats

    cache = routes_stats.LibraryCountsCache()
    computed = 0
    value = routes_stats.LibraryCounts(1, 2, 3, 4, 5)

    async def slow(session):
        nonlocal computed
        computed += 1
        await asyncio.sleep(0.05)
        return value

    monkeypatch.setattr(routes_stats, "compute_library_counts", slow)
    results = await asyncio.gather(*(cache.get(db_session, 60) for _ in range(20)))
    assert computed == 1 and set(results) == {value}
    # ttl 0: no caching at all
    await cache.get(db_session, 0)
    await cache.get(db_session, 0)
    assert computed == 3


async def test_counts_exclude_what_only_private_entries_have(client, db_session):
    """A species, a sequence and a per-source count that exist only through
    a private entry do not show; they do once a public entry has them too."""
    d0 = (await client.get("/v1/stats")).json()["data"]
    seq = "MKTAYIAKQRPRIVATEONLY"
    sid = (
        await db_session.execute(
            text(
                "insert into public.msa_sequences (seq_hash, sequence, seq_length) "
                "values (:h, :s, :l) returning id"
            ),
            {"h": sequence_hash(seq), "s": seq, "l": len(seq)},
        )
    ).scalar_one()
    await db_session.execute(
        text(
            "insert into public.msa_cache_entries (sequence_id, source, db_version, osdf_uri, "
            "species, visibility, owner_issuer, owner_sub) "
            "values (:sid, 'OSG-Generated', 'db1', 'osdf:///p.a3m', 'Privatus solus', "
            "'private', 'iss', 'sub')"
        ),
        {"sid": sid},
    )
    assert (await client.get("/v1/stats")).json()["data"] == d0

    # the same sequence and species, publicly, from another source
    await db_session.execute(
        text(
            "insert into public.msa_cache_entries (sequence_id, source, db_version, osdf_uri, "
            "species) values (:sid, 'GDM', 'db1', 'osdf:///q.a3m', 'Privatus solus')"
        ),
        {"sid": sid},
    )
    d2 = (await client.get("/v1/stats")).json()["data"]
    assert d2["alignmentsCached"] == d0["alignmentsCached"] + 1
    assert d2["uniqueProteins"] == d0["uniqueProteins"] + 1
    assert d2["species"] == d0["species"] + 1
    assert d2["osgGenerated"] == d0["osgGenerated"]  # the OSG one is the private one
