"""The `af3cache.access` line: one per request, saying who called, with what,
and what happened. Driven through the real app and its middleware stack."""

from __future__ import annotations

import logging

import pytest

from app.core.logging import RedactSecretsFilter
from app.core.middleware import AccessLogMiddleware, _fmt, access_line
from tests.fake_cilogon import ADMINS, USERS, base_auth_doc

KEY = {"X-API-Key": "test-key"}
Q = {"sequence": "MKTAYIAKQR"}
SIM = {**Q, "similarity_search": True}
SHA = "a" * 64


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _route(doc: dict, path: str) -> dict:
    return next(r for r in doc["routes"] if r["match"]["path"] == path)


@pytest.fixture
def lines(caplog):
    """Access log lines emitted so far, each parsed into a dict; `clear()`
    forgets them."""
    caplog.set_level(logging.INFO, logger="af3cache.access")

    class Lines:
        def raw(self) -> list[str]:
            return [r.getMessage() for r in caplog.records if r.name == "af3cache.access"]

        def __call__(self) -> list[dict[str, str]]:
            out = []
            for text in self.raw():
                method, path, *rest = text.split(" ")
                out.append({"method": method, "path": path,
                            **dict(kv.split("=", 1) for kv in rest)})
            return out

        def last(self) -> dict[str, str]:
            return self()[-1]

        def clear(self) -> None:
            caplog.clear()

    return Lines()


@pytest.fixture
def similarity_stub():
    from app.main import app
    from app.services.deps import get_similarity_service
    from app.services.similarity.service import StubSimilarityService

    s = StubSimilarityService()
    app.dependency_overrides[get_similarity_service] = lambda: s
    yield s
    app.dependency_overrides.pop(get_similarity_service, None)


async def test_anonymous_query_and_quiet_routes(client, install_auth, lines):
    install_auth()
    await client.get("/healthz")
    await client.get("/v1/stats")
    await client.post("/v1/query?auth=none", json=Q)
    got = lines()
    assert [x["route"] for x in got] == ["/v1/stats", "/v1/query"]  # no /healthz
    stats, query = got
    assert stats["auth"] == "public" and stats["status"] == "200"
    assert query["method"] == "POST" and query["path"] == "/v1/query"  # no query string
    assert query["auth"] == "anonymous"
    assert (query["result"], query["tier"], query["status"]) == ("ok", "1", "200")
    assert (query["query"], query["seqs"], query["hits"]) == ("miss", "1", "0")
    assert float(query["ms"]) >= 0 and query["ip"]
    assert "who" not in query and "sub" not in query and "token_cache" not in query


async def test_bearer_identity_and_token_cache_outcome(
    client, install_auth, fake_cilogon, lines, db_session
):
    from tests.test_query import _seed_entry, _seed_sequence

    _, sid = await _seed_sequence(db_session, Q["sequence"])
    await _seed_entry(db_session, sid, "OSG-Generated", "osdf:///x.a3m", size=5, sha=SHA, n=1)
    install_auth()
    tok = fake_cilogon.issue_token(
        [USERS], sub="http://cilogon.org/serverE/users/7", eppn="alice@example.edu")
    await client.post("/v2/query", json=Q, headers=bearer(tok))
    await client.post("/v2/query", json=Q, headers=bearer(tok))
    first, second = lines()
    assert first["token_cache"] == "miss" and second["token_cache"] == "hit"
    for x in (first, second):
        assert (x["auth"], x["result"], x["tier"]) == ("bearer", "ok", "0")
        assert x["who"] == "alice@example.edu"
        assert x["sub"] == "http://cilogon.org/serverE/users/7"
        assert x["groups"] == "users"
        assert (x["query"], x["hits"], x["match"]) == ("hit", "1", "exact")
    assert tok not in "\n".join(lines.raw())


