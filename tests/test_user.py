"""GET /v1/user: who the Library takes the caller to be.

`can_upload` / `is_admin` come from running the policy of the upload and admin
routes for the caller, so the key test here compares them with what those
routes actually answer.
"""

from __future__ import annotations

import pytest

from tests.fake_cilogon import ADMINS, ISSUER, MEMBERS_ALL, USERS, base_auth_doc
from tests.test_entry_visibility import ANON, KEY, _a3m

URL = "/v1/user"
SUB = "http://cilogon.org/serverE/users/{}"

PERSONAS = {
    # name: (groups in the token, expected policy groups, can_upload, is_admin)
    "member": ([USERS, MEMBERS_ALL], ["users"], True, False),
    "admin": ([USERS, ADMINS], ["admins", "users"], True, True),
    "inactive": ([MEMBERS_ALL], ["enrolled_inactive"], False, False),
    "stranger": (["CO:members:active"], [], False, False),
}
NO_UPLOADS = {"total": 0, "pending": 0, "uploaded": 0, "available": 0, "rejected": 0}


async def _upload_response(client, headers):
    data = _a3m("MKTAYIAKQRQISFVKSHFSRQ")
    return await client.post(
        "/v1/uploads/request",
        json={"sequence": "MKTAYIAKQRQISFVKSHFSRQ", "db_version": "db1",
              "declared_size_bytes": len(data), "declared_sha256": "a" * 64},
        headers=headers,
    )


async def _try_similarity(client, headers) -> int:
    r = await client.post(
        "/v2/query", json={"sequence": "MKTAYIAKQR", "similarity_search": True},
        headers=headers,
    )
    return r.status_code


def _token(fake_cilogon, n, groups, **kw):
    kw.setdefault("eppn", f"user{n}@example.edu")
    kw.setdefault("email", f"user{n}@example.edu")
    return {"Authorization": f"Bearer {fake_cilogon.issue_token(groups, sub=SUB.format(n), **kw)}"}


async def _try_upload(client, headers) -> int:
    data = _a3m("MKTAYIAKQRQISFVKSHFSRQ")
    r = await client.post(
        "/v1/uploads/request",
        json={"sequence": "MKTAYIAKQRQISFVKSHFSRQ", "db_version": "db1",
              "declared_size_bytes": len(data), "declared_sha256": "a" * 64},
        headers=headers,
    )
    return r.status_code


@pytest.mark.parametrize("name", list(PERSONAS))
async def test_identity_groups_and_what_the_policy_grants(
    client, install_auth, fake_cilogon, name
):
    install_auth()
    token_groups, groups, can_upload, is_admin = PERSONAS[name]
    headers = _token(fake_cilogon, 5, token_groups)

    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    enrollment = body.pop("enrollment")
    assert body == {
        "sub": SUB.format(5),
        "issuer": ISSUER,
        "requester": "user5@example.edu",
        "credential": "bearer",
        "groups": groups,
        "can_upload": can_upload,
        "is_admin": is_admin,
        # the shipped policy has no option block: open to whoever /v2/query admits
        "can_use_similarity_search": can_upload,
        "contributions": NO_UPLOADS,
    }

    # ... and the routes agree with it
    assert (await _try_similarity(client, headers) == 200) is body["can_use_similarity_search"]
    upload = await _upload_response(client, headers)
    assert (upload.status_code == 200) is can_upload
    if can_upload:
        assert enrollment is None
    else:
        # exactly the flow the refused upload points at
        assert upload.status_code == 403
        assert enrollment == upload.json()["error"]["enrollment"]
        assert enrollment["url"] and enrollment["message"]
    admin_status = (await client.get("/v1/admin/namespaces", headers=headers)).status_code
    assert (admin_status == 200) is is_admin


async def test_the_answer_follows_the_policy_file(client, install_auth, fake_cilogon):
    """Change who may upload in auth.yaml and /v1/user changes with it."""
    doc = base_auth_doc()
    uploads = next(r for r in doc["routes"] if r["match"]["path"] == "/v1/uploads/**")
    uploads["tiers"] = [{"who": ["admins"], "credentials": ["bearer", "device"]}]
    install_auth(doc)

    member = _token(fake_cilogon, 1, [USERS])
    admin = _token(fake_cilogon, 2, [USERS, ADMINS])
    assert (await client.get(URL, headers=member)).json()["can_upload"] is False
    assert await _try_upload(client, member) == 403
    assert (await client.get(URL, headers=admin)).json()["can_upload"] is True
    assert await _try_upload(client, admin) == 200


