"""scripts/auth_probe.py --similarity-search: the expectation it derives from
auth.yaml, checked against the real app (no CILogon login; the token comes
from the fake)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.core.auth_config import parse_auth_config
from tests.fake_cilogon import ADMINS, USERS, base_auth_doc

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "auth_probe.py"
_spec = importlib.util.spec_from_file_location("auth_probe", _SCRIPT)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

LIMITED = [{"who": ["users"], "rate_limit": {"per_minute": 1, "key": "identity"}}]


@pytest.fixture(autouse=True)
def similarity_stub():
    from app.main import app
    from app.services.deps import get_similarity_service
    from app.services.similarity.service import StubSimilarityService

    s = StubSimilarityService()
    app.dependency_overrides[get_similarity_service] = lambda: s
    yield s
    app.dependency_overrides.pop(get_similarity_service, None)


def _doc(tiers=None, **top):
    doc = base_auth_doc(**top)
    route = next(r for r in doc["routes"] if r["match"]["path"] == "/v2/query")
    if tiers is not None:
        route["options"] = {"similarity_search": {"tiers": tiers}}
    return doc


def test_expectations_from_the_file():
    users, admins, nobody = frozenset({"users"}), frozenset({"users", "admins"}), frozenset()

    def expect(doc, groups):
        return probe._expected(parse_auth_config(doc), groups)[0]

    assert expect(_doc(), users) == [200]  # no block
    assert expect(_doc(LIMITED), users) == [200, 429]
    assert expect(_doc(LIMITED), nobody) == [403]  # refused by the route
    assert expect(_doc([{"who": ["admins"]}]), users) == [403]
    assert expect(_doc([{"who": ["admins"]}]), admins) == [200]
    burst3 = [{"who": ["users"], "rate_limit": {"per_minute": 60, "burst": 3}}]
    assert expect(_doc(burst3), users) == [200, 200, 200, 429]
    assert expect(_doc([{"who": ["users"], "rate_limit": {"per_minute": 600}}]), users) == [200]
    assert expect(_doc(LIMITED, enforcement="monitor"), users) == [200]
    assert expect(_doc(LIMITED, enabled=False), users) == [200]


async def _run(client, cfg, token, groups):
    return await probe._probe_similarity(
        client, str(client.base_url), token, cfg, frozenset(groups)
    )


async def test_probe_passes_when_the_api_matches_the_file(
    client, install_auth, fake_cilogon, similarity_stub, capsys
):
    cfg = install_auth(_doc(LIMITED)).config
    assert await _run(client, cfg, fake_cilogon.issue_token([USERS]), {"users"})
    out = capsys.readouterr().out
    assert "request 1: 200" in out and "request 2: 429" in out and "PASS" in out
    assert len(similarity_stub.calls) == 1

    cfg = install_auth(_doc([{"who": ["admins"]}])).config
    assert await _run(client, cfg, fake_cilogon.issue_token([USERS]), {"users"})
    assert await _run(client, cfg, fake_cilogon.issue_token([USERS, ADMINS]), {"users", "admins"})


async def test_probe_fails_when_the_api_does_not_enforce_the_file(
    client, install_auth, fake_cilogon, capsys
):
    install_auth(_doc())  # the running api has no option block ...
    stale_file = parse_auth_config(_doc(LIMITED))  # ... the file being checked does
    assert not await _run(client, stale_file, fake_cilogon.issue_token([USERS]), {"users"})
    assert "expected 429" in capsys.readouterr().out


async def test_route_limit_is_not_mistaken_for_the_option_limit(
    client, install_auth, fake_cilogon, capsys
):
    doc = _doc([{"who": ["users"], "rate_limit": {"per_minute": 60, "burst": 2}}])
    route = next(r for r in doc["routes"] if r["match"]["path"] == "/v2/query")
    route["tiers"][0]["rate_limit"] = {"per_minute": 60, "burst": 2, "key": "identity"}
    cfg = install_auth(doc).config
    # the third request is a 429, as expected, but from the route's bucket
    assert not await _run(client, cfg, fake_cilogon.issue_token([USERS]), {"users"})
    out = capsys.readouterr().out
    assert "from the route" in out and "FAIL" in out