async def test_refusals_say_why_and_who(client, install_auth, fake_cilogon, lines):
    install_auth()
    await client.post("/v2/query", json=Q, headers=bearer("bogus-token"))
    x = lines.last()
    assert (x["status"], x["auth"], x["result"]) == ("401", "bearer", "unauthenticated")
    assert x["token_cache"] == "rejected" and x["reason"]
    assert "bogus-token" not in "\n".join(lines.raw())

    # a negative-cached token is refused without asking CILogon again
    await client.post("/v2/query", json=Q, headers=bearer("bogus-token"))
    assert lines.last()["token_cache"] == "negative_hit"

    outsider = fake_cilogon.issue_token([ADMINS], eppn="bob@example.edu")
    await client.post("/v2/query", json=Q, headers=bearer(outsider))
    x = lines.last()
    assert (x["status"], x["result"], x["who"]) == ("403", "forbidden", "bob@example.edu")
    assert x["groups"] == "admins" and "tier" not in x

    await client.post("/v2/query?auth=none", json=Q)
    x = lines.last()
    assert (x["status"], x["auth"], x["result"], x["reason"]) == (
        "401", "none", "unauthenticated", "no_credential")

    await client.post("/v1/uploads/request", json={}, headers={"X-API-Key": "wrong-key"})
    x = lines.last()
    assert (x["status"], x["auth"], x["reason"]) == ("401", "api_key", "invalid_api_key")
    assert len(x["key"]) == 12 and "wrong-key" not in "\n".join(lines.raw())


async def test_key_caller_is_a_fingerprint(client, install_auth, lines):
    install_auth()
    await client.get("/v1/admin/config", headers={"X-API-Key": "admin-test-key"})
    x = lines.last()
    assert (x["auth"], x["result"], x["status"]) == ("admin_key", "ok", "200")
    assert len(x["key"]) == 12 and "who" not in x
    assert "admin-test-key" not in "\n".join(lines.raw())


async def test_route_and_option_limits(
    client, install_auth, fake_cilogon, lines, similarity_stub
):
    doc = base_auth_doc()
    v2 = _route(doc, "/v2/query")
    v2["tiers"][0]["rate_limit"] = {"per_minute": 60, "burst": 3, "key": "identity"}
    v2["options"] = {"similarity_search": {"tiers": [
        {"who": ["users"], "rate_limit": {"per_minute": 60, "burst": 1, "key": "identity"}}]}}
    install_auth(doc)
    h = bearer(fake_cilogon.issue_token([USERS], eppn="alice@example.edu"))

    await client.post("/v2/query", json=SIM, headers=h)
    x = lines.last()
    assert (x["status"], x["result"], x["option"]) == ("200", "ok", "similarity_search:0")
    assert x["query"] == "miss"

    await client.post("/v2/query", json=SIM, headers=h)
    x = lines.last()
    assert (x["status"], x["result"], x["reason"]) == ("429", "rate_limited", "rate")
    assert x["option"] == "similarity_search:limited" and x["who"] == "alice@example.edu"

    await client.post("/v2/query", json=Q, headers=h)  # third: the route's burst is spent
    await client.post("/v2/query", json=Q, headers=h)
    x = lines.last()
    assert (x["status"], x["result"], x["reason"]) == ("429", "rate_limited", "rate")
    assert "option" not in x and x["tier"] == "0"


async def test_option_denied(client, install_auth, fake_cilogon, lines, similarity_stub):
    doc = base_auth_doc()
    _route(doc, "/v2/query")["options"] = {
        "similarity_search": {"tiers": [{"who": ["admins"]}]}}
    install_auth(doc)
    await client.post(
        "/v2/query", json=SIM, headers=bearer(fake_cilogon.issue_token([USERS])))
    x = lines.last()
    assert (x["status"], x["result"], x["option"]) == (
        "403", "forbidden", "similarity_search:denied")


async def test_monitor_shows_what_enforce_would_do(client, install_auth, fake_cilogon, lines):
    install_auth(base_auth_doc(enforcement="monitor"))
    await client.post("/v2/query", json=Q)
    x = lines.last()
    assert (x["status"], x["result"], x["reason"]) == ("200", "would_reject", "device_flow")

    outsider = fake_cilogon.issue_token([], eppn="carol@example.edu")
    await client.post("/v2/query", json=Q, headers=bearer(outsider))
    x = lines.last()
    assert (x["status"], x["result"], x["reason"]) == ("200", "would_reject", "forbidden")
    assert x["who"] == "carol@example.edu"