async def test_inactive_and_never_enrolled_callers_get_different_flows(
    client, install_auth, fake_cilogon
):
    install_auth()
    inactive = (await client.get(URL, headers=_token(fake_cilogon, 1, [MEMBERS_ALL]))).json()
    stranger = (await client.get(URL, headers=_token(fake_cilogon, 2, []))).json()
    assert inactive["enrollment"] != stranger["enrollment"]
    assert stranger["enrollment"]["url"] == "https://osg-htc.org/alignment-library-enrollment"


async def test_similarity_follows_the_options_own_tiers(client, install_auth, fake_cilogon):
    """With an `options: similarity_search` block that admits admins only, a
    member can use /v2/query but not the option."""
    from app.main import app
    from app.services.deps import get_similarity_service
    from app.services.similarity.service import StubSimilarityService

    doc = base_auth_doc()
    v2 = next(r for r in doc["routes"] if r["match"]["path"] == "/v2/query")
    v2["tiers"][0]["who"] = ["users", "admins"]
    v2["options"] = {"similarity_search": {"tiers": [{"who": ["admins"]}]}}
    install_auth(doc)
    app.dependency_overrides[get_similarity_service] = lambda: StubSimilarityService()
    try:
        for n, token_groups, expected in ((1, [USERS], False), (2, [USERS, ADMINS], True)):
            headers = _token(fake_cilogon, n, token_groups)
            body = (await client.get(URL, headers=headers)).json()
            assert body["can_use_similarity_search"] is expected
            assert (await _try_similarity(client, headers) == 200) is expected
            # the route itself admits both
            r = await client.post("/v2/query", json={"sequence": "MKTAYIAKQR"}, headers=headers)
            assert r.status_code == 200
    finally:
        app.dependency_overrides.pop(get_similarity_service, None)


async def test_contribution_counts_are_the_callers_own(client, install_auth, fake_cilogon):
    from tests import test_entry_visibility as vis
    from tests.test_entry_visibility import _request

    install_auth()
    alice = _token(fake_cilogon, 1, [USERS])
    bob = _token(fake_cilogon, 2, [USERS])
    seqs = [f"MKTAYIAKQRQISFVKSHFSR{c}" for c in "ACDE"]

    from app.main import app
    from app.services.deps import get_osdf_client
    from app.services.osdf_client import StubOsdfClient

    stub = StubOsdfClient()
    app.dependency_overrides[get_osdf_client] = lambda: stub
    try:
        await vis._upload(client, stub, alice, sequence=seqs[0], visibility="private")
        await vis._upload(client, stub, alice, sequence=seqs[1])
        await _request(client, alice, sequence=seqs[2])  # pending
        rejected = await _request(client, alice, sequence=seqs[3])
        stub.objects[rejected["osdf_uri"]] = _a3m(seqs[3], "-other-bytes")
        await client.post(f"/v1/uploads/{rejected['ingestion_id']}/complete", headers=alice)
    finally:
        app.dependency_overrides.pop(get_osdf_client, None)

    assert (await client.get(URL, headers=alice)).json()["contributions"] == {
        "total": 4, "pending": 1, "uploaded": 0, "available": 2, "rejected": 1,
    }
    assert (await client.get(URL, headers=bob)).json()["contributions"] == NO_UPLOADS
    listed = (await client.get("/v1/user/contributions", headers=alice)).json()["items"]
    assert len(listed) == 4


async def test_requester_falls_back_like_uploads_do(client, install_auth, fake_cilogon):
    install_auth()
    r = await client.get(URL, headers=_token(fake_cilogon, 3, [USERS], eppn=None, email=None))
    assert r.json()["requester"] == SUB.format(3)


async def test_needs_a_signed_in_user(client, install_auth):
    install_auth()
    assert (await client.get(URL, headers=KEY)).status_code == 403  # tokens only
    assert (await client.get(URL, headers=ANON)).status_code == 401


async def test_needs_a_signed_in_user_with_token_auth_disabled(client):
    for headers in (KEY, ANON):
        r = await client.get(URL, headers=headers)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
