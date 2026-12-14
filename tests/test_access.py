"""The access policy end to end: tiers, credentials, limits, enrollment,
anonymous hints, outage behaviour, monitor mode, the cache admin routes, and
the requester / publish source an upload is recorded with.

Every test installs its own policy with `install_auth` (default: the shipped
auth.yaml.example, enabled and enforcing, against the fake CILogon). The
device-flow stream has its own file, tests/test_device_flow.py.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.core.auth_config import AuthConfigError
from app.core.hashing import sequence_hash
from tests.fake_cilogon import ADMINS, MEMBERS_ALL, USERS, base_auth_doc

KEY = {"X-API-Key": "test-key"}
ADMIN_KEY = {"X-API-Key": "admin-test-key"}
Q = {"sequence": "MKTAYIAKQR"}
SHA = "a" * 64
UPLOAD = {
    "sequence": "MKTAYIAKQRQISFVKSHFSRQ",
    "db_version": "uniref-2026-01",
    "declared_size_bytes": 500,
    "declared_sha256": SHA,
}
ENROLL_URL = "https://osg-htc.org/alignment-library-enrollment"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _route(doc: dict, path: str) -> dict:
    return next(r for r in doc["routes"] if r["match"]["path"] == path)


def _err(r) -> dict:
    return r.json()["error"]


# --- route x credential matrix (the shipped example, enforcing) ------------------


async def test_public_routes_need_nothing(client, install_auth):
    install_auth()
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/v1/stats")).status_code == 200


async def test_v1_query_matrix(client, install_auth, fake_cilogon):
    install_auth()
    member = fake_cilogon.issue_token([USERS])
    admin = fake_cilogon.issue_token([ADMINS])
    outsider = fake_cilogon.issue_token(["CO:members:active"])

    for headers in ({}, bearer(member), bearer(admin), bearer(outsider), KEY):
        r = await client.post("/v1/query", json=Q, headers=headers)
        assert r.status_code == 200, r.text

    # an invalid token is 401, never a silent downgrade to anonymous
    r = await client.post("/v1/query", json=Q, headers=bearer("not-a-real-token"))
    assert r.status_code == 401
    assert _err(r)["code"] == "unauthenticated"
    assert "remedy" in _err(r)
    assert r.headers["www-authenticate"].startswith("Bearer")


async def test_v2_query_matrix(client, install_auth, fake_cilogon):
    install_auth()
    r = await client.post("/v2/query", json=Q, headers=bearer(fake_cilogon.issue_token([USERS])))
    assert r.status_code == 200, r.text
    # admins are not `users` unless they also hold members:active
    r = await client.post("/v2/query", json=Q, headers=bearer(fake_cilogon.issue_token([ADMINS])))
    assert r.status_code == 403
    # the tier does not list api_key
    assert (await client.post("/v2/query", json=Q, headers=KEY)).status_code == 403
    assert (
        await client.post("/v2/query", json=Q, headers=bearer("bogus"))
    ).status_code == 401
    # no credential + ?auth=none -> a real 401, no held stream
    r = await client.post("/v2/query?auth=none", json=Q)
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/json")
    r = await client.post("/v2/query", json=Q, headers={"X-AF3-Auth": "none"})
    assert r.status_code == 401


async def test_in_flight_matrix(client, install_auth, fake_cilogon):
    """/v1/in-flight/**: the uploads callers, but a request without a
    credential is refused outright and never offered a device login."""
    install_auth()
    body = {"sequence": "MKTAYIAKQR", "db_version": "2026_01"}
    url = "/v1/in-flight/claims"
    ok = await client.post(url, json=body, headers=bearer(fake_cilogon.issue_token([USERS])))
    assert ok.status_code == 200, ok.text
    assert ok.json()["in_flight_claim_id"]
    assert (await client.post(url, json=body, headers=KEY)).status_code == 200
    r = await client.post(
        url, json=body, headers=bearer(fake_cilogon.issue_token(["CO:members:active"]))
    )
    assert r.status_code == 403
    r = await client.post(url, json=body)
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/json")  # no device stream


async def test_in_flight_is_key_gated_when_the_policy_is_off(client):
    """`enabled: false` (the suite default): the API key, as for uploads."""
    body = {"sequence": "MKTAYIAKQR", "db_version": "2026_01"}
    assert (await client.post("/v1/in-flight/claims", json=body)).status_code == 401
    r = await client.post("/v1/in-flight/claims", json=body, headers={"X-API-Key": "nope"})
    assert r.status_code in (401, 403)
    assert (await client.post("/v1/in-flight/claims", json=body, headers=KEY)).status_code == 200


async def test_uploads_matrix(client, install_auth, fake_cilogon):
    install_auth()
    ok = await client.post(
        "/v1/uploads/request", json=UPLOAD, headers=bearer(fake_cilogon.issue_token([USERS]))
    )
    assert ok.status_code == 200, ok.text
    assert (await client.post("/v1/uploads/request", json=UPLOAD, headers=KEY)).status_code in (
        200, 409)
    r = await client.post(
        "/v1/uploads/request", json=UPLOAD,
        headers=bearer(fake_cilogon.issue_token(["CO:members:active"])),
    )
    assert r.status_code == 403
    assert (
        await client.post("/v1/uploads/request?auth=none", json=UPLOAD)
    ).status_code == 401
    assert (
        await client.post("/v1/uploads/request", json=UPLOAD, headers={"X-API-Key": "wrong"})
    ).status_code == 401
    # the admin key is not an upload credential
    assert (
        await client.post("/v1/uploads/request", json=UPLOAD, headers=ADMIN_KEY)
    ).status_code == 403


async def test_admin_matrix(client, install_auth, fake_cilogon):
    install_auth()
    admin = fake_cilogon.issue_token([ADMINS, USERS])
    member = fake_cilogon.issue_token([USERS])
    assert (await client.get("/v1/admin/config", headers=bearer(admin))).status_code == 200
    assert (await client.get("/v1/admin/config", headers=ADMIN_KEY)).status_code == 200
    assert (await client.get("/v1/admin/config", headers=bearer(member))).status_code == 403
    assert (await client.get("/v1/admin/config", headers=KEY)).status_code == 403
    assert (await client.get("/v1/admin/config?auth=none")).status_code == 401
    # the legacy habit of sending a key as a bearer value still works
    assert (
        await client.get("/v1/admin/config", headers=bearer("admin-test-key"))
    ).status_code == 200
    assert fake_cilogon.calls["userinfo"] == 2  # keys never reach CILogon


async def test_members_all_never_satisfies_users(client, install_auth, fake_cilogon):
    install_auth()
    r = await client.post(
        "/v2/query", json=Q, headers=bearer(fake_cilogon.issue_token([MEMBERS_ALL]))
    )
    assert r.status_code == 403


# --- tiers and credentials -----------------------------------------------------


async def test_dropping_api_key_from_a_tier_ends_the_migration_window(
    client, install_auth, fake_cilogon
):
    doc = base_auth_doc()
    _route(doc, "/v1/uploads/**")["tiers"][0]["credentials"] = ["bearer", "device"]
    install_auth(doc)
    assert (await client.post("/v1/uploads/request", json=UPLOAD, headers=KEY)).status_code == 403
    r = await client.post(
        "/v1/uploads/request", json=UPLOAD, headers=bearer(fake_cilogon.issue_token([USERS]))
    )
    assert r.status_code == 200


async def test_who_authenticated_and_tier_order(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    _route(doc, "/v2/query")["tiers"] = [
        {"who": ["admins"], "credentials": ["bearer", "device"], "rate_limit": "none"},
        {"who": "authenticated", "credentials": ["bearer", "device"],
         "rate_limit": {"per_minute": 60, "burst": 1, "key": "identity"}},
    ]
    install_auth(doc)
    anyone = fake_cilogon.issue_token([])
    admin = fake_cilogon.issue_token([ADMINS])
    assert (await client.post("/v2/query", json=Q, headers=bearer(anyone))).status_code == 200
    assert (await client.post("/v2/query", json=Q, headers=bearer(anyone))).status_code == 429
    for _ in range(3):  # first tier: unlimited
        assert (await client.post("/v2/query", json=Q, headers=bearer(admin))).status_code == 200


async def test_token_preferred_but_valid_key_is_a_fallback(client, install_auth, fake_cilogon):
    install_auth()
    outsider = fake_cilogon.issue_token([])
    r = await client.post(
        "/v1/uploads/request", json=UPLOAD, headers={**bearer(outsider), **KEY}
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        "/v1/uploads/request", json=UPLOAD, headers={**bearer("bogus"), **KEY}
    )
    assert r.status_code in (200, 409)


# --- limits --------------------------------------------------------------------


async def test_anonymous_rate_limit_and_member_bypass(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    _route(doc, "/v1/query")["tiers"][1]["rate_limit"] = {"per_minute": 6, "burst": 2, "key": "ip"}
    install_auth(doc)
    r1 = await client.post("/v1/query", json=Q)
    r2 = await client.post("/v1/query", json=Q)
    assert (r1.status_code, r2.status_code) == (200, 200)
    assert r1.headers["x-ratelimit-remaining"] == "1"
    assert r2.headers["x-ratelimit-remaining"] == "0"
    r3 = await client.post("/v1/query", json=Q)
    assert r3.status_code == 429
    err = _err(r3)
    assert err["code"] == "rate_limited"
    assert int(r3.headers["retry-after"]) == err["retry_after"] >= 1
    assert err["notice"] == {"message": "Sign in for unlimited queries.", "url": ENROLL_URL}

    member = fake_cilogon.issue_token([USERS])
    for _ in range(5):
        r = await client.post("/v1/query", json=Q, headers=bearer(member))
        assert r.status_code == 200
        assert "x-ratelimit-remaining" not in r.headers
    # a valid token outside every group shares the anonymous bucket
    outsider = fake_cilogon.issue_token([])
    assert (await client.post("/v1/query", json=Q, headers=bearer(outsider))).status_code == 429


async def test_rate_limit_refills(client, install_auth, clock):
    doc = base_auth_doc()
    _route(doc, "/v1/query")["tiers"][1]["rate_limit"] = {"per_minute": 60, "burst": 1, "key": "ip"}
    install_auth(doc)
    assert (await client.post("/v1/query", json=Q)).status_code == 200
    assert (await client.post("/v1/query", json=Q)).status_code == 429
    clock.advance(1.01)
    assert (await client.post("/v1/query", json=Q)).status_code == 200


async def test_identity_keyed_limit_is_per_caller(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    _route(doc, "/v2/query")["tiers"][0]["rate_limit"] = {
        "per_minute": 60, "burst": 1, "key": "identity"}
    install_auth(doc)
    a = fake_cilogon.issue_token([USERS], sub="http://cilogon.org/serverE/users/a")
    a2 = fake_cilogon.issue_token([USERS], sub="http://cilogon.org/serverE/users/a")
    b = fake_cilogon.issue_token([USERS], sub="http://cilogon.org/serverE/users/b")
    assert (await client.post("/v2/query", json=Q, headers=bearer(a))).status_code == 200
    # a different token for the same person shares the bucket
    assert (await client.post("/v2/query", json=Q, headers=bearer(a2))).status_code == 429
    assert (await client.post("/v2/query", json=Q, headers=bearer(b))).status_code == 200


async def test_concurrency_cap_released_after_each_request(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    t = _route(doc, "/v2/query")["tiers"][0]
    t["rate_limit"] = "none"
    t["concurrency"] = {"max_in_flight": 1, "key": "identity"}
    runtime = install_auth(doc)
    tok = fake_cilogon.issue_token([USERS])
    for _ in range(3):  # sequential requests never trip a cap of 1
        assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200
    assert len(runtime.concurrency) == 0

    # hold the slot by hand: the next request is refused
    sub = fake_cilogon.tokens[tok]["sub"]
    held = f"/v2/query|0|https://cilogon.test|{sub}"
    assert runtime.concurrency.acquire(held, 1)
    r = await client.post("/v2/query", json=Q, headers=bearer(tok))
    assert r.status_code == 429
    assert r.headers["retry-after"] == "1"
    runtime.concurrency.release(held)
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200


# --- enrollment on 403 ---------------------------------------------------------


async def test_403_carries_the_route_enrollment(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    doc["enrollments"]["member"]["url"] = "https://e.test/join?route={route}&g={groups}"
    doc["enrollments"]["admin"]["url"] = "https://e.test/admins"
    install_auth(doc)

    outsider = fake_cilogon.issue_token([])
    inactive = fake_cilogon.issue_token([MEMBERS_ALL])
    member = fake_cilogon.issue_token([USERS])

    r = await client.post("/v1/uploads/request", json=UPLOAD, headers=bearer(outsider))
    assert r.status_code == 403
    e = _err(r)
    assert e["code"] == "forbidden"
    assert e["enrollment"] == {
        "url": "https://e.test/join?route=%2Fv1%2Fuploads%2Frequest&g=users",
        "message": "Sign in with your institutional ID; once enrolled, retry.",
    }
    assert e["enrollment"]["url"] in e["message"]

    r = await client.post("/v1/uploads/request", json=UPLOAD, headers=bearer(inactive))
    assert _err(r)["enrollment"]["message"] == "Your Alignment Service membership is not active."

    r = await client.get("/v1/admin/config", headers=bearer(member))
    assert _err(r)["enrollment"] == {
        "url": "https://e.test/admins", "message": "Admin access is granted by staff."}
    r = await client.get("/v1/admin/config", headers=bearer(outsider))
    assert _err(r)["enrollment"]["url"].startswith("https://e.test/join?route=")

    # /v2/query sets no on_forbidden -> default_enrollment
    r = await client.post("/v2/query", json=Q, headers=bearer(outsider))
    assert "g=users" in _err(r)["enrollment"]["url"]


async def test_403_without_any_enrollment_configured(client, install_auth, fake_cilogon):
    doc = base_auth_doc(default_enrollment=None)
    install_auth(doc)
    r = await client.post("/v2/query", json=Q, headers=bearer(fake_cilogon.issue_token([])))
    assert r.status_code == 403
    assert "enrollment" not in _err(r)


# --- anonymous hint ------------------------------------------------------------


async def test_anonymous_hint_headers_and_body(client, install_auth, fake_cilogon):
    install_auth()
    h = sequence_hash(Q["sequence"])
    notice = {"message": "Sign in for unlimited queries.", "url": ENROLL_URL}

    r = await client.post("/v1/query", json=Q)
    assert r.status_code == 200
    assert r.json() == {
        "results": [{"seq_hash": h, "found": False, "hits": [], "in_flight": []}],
        "notice": notice}
    assert r.headers["x-access-hint"] == notice["message"]
    assert r.headers["x-access-hint-url"] == notice["url"]

    # valid token outside every group: still served, still hinted
    r = await client.post("/v1/query", json=Q, headers=bearer(fake_cilogon.issue_token([])))
    assert r.json()["notice"] == notice

    # members and key callers: body exactly as before, no hint
    for headers in (bearer(fake_cilogon.issue_token([USERS])), KEY):
        r = await client.post("/v1/query", json=Q, headers=headers)
        assert r.json() == {
            "results": [{"seq_hash": h, "found": False, "hits": [], "in_flight": []}]}
        assert "x-access-hint" not in r.headers


async def test_no_hint_when_route_sets_none(client, install_auth):
    doc = base_auth_doc()
    del _route(doc, "/v1/query")["anonymous_hint"]
    install_auth(doc)
    r = await client.post("/v1/query", json=Q)
    assert "notice" not in r.json()
    assert "x-access-hint" not in r.headers


async def test_hint_headers_are_cors_exposed(client, install_auth):
    install_auth()
    r = await client.post("/v1/query", json=Q, headers={"Origin": "https://osg-htc.org"})
    exposed = r.headers["access-control-expose-headers"].lower()
    assert "x-access-hint-url" in exposed and "x-ratelimit-remaining" in exposed


# --- identity provider outage ----------------------------------------------------


async def test_outage_first_sight_token_follows_on_idp_unavailable(
    client, install_auth, fake_cilogon
):
    install_auth()
    tok = fake_cilogon.issue_token([USERS, ADMINS])
    fake_cilogon.mode = "timeout"
    r = await client.post("/v2/query", json=Q, headers=bearer(tok))
    assert r.status_code == 503
    assert _err(r)["code"] == "idp_unavailable"
    assert "retry-after" in r.headers
    assert (await client.get("/v1/admin/config", headers=bearer(tok))).status_code == 503
    # /v1/query: on_idp_unavailable: anonymous -> still answered, as anonymous
    r = await client.post("/v1/query", json=Q, headers=bearer(tok))
    assert r.status_code == 200 and "notice" in r.json()
    # key callers are unaffected
    assert (await client.get("/v1/admin/config", headers=ADMIN_KEY)).status_code == 200
    # not negative-cached: works as soon as CILogon is back
    fake_cilogon.mode = "ok"
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200


async def test_outage_cached_token_per_tier_stale_claims(
    client, install_auth, fake_cilogon, clock
):
    install_auth()
    tok = fake_cilogon.issue_token([USERS, ADMINS])
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200
    assert (await client.get("/v1/admin/config", headers=bearer(tok))).status_code == 200

    fake_cilogon.mode = "error"
    clock.advance(120)  # past revalidate_after_seconds
    # stale_claims: allow -> cached claims keep working
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200
    assert (
        await client.post("/v1/uploads/request", json=UPLOAD, headers=bearer(tok))
    ).status_code == 200
    r = await client.post("/v1/query", json=Q, headers=bearer(tok))
    assert r.status_code == 200 and "notice" not in r.json()  # member tier, not anonymous
    # stale_claims: deny on admin -> fails closed
    assert (await client.get("/v1/admin/config", headers=bearer(tok))).status_code == 503

    # hard expiry at nbf + lifetime: gone, even on allow tiers
    clock.advance(900)
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code in (401, 503)


async def test_on_idp_unavailable_401(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    _route(doc, "/v2/query")["on_idp_unavailable"] = 401
    install_auth(doc)
    fake_cilogon.mode = "timeout"
    r = await client.post("/v2/query", json=Q, headers=bearer(fake_cilogon.issue_token([USERS])))
    assert r.status_code == 401


async def test_revoked_membership_applies_after_revalidation_or_evict(
    client, install_auth, fake_cilogon, clock
):
    install_auth()
    tok = fake_cilogon.issue_token([USERS, ADMINS], eppn="gone@example.edu")
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200
    fake_cilogon.set_groups(tok, [])
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200
    r = await client.post(
        "/v1/admin/auth/cache/evict", json={"requester": "gone@example.edu"}, headers=ADMIN_KEY
    )
    assert r.json() == {"removed": 1}
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 403


async def test_wrong_audience_token_is_rejected(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    doc["issuers"]["cilogon"]["accepted_audiences"] = ["cilogon:/client_id/credmon"]
    install_auth(doc)
    other = fake_cilogon.issue_token([USERS, ADMINS], aud="cilogon:/client_id/some-other-app")
    credmon = fake_cilogon.issue_token([USERS], aud="cilogon:/client_id/credmon")
    assert (await client.post("/v2/query", json=Q, headers=bearer(other))).status_code == 401
    assert (await client.post("/v2/query", json=Q, headers=bearer(credmon))).status_code == 200


# --- cache admin routes ----------------------------------------------------------


async def test_cache_admin_routes(client, install_auth, fake_cilogon):
    install_auth()
    tok = fake_cilogon.issue_token([USERS], sub="http://cilogon.org/serverE/users/77")
    await client.post("/v2/query", json=Q, headers=bearer(tok))
    await client.post("/v2/query", json=Q, headers=bearer("junk-token"))

    r = await client.get("/v1/admin/auth/cache", headers=ADMIN_KEY)
    assert r.status_code == 200
    stats = r.json()
    assert set(stats) == {
        "entries", "max_entries", "valid", "stale_unverified", "negative",
        "oldest_fetch_age_seconds", "newest_fetch_age_seconds"}
    assert (stats["valid"], stats["negative"], stats["max_entries"]) == (1, 1, 10000)
    assert tok not in r.text and "users/77" not in r.text

    r = await client.post(
        "/v1/admin/auth/cache/evict",
        json={"sub": "http://cilogon.org/serverE/users/77"}, headers=ADMIN_KEY)
    assert r.json() == {"removed": 1}
    assert (
        await client.post("/v1/admin/auth/cache/evict", json={}, headers=ADMIN_KEY)
    ).status_code == 422
    r = await client.post("/v1/admin/auth/cache/flush", headers=ADMIN_KEY)
    assert r.json() == {"removed": 1}
    # admin tier required
    assert (await client.get("/v1/admin/auth/cache", headers=bearer(tok))).status_code == 403
    assert (await client.post("/v1/admin/auth/cache/flush", headers=KEY)).status_code == 403


# --- requester and publish source ------------------------------------------------


async def _ingestion(db_session):
    row = (
        await db_session.execute(text(
            "select requester, publish_source from public.msa_ingestions "
            "order by created_at desc limit 1"))
    ).one()
    return row.requester, row.publish_source


async def test_upload_requester_comes_from_the_token(
    client, install_auth, fake_cilogon, db_session
):
    install_auth()
    tok = fake_cilogon.issue_token([USERS], eppn="real.person@wisc.edu")
    r = await client.post(
        "/v1/uploads/request", json={**UPLOAD, "requester": "damorales4@wisc.edu"},
        headers=bearer(tok))
    assert r.status_code == 200, r.text
    assert await _ingestion(db_session) == ("real.person@wisc.edu", None)


async def test_admin_group_uploads_publish_as_osg_generated(
    client, install_auth, fake_cilogon, db_session
):
    install_auth()
    tok = fake_cilogon.issue_token([USERS, ADMINS], eppn="admin@wisc.edu")
    r = await client.post("/v1/uploads/request", json=UPLOAD, headers=bearer(tok))
    assert r.status_code == 200, r.text
    assert await _ingestion(db_session) == ("admin@wisc.edu", "OSG-Generated")


async def test_requester_claim_order(client, install_auth, fake_cilogon, db_session):
    install_auth()
    tok = fake_cilogon.issue_token([USERS], eppn=None, email="mail@example.edu")
    await client.post("/v1/uploads/request", json=UPLOAD, headers=bearer(tok))
    assert (await _ingestion(db_session))[0] == "mail@example.edu"


async def test_api_key_upload_keeps_body_requester_and_never_flips(
    client, install_auth, db_session
):
    install_auth()
    r = await client.post(
        "/v1/uploads/request", json={**UPLOAD, "requester": "damorales4@wisc.edu"}, headers=KEY)
    assert r.status_code == 200, r.text
    assert await _ingestion(db_session) == ("damorales4@wisc.edu", None)


async def test_admin_config_records_who_changed_it(client, install_auth, fake_cilogon, db_session):
    install_auth()
    tok = fake_cilogon.issue_token([ADMINS], eppn="admin@wisc.edu")
    r = await client.put(
        "/v1/admin/config", json={"reap_grace_hours": 5}, headers=bearer(tok))
    assert r.status_code == 200, r.text
    by = (await db_session.execute(text(
        "select updated_by from public.app_settings where key = 'reap_grace_hours'"
    ))).scalar_one()
    assert by == "admin@wisc.edu"


# --- monitor mode --------------------------------------------------------------


async def test_monitor_keeps_key_gates_and_accepts_tokens(client, install_auth, fake_cilogon):
    doc = base_auth_doc(enforcement="monitor")
    _route(doc, "/v1/query")["tiers"][1]["rate_limit"] = {"per_minute": 1, "burst": 1, "key": "ip"}
    install_auth(doc)

    # query routes: open and unlimited, body unchanged (no notice)
    for _ in range(4):
        r = await client.post("/v1/query", json=Q)
        assert r.status_code == 200 and "notice" not in r.json()
        assert "x-access-hint" not in r.headers
    assert (await client.post("/v2/query", json=Q)).status_code == 200
    assert (await client.post("/v2/query", json=Q, headers=bearer("bogus"))).status_code == 200
    r = await client.post("/v2/query", json=Q, headers=bearer(fake_cilogon.issue_token([])))
    assert r.status_code == 200

    # uploads/admin: never open
    r = await client.post("/v1/uploads/request", json=UPLOAD)
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/json")  # no device stream
    assert (await client.get("/v1/admin/config")).status_code == 401
    assert (
        await client.post("/v1/uploads/request", json=UPLOAD, headers={"X-API-Key": "wrong"})
    ).status_code == 401
    assert (await client.get("/v1/admin/config", headers=KEY)).status_code == 403
    assert (
        await client.post("/v1/uploads/request", json=UPLOAD, headers=bearer("bogus"))
    ).status_code == 401
    r = await client.post(
        "/v1/uploads/request", json=UPLOAD, headers=bearer(fake_cilogon.issue_token([])))
    assert r.status_code == 403
    # ... and both a key and a satisfying token get in
    assert (await client.get("/v1/admin/config", headers=ADMIN_KEY)).status_code == 200
    assert (
        await client.get("/v1/admin/config", headers=bearer(fake_cilogon.issue_token([ADMINS])))
    ).status_code == 200
    r = await client.post(
        "/v1/uploads/request", json=UPLOAD, headers=bearer(fake_cilogon.issue_token([USERS])))
    assert r.status_code == 200, r.text


async def test_monitor_counts_what_it_would_have_done(client, install_auth):
    from prometheus_client import REGISTRY

    def val(name, **labels):
        return REGISTRY.get_sample_value(name, labels) or 0.0

    doc = base_auth_doc(enforcement="monitor")
    _route(doc, "/v1/query")["tiers"][1]["rate_limit"] = {"per_minute": 1, "burst": 1, "key": "ip"}
    install_auth(doc)
    limited = dict(route="/v1/query", tier="1", result="would_limit")
    rejected = dict(method="none", result="would_reject")
    before = (val("af3cache_rate_limit_total", **limited), val("af3cache_auth_total", **rejected))
    for _ in range(3):
        await client.post("/v1/query", json=Q)
    await client.post("/v2/query", json=Q)
    assert val("af3cache_rate_limit_total", **limited) == before[0] + 2
    assert val("af3cache_auth_total", **rejected) == before[1] + 1


# --- disabled ------------------------------------------------------------------


async def test_disabled_is_the_pre_oidc_behaviour(client, install_auth, fake_cilogon):
    install_auth(enabled=False)
    tok = fake_cilogon.issue_token([USERS, ADMINS])
    assert (await client.post("/v1/query", json=Q)).json().keys() == {"results"}
    assert (await client.post("/v2/query", json=Q)).status_code == 200
    r = await client.post("/v1/uploads/request", json=UPLOAD)
    assert r.status_code == 401 and r.json() == {"detail": "missing upload credential"}
    assert (await client.post("/v1/uploads/request", json=UPLOAD, headers=KEY)).status_code == 200
    # tokens mean nothing while disabled, and CILogon is never contacted
    assert (
        await client.post("/v1/uploads/request", json=UPLOAD, headers=bearer(tok))
    ).status_code == 401
    r = await client.get("/v1/admin/config")
    assert r.status_code == 401 and r.json() == {"detail": "invalid or missing admin key"}
    assert (await client.get("/v1/admin/config", headers=KEY)).status_code == 401
    assert (await client.get("/v1/admin/config", headers=ADMIN_KEY)).status_code == 200
    assert sum(fake_cilogon.calls.values()) == 0


# --- startup -------------------------------------------------------------------


def test_app_refuses_a_policy_that_misses_a_route(install_auth):
    doc = base_auth_doc()
    doc["routes"] = [r for r in doc["routes"] if r["match"]["path"] != "/v1/stats"]
    with pytest.raises(AuthConfigError, match=r"not covered.*GET /v1/stats"):
        install_auth(doc)


def test_every_route_of_the_app_is_bound_by_the_shipped_example():
    from fastapi.routing import APIRoute

    from app.main import app

    bound = app.state.auth.bound
    for r in app.routes:
        if isinstance(r, APIRoute):
            for m in r.methods:
                assert (r.path, m) in bound, (r.path, m)
    assert bound[("/v1/admin/auth/cache/flush", "POST")].match.path == "/v1/admin/**"


# --- hardening found in review ---------------------------------------------------


async def test_a_key_sent_as_bearer_never_reaches_the_identity_provider(
    client, install_auth, fake_cilogon
):
    install_auth()
    for headers in (
        {"X-API-Key": "test-key", "Authorization": "Bearer admin-test-key"},
        {"X-API-Key": "test-key", "Authorization": "Bearer test-key"},
        {"X-API-Key": "wrong", "Authorization": "Bearer admin-test-key"},
        {"Authorization": "Bearer test-key"},
    ):
        r = await client.get("/v1/admin/config", headers=headers)
        assert r.status_code in (200, 403), headers
    r = await client.get(
        "/v1/admin/config",
        headers={"X-API-Key": "test-key", "Authorization": "Bearer admin-test-key"})
    assert r.status_code == 200  # either header may carry the key that fits
    assert fake_cilogon.calls["userinfo"] == 0


# raw bytes: httpx refuses to encode a non-ASCII str header itself
BAD_KEY = {"X-API-Key": "k\u00e9y".encode("latin-1")}


async def test_non_ascii_credentials_are_401_not_500(client, install_auth):
    for mode in ({}, {"enforcement": "monitor"}, {"enabled": False}):
        install_auth(**mode)
        r = await client.post("/v1/uploads/request", json=UPLOAD, headers=BAD_KEY)
        assert r.status_code == 401, mode
        r = await client.get("/v1/admin/config", headers=BAD_KEY)
        assert r.status_code == 401, mode
    install_auth()
    assert (
        await client.post("/v1/query", json=Q, headers=BAD_KEY)
    ).status_code == 401


async def test_monitor_never_refuses_a_key_that_works_today(client, install_auth):
    doc = base_auth_doc(enforcement="monitor")
    _route(doc, "/v1/uploads/**")["tiers"][0]["credentials"] = ["bearer", "device"]
    _route(doc, "/v1/admin/**")["tiers"][0]["credentials"] = ["bearer", "device"]
    install_auth(doc)
    assert (await client.post("/v1/uploads/request", json=UPLOAD, headers=KEY)).status_code == 200
    assert (await client.get("/v1/admin/config", headers=ADMIN_KEY)).status_code == 200
    assert (await client.get("/v1/admin/config", headers=KEY)).status_code == 403


async def test_monitor_and_disabled_never_open_a_key_gated_path(client, install_auth):
    for top in ({"enforcement": "monitor"}, {"enabled": False}):
        # an anonymous tier on uploads
        doc = base_auth_doc(**top)
        up = _route(doc, "/v1/uploads/**")
        up["on_no_credential"] = "anonymous"
        up["tiers"].append({"who": "anonymous"})
        install_auth(doc)
        assert (await client.post("/v1/uploads/request", json=UPLOAD)).status_code == 401, top
        # an admin path declared public
        doc = base_auth_doc(**top)
        doc["routes"].insert(0, {"match": {"path": "/v1/admin/config"}, "public": True})
        install_auth(doc)
        assert (await client.get("/v1/admin/config")).status_code == 401, top
        assert (await client.get("/v1/admin/config", headers=ADMIN_KEY)).status_code == 200, top


# --- route options (/v2/query similarity_search) ---------------------------------

SIM = {**Q, "similarity_search": True}
SIM_ROUTE = "/v2/query#similarity_search"


@pytest.fixture
def similarity_stub():
    from app.main import app
    from app.services.deps import get_similarity_service
    from app.services.similarity.service import StubSimilarityService

    s = StubSimilarityService()
    app.dependency_overrides[get_similarity_service] = lambda: s
    yield s
    app.dependency_overrides.pop(get_similarity_service, None)


def _with_option(tiers: list[dict], *, doc: dict | None = None, **option) -> dict:
    doc = doc or base_auth_doc()
    _route(doc, "/v2/query")["options"] = {"similarity_search": {"tiers": tiers, **option}}
    return doc


async def test_option_without_a_block_follows_the_route(
    client, install_auth, fake_cilogon, similarity_stub
):
    runtime = install_auth()
    r = await client.post("/v2/query", json=SIM, headers=bearer(fake_cilogon.issue_token([USERS])))
    assert r.status_code == 200, r.text
    assert len(similarity_stub.calls) == 1
    assert not any("#" in key for key in runtime.rate._buckets)


async def test_option_has_its_own_tiers(client, install_auth, fake_cilogon, similarity_stub):
    install_auth(_with_option([{"who": ["admins"]}], on_forbidden="admin"))
    member = bearer(fake_cilogon.issue_token([USERS]))
    both = bearer(fake_cilogon.issue_token([USERS, ADMINS]))

    # the route still admits a member; only the flag is refused
    assert (await client.post("/v2/query", json=Q, headers=member)).status_code == 200
    r = await client.post("/v2/query", json=SIM, headers=member)
    assert r.status_code == 403
    err = _err(r)
    assert err["code"] == "forbidden" and err["option"] == "similarity_search"
    assert err["enrollment"] == {"url": ENROLL_URL, "message": "Admin access is granted by staff."}
    assert similarity_stub.calls == []

    r = await client.post("/v2/query", json=SIM, headers=both)
    assert r.status_code == 200, r.text
    assert len(similarity_stub.calls) == 1

    # the route's own policy comes first: an admin who is not a member never
    # reaches the option
    r = await client.post(
        "/v2/query", json=SIM, headers=bearer(fake_cilogon.issue_token([ADMINS])))
    assert r.status_code == 403 and "option" not in _err(r)


async def test_option_403_does_not_depend_on_the_data(
    client, install_auth, fake_cilogon, db_session, similarity_stub
):
    from tests.test_query import _seed_entry, _seed_sequence

    _, sid = await _seed_sequence(db_session, Q["sequence"])
    await _seed_entry(db_session, sid, "OSG-Generated", "osdf:///x.a3m", size=5, sha=SHA, n=1)
    install_auth(_with_option([{"who": ["admins"]}]))
    member = bearer(fake_cilogon.issue_token([USERS]))
    # an exact hit would never run a search, and is refused all the same
    assert (await client.post("/v2/query", json=SIM, headers=member)).status_code == 403
    # a lax-but-valid spelling of the flag cannot slip past the gate
    r = await client.post(
        "/v2/query", json={**Q, "similarity_search": "yes"}, headers=member)
    assert r.status_code == 403


async def test_option_limits_are_separate_and_charged_only_when_a_search_runs(
    client, install_auth, fake_cilogon, db_session, similarity_stub, clock
):
    from tests.test_query import _seed_entry, _seed_sequence

    hit_seq = "MKTAYIAKQRQISFVKSHFSRQ"
    _, sid = await _seed_sequence(db_session, hit_seq)
    await _seed_entry(db_session, sid, "OSG-Generated", "osdf:///x.a3m", size=5, sha=SHA, n=1)
    runtime = install_auth(_with_option([
        {"who": ["users"], "rate_limit": {"per_minute": 60, "burst": 1, "key": "identity"}},
    ]))
    tok = fake_cilogon.issue_token([USERS])
    h = bearer(tok)

    # exact hits with the flag set never touch the option's bucket
    for _ in range(3):
        r = await client.post(
            "/v2/query", json={"sequence": hit_seq, "similarity_search": True}, headers=h)
        assert r.status_code == 200, r.text
    assert similarity_stub.calls == []

    assert (await client.post("/v2/query", json=SIM, headers=h)).status_code == 200
    r = await client.post("/v2/query", json=SIM, headers=h)
    assert r.status_code == 429
    err = _err(r)
    assert err["code"] == "rate_limited" and err["option"] == "similarity_search"
    assert int(r.headers["retry-after"]) == err["retry_after"] >= 1
    assert len(similarity_stub.calls) == 1

    # the route's own bucket is a different one: plain queries carry on
    for _ in range(3):
        assert (await client.post("/v2/query", json=Q, headers=h)).status_code == 200
    sub = fake_cilogon.tokens[tok]["sub"]
    assert f"/v2/query#similarity_search|0|https://cilogon.test|{sub}" in runtime.rate._buckets
    assert f"/v2/query|0|https://cilogon.test|{sub}" in runtime.rate._buckets

    clock.advance(1.01)
    assert (await client.post("/v2/query", json=SIM, headers=h)).status_code == 200


async def test_option_tier_order_and_concurrency(
    client, install_auth, fake_cilogon, similarity_stub
):
    runtime = install_auth(_with_option([
        {"who": ["admins"], "rate_limit": "none"},
        {"who": ["users"], "concurrency": {"max_in_flight": 1, "key": "identity"}},
    ]))
    tok = fake_cilogon.issue_token([USERS])
    admin_tok = fake_cilogon.issue_token([USERS, ADMINS])
    for _ in range(3):  # the slot is released after every search
        assert (await client.post("/v2/query", json=SIM, headers=bearer(tok))).status_code == 200
    assert len(runtime.concurrency) == 0

    def slot(token: str, tier: int) -> str:
        sub = fake_cilogon.tokens[token]["sub"]
        return f"/v2/query#similarity_search|{tier}|https://cilogon.test|{sub}"

    assert runtime.concurrency.acquire(slot(tok, 1), 1)
    r = await client.post("/v2/query", json=SIM, headers=bearer(tok))
    assert r.status_code == 429
    assert r.headers["retry-after"] == "1"
    assert _err(r)["option"] == "similarity_search"
    # ... while the same caller's plain queries are not capped by it
    assert (await client.post("/v2/query", json=Q, headers=bearer(tok))).status_code == 200
    runtime.concurrency.release(slot(tok, 1))

    # first matching option tier wins: admins are uncapped
    assert runtime.concurrency.acquire(slot(admin_tok, 1), 1)
    r = await client.post("/v2/query", json=SIM, headers=bearer(admin_tok))
    assert r.status_code == 200, r.text


async def test_option_in_monitor_and_disabled_applies_nothing(
    client, install_auth, fake_cilogon, similarity_stub
):
    from prometheus_client import REGISTRY

    def val(name, **labels):
        return REGISTRY.get_sample_value(name, labels) or 0.0

    tiers = [{"who": ["admins"], "rate_limit": {"per_minute": 1, "burst": 1, "key": "ip"}}]
    install_auth(_with_option(tiers, doc=base_auth_doc(enforcement="monitor")))
    refused = dict(route=SIM_ROUTE, tier="none")
    limited = dict(route=SIM_ROUTE, tier="0", result="would_limit")
    before = (
        val("af3cache_access_tier_total", **refused),
        val("af3cache_rate_limit_total", **limited),
    )
    member = bearer(fake_cilogon.issue_token([USERS]))
    admin = bearer(fake_cilogon.issue_token([USERS, ADMINS]))
    assert (await client.post("/v2/query", json=SIM)).status_code == 200
    assert (await client.post("/v2/query", json=SIM, headers=member)).status_code == 200
    for _ in range(3):
        assert (await client.post("/v2/query", json=SIM, headers=admin)).status_code == 200
    assert len(similarity_stub.calls) == 5
    assert val("af3cache_access_tier_total", **refused) == before[0] + 2
    assert val("af3cache_rate_limit_total", **limited) == before[1] + 2

    install_auth(_with_option(tiers, doc=base_auth_doc(enabled=False)))
    for _ in range(3):
        assert (await client.post("/v2/query", json=SIM)).status_code == 200
    assert val("af3cache_access_tier_total", **refused) == before[0] + 2


def test_app_refuses_an_option_no_route_supports(install_auth):
    doc = base_auth_doc()
    _route(doc, "/v2/query")["options"] = {"similarty_search": {"tiers": [{"who": ["users"]}]}}
    with pytest.raises(
        AuthConfigError, match=r"similarty_search.*supported here: similarity_search"
    ):
        install_auth(doc)
    doc = base_auth_doc()
    _route(doc, "/v1/query")["options"] = {"similarity_search": {"tiers": [{"who": ["users"]}]}}
    with pytest.raises(AuthConfigError, match=r"'/v1/query'.*supported here: none"):
        install_auth(doc)
