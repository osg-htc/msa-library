"""POST /v1/entries/{entry_id}/read-token: a read-only token for one object.

With the flag ON: the owner of a private entry gets a token whose only scope
is `storage.read` on exactly that object, signed by the same issuer and key
that sign upload tokens; another user is refused with the 404 an unknown id
gets. With the flag OFF (the default): nothing is minted anywhere, the owner
gets 409 read_tokens_disabled, and another user still gets that same 404.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.core.config import Settings
from app.core.errors import ReadTokensDisabled
from app.core.namespaces import (
    NamespaceConfigError,
    NamespaceEntry,
    NamespaceRegistry,
    ReadTokensConfig,
    load_namespaces,
)
from app.main import app
from app.services.deps import get_capacity_gate, get_namespace_registry, get_token_issuer
from app.services.entry_access import NO_VIEWER, Viewer, get_readable_entry
from app.services.namespace_capacity import NamespaceCapacityGate
from app.services.read_token_service import ReadTokenService
from app.services.token_issuer import (
    WLCG_ANY_AUDIENCE,
    InProcessTokenIssuer,
    LocalSigningTokenIssuer,
    TokenIssuer,
    _pelican_argv,
)
from tests import test_entry_visibility as vis
from tests.conftest import NS_ISSUER
from tests.fake_cilogon import ISSUER
from tests.test_entries import _entry_id
from tests.test_entry_visibility import ANON, KEY, NEIGHBOUR, _upload
from tests.test_query import _seed_entry, _seed_sequence

osdf_stub = vis.osdf_stub
people = vis.people

TTL = 120


class SpyIssuer(TokenIssuer):
    """Counts every token the real issuer signs, by access."""

    def __init__(self, inner: TokenIssuer):
        self.inner = inner
        self.minted: list[tuple[str, str]] = []

    async def issue(self, *, subject, object_uri, ttl_seconds, access="write"):
        self.minted.append((access, object_uri))
        return await self.inner.issue(
            subject=subject, object_uri=object_uri, ttl_seconds=ttl_seconds, access=access
        )

    @property
    def reads(self) -> list[str]:
        return [uri for access, uri in self.minted if access == "read"]


@pytest.fixture
def library(tmp_path):
    """Install a real in-process issuer (generated EC key) over a registry
    whose read-token flag the test chooses. Returns a factory:
    `library(enabled) -> (spy, public_key)`."""
    key = ec.generate_private_key(ec.SECP256R1())
    pem = tmp_path / "ns.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    def _install(enabled: bool):
        reg = NamespaceRegistry(
            entries={
                "af3-msa-library": NamespaceEntry(
                    namespace="af3-msa-library", issuer=NS_ISSUER,
                    private_key=str(pem), capacity_tb=50,
                )
            },
            read_tokens=ReadTokensConfig(enabled=enabled, ttl_seconds=TTL),
        )
        spy = SpyIssuer(
            InProcessTokenIssuer(Settings(token_issuer_impl="inprocess"), namespaces=reg)
        )
        gate = NamespaceCapacityGate(reg, 60)
        app.dependency_overrides[get_namespace_registry] = lambda: reg
        app.dependency_overrides[get_capacity_gate] = lambda: gate
        app.dependency_overrides[get_token_issuer] = lambda: spy
        return spy, key.public_key()

    yield _install
    for dep in (get_namespace_registry, get_capacity_gate, get_token_issuer):
        app.dependency_overrides.pop(dep, None)


async def _token(client, entry_id, headers):
    return await client.post(f"/v1/entries/{entry_id}/read-token", headers=headers)


def _same_as_unknown(r, missing, entry_id, unknown):
    assert r.status_code == missing.status_code
    assert r.content.replace(entry_id.encode(), b"X") == missing.content.replace(
        unknown.encode(), b"X"
    )


# --- flag on -----------------------------------------------------------------------


async def test_owner_gets_a_token_scoped_to_exactly_one_object(
    client, osdf_stub, people, library
):
    spy, public_key = library(True)
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])

    r = await _token(client, eid, people.alice)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"read_token", "token_type", "expires_at"}
    assert body["token_type"] == "Bearer"

    # signed by the namespace key the upload token was signed with
    claims = jwt.decode(
        body["read_token"], public_key, algorithms=["ES256"], audience=WLCG_ANY_AUDIENCE
    )
    object_path = req["osdf_uri"].removeprefix("osdf:///af3-msa-library")
    assert object_path.endswith(f"/{req['ingestion_id']}.a3m")
    assert claims["scope"] == f"storage.read:{object_path}"  # one scope, one object
    assert claims["iss"] == NS_ISSUER
    assert claims["exp"] - claims["iat"] == TTL
    assert datetime.fromisoformat(body["expires_at"]) == datetime.fromtimestamp(
        claims["exp"], UTC
    )
    assert spy.reads == [req["osdf_uri"]]


async def test_another_user_is_refused_like_an_unknown_id(
    client, osdf_stub, people, library
):
    spy, _ = library(True)
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    unknown = str(uuid.uuid4())

    for headers, status in ((people.bob, 404), (people.admin, 404), (KEY, 403), (ANON, 401)):
        r = await _token(client, eid, headers)
        assert r.status_code == status, r.text
        _same_as_unknown(r, await _token(client, unknown, headers), eid, unknown)
    assert (await _token(client, eid, people.bob)).json()["error"]["code"] == "entry_not_found"
    assert spy.reads == []


async def test_any_reader_of_a_public_entry_may_have_a_token(
    client, osdf_stub, people, library
):
    spy, _ = library(True)
    req = await _upload(client, osdf_stub, people.alice)
    eid = await _entry_id(client, people.bob, req["osdf_uri"])
    r = await _token(client, eid, people.bob)
    assert r.status_code == 200
    assert spy.reads == [req["osdf_uri"]]


async def test_entry_in_a_store_without_a_key_is_unsupported(
    client, db_session, people, library
):
    spy, _ = library(True)
    _, sid = await _seed_sequence(db_session, NEIGHBOUR)
    await _seed_entry(db_session, sid, "OSG-Generated", "osdf:///osg-public/data/x.a3m")
    (hit,) = await vis._hits(client, people.alice, sequence=NEIGHBOUR)
    r = await _token(client, hit["entry_id"], people.alice)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "read_token_unsupported"
    assert spy.reads == []


async def test_no_token_for_a_caller_without_an_identity(client, osdf_stub, library):
    # Token auth disabled (the default harness policy): the route is reachable
    # by anyone, nobody has an identity, so nobody gets a token.
    spy, _ = library(True)
    req = await _upload(client, osdf_stub, KEY)
    eid = await _entry_id(client, KEY, req["osdf_uri"])
    for headers in (KEY, ANON):
        r = await _token(client, eid, headers)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
    assert (await _token(client, str(uuid.uuid4()), ANON)).status_code == 404
    assert spy.reads == []


# --- flag off (the default) ----------------------------------------------------------


async def test_disabled_owner_is_told_and_nothing_is_minted(
    client, db_session, osdf_stub, people, library
):
    spy, _ = library(False)
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    unknown = str(uuid.uuid4())

    r = await _token(client, eid, people.alice)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "read_tokens_disabled"

    # someone who may not see the entry learns nothing from the feature being off
    for headers, status in ((people.bob, 404), (people.admin, 404), (KEY, 403), (ANON, 401)):
        r = await _token(client, eid, headers)
        assert r.status_code == status
        _same_as_unknown(r, await _token(client, unknown, headers), eid, unknown)

    # a public entry: its readers get the "not enabled" answer too
    pub = await _upload(client, osdf_stub, people.bob, sequence=NEIGHBOUR)
    pub_id = (await vis._hits(client, people.alice, sequence=NEIGHBOUR))[0]["entry_id"]
    assert (await _token(client, pub_id, people.alice)).status_code == 409

    # the upload tokens were minted; no read token was, by any path
    assert {access for access, _ in spy.minted} == {"write"}
    assert spy.reads == [] and pub["osdf_uri"]

    # and the service itself refuses, not only the route
    viewer = Viewer(issuer=ISSUER, sub=people.alice_sub)
    entry = await get_readable_entry(db_session, eid, viewer)
    with pytest.raises(ReadTokensDisabled):
        await ReadTokenService(spy, spy.inner.namespaces).issue(entry, viewer)
    assert spy.reads == []


async def test_disabled_is_the_default_without_any_configuration(
    client, osdf_stub, people
):
    # No registry override at all: the harness has no namespaces file.
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    r = await _token(client, eid, people.alice)
    assert r.status_code == 409 and r.json()["error"]["code"] == "read_tokens_disabled"
    assert (await _token(client, eid, people.bob)).status_code == 404


async def test_the_readable_decision_gates_the_token(db_session, people, client, osdf_stub):
    """The service only accepts an EntryRecord, and entry_access only builds
    one for a viewer who may read the entry."""
    req = await _upload(client, osdf_stub, people.alice, visibility="private")
    eid = await _entry_id(client, people.alice, req["osdf_uri"])
    assert await get_readable_entry(db_session, eid, NO_VIEWER) is None
    assert await get_readable_entry(
        db_session, eid, Viewer(issuer=ISSUER, sub=people.bob_sub)
    ) is None
    mine = await get_readable_entry(db_session, eid, Viewer(issuer=ISSUER, sub=people.alice_sub))
    assert mine is not None and mine.owned and mine.visibility == "private"


# --- configuration and the issuers ---------------------------------------------------


def test_read_tokens_config_defaults_off_and_validates(namespaces_yaml, tmp_path):
    import yaml

    path = namespaces_yaml()
    assert load_namespaces(path, required=True).read_tokens.enabled is False

    doc = yaml.safe_load(path.read_text())
    doc["read_tokens"] = {"enabled": True, "ttl_seconds": 90}
    path.write_text(yaml.safe_dump(doc))
    cfg = load_namespaces(path, required=True).read_tokens
    assert (cfg.enabled, cfg.ttl_seconds) == (True, 90)

    for bad in ({"enabled": True, "ttl_seconds": 5}, {"enabeld": True}):
        doc["read_tokens"] = bad
        path.write_text(yaml.safe_dump(doc))
        with pytest.raises(NamespaceConfigError):
            load_namespaces(path, required=True)


def test_pelican_cli_read_token_uses_the_read_flag():
    common = dict(issuer="https://i", private_key="/k", scope_path="/a/b.a3m", ttl_seconds=60)
    write = _pelican_argv("pelican", "osdf:///ns/a/b.a3m", **common)
    read = _pelican_argv("pelican", "osdf:///ns/a/b.a3m", access="read", **common)
    assert "--write" in write and "--read" not in write
    assert "--read" in read and "--write" not in read
    assert [a for a in read if a != "--read"] == [a for a in write if a != "--write"]


async def test_local_issuer_read_token_has_only_a_read_scope():
    issuer = LocalSigningTokenIssuer(Settings(token_issuer_impl="local"))
    tok = await issuer.issue(
        subject="s", object_uri="osdf:///ns/a/b.a3m", ttl_seconds=60, access="read"
    )
    claims = jwt.decode(tok.token, options={"verify_signature": False})
    assert claims["scope"] == "storage.read:/ns/a/b.a3m"
