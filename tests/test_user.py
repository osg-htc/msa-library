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
    assert r.json() == {
        "sub": SUB.format(5),
        "issuer": ISSUER,
        "requester": "user5@example.edu",
        "credential": "bearer",
        "groups": groups,
        "can_upload": can_upload,
        "is_admin": is_admin,
    }

    # ... and the routes agree with it
    assert (await _try_upload(client, headers) == 200) is can_upload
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