async def test_disabled_policy_still_logs(client, install_auth, lines):
    install_auth(enabled=False)
    await client.post("/v1/query", json=Q)
    assert lines.last()["result"] == "ok"
    await client.post("/v1/uploads/request", json={})
    x = lines.last()
    assert (x["status"], x["result"], x["reason"]) == ("401", "unauthenticated", "no_credential")
    await client.post("/v1/uploads/request", json={}, headers=KEY)
    x = lines.last()
    assert (x["auth"], x["result"]) == ("api_key", "ok") and len(x["key"]) == 12


async def test_unmatched_paths_are_one_safe_line(client, install_auth, lines):
    install_auth()
    await client.get("/nope/a b\"c")
    (raw,) = lines.raw()
    assert "\n" not in raw and "route=<unmatched>" in raw and "status=404" in raw


def test_values_cannot_forge_fields_or_lines():
    assert _fmt("alice@example.edu") == "alice@example.edu"
    assert _fmt(frozenset({"users", "admins"})) == "admins,users"
    assert _fmt("a b") == '"a b"'
    forged = _fmt('x status=200\nINFO af3cache.access GET /fake')
    assert "\n" not in forged and forged.startswith('"') and "\\n" in forged
    assert _fmt("") == '""'
    assert len(_fmt("x" * 5000)) < 300
    scope = {
        "type": "http", "method": "GET", "path": "/v1/q\nuery", "client": ("1.2.3.4", 5),
        "state": {"access_log": {"who": 'eve" result=ok', "auth": "bearer", "zz": 1}},
    }
    line = access_line(scope, 200, 0.0123)
    # the forged ` result=ok` stays inside one quoted value
    assert "\n" not in line and 'who="eve\\" result=ok"' in line
    assert line.endswith("zz=1") and "ms=12.3" in line and "ip=1.2.3.4" in line


def test_redaction_filter_leaves_the_line_readable():
    record = logging.LogRecord(
        "af3cache.access", logging.INFO, __file__, 1, "%s",
        ("POST /v2/query route=/v2/query status=200 auth=api_key result=ok "
         "key=0123456789ab token_cache=hit option=similarity_search:0",), None,
    )
    RedactSecretsFilter().filter(record)
    text = record.getMessage()
    assert "redacted" not in text and "token_cache=hit" in text and "auth=api_key" in text


async def test_a_logging_failure_never_breaks_the_request(monkeypatch):
    import app.core.middleware as mw

    def boom(*a, **k):
        raise RuntimeError("log formatting broke")

    monkeypatch.setattr(mw, "access_line", boom)
    sent = []

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        sent.append(message["type"])

    await AccessLogMiddleware(inner)({"type": "http", "method": "GET", "path": "/"}, None, send)
    assert sent == ["http.response.start", "http.response.body"]


def test_uvicorn_access_lines_are_replaced():
    from app.core.logging import configure_logging

    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        configure_logging()
        assert not logging.getLogger("uvicorn.access").isEnabledFor(logging.INFO)
        assert logging.getLogger("af3cache.access").isEnabledFor(logging.INFO)
    finally:
        root.handlers[:], root.level = saved[0], saved[1]
        root.setLevel(saved[1])


async def test_device_login_is_one_line_with_the_final_identity(
    client, install_auth, fake_cilogon, lines
):
    from app.main import app
    from tests.asgi_helper import asgi_request

    install_auth()
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert r.status == 200 and r.complete
    (x,) = lines()
    # the held request ends as the signed-in caller, not as "no credential"
    assert (x["auth"], x["result"], x["device"]) == ("device", "ok", "approved")
    assert x["sub"] and x["tier"] == "0" and x["query"] == "miss"
    text = "\n".join(lines.raw())
    for secret in (*fake_cilogon.issued_device_tokens, *fake_cilogon.device_codes):
        assert secret not in text

    lines.clear()
    fake_cilogon.device_outcome = "deny"
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    (x,) = lines()
    assert (x["auth"], x["result"], x["device"]) == ("none", "device_flow", "denied")
