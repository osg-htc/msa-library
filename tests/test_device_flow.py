"""The server-run device login on a held connection.

Driven over raw ASGI (tests/asgi_helper.py) because the failure path leaves
the response deliberately incomplete, which httpx's ASGI transport refuses to
represent. The `client` fixture is requested only for its dependency
overrides (the rolled-back DB session).
"""

from __future__ import annotations

import json
import logging

from app.main import app
from tests.asgi_helper import asgi_request
from tests.fake_cilogon import ADMINS, ISSUER, MEMBERS_ALL, USERS, base_auth_doc

Q = {"sequence": "MKTAYIAKQR"}
UPLOAD = {
    "sequence": "MKTAYIAKQRQISFVKSHFSRQ",
    "db_version": "uniref-2026-01",
    "declared_size_bytes": 500,
    "declared_sha256": "a" * 64,
}
NDJSON = {"Accept": "application/x-ndjson"}


def _route(doc: dict, path: str) -> dict:
    return next(r for r in doc["routes"] if r["match"]["path"] == path)


def _no_token_leak(fake, *texts: str) -> None:
    assert fake.issued_device_tokens, "expected a device login to have completed"
    for tok in fake.issued_device_tokens:
        for t in texts:
            assert tok not in t
    for code in fake.device_codes:
        for t in texts:
            assert code not in t


async def test_plain_text_login_then_result(client, install_auth, fake_cilogon, caplog):
    install_auth()
    fake_cilogon.pending_polls = 2
    with caplog.at_level(logging.DEBUG):
        r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert r.status == 200 and r.complete
    assert r.headers["content-type"].startswith("text/plain")
    link = f"{ISSUER}/device/?user_code={fake_cilogon.last_user_code}"
    assert r.text.startswith(
        "To continue, open this link and approve the request:\n\n"
        f"  {link}\n\n"
        "Waiting for authentication (expires in 10 min) "
    )
    assert "..\nAuthenticated.\n" in r.text  # one dot per pending poll
    body = r.last_json()
    assert body["results"][0]["found"] is False and "notice" not in body
    assert r.text.endswith("\n")
    _no_token_leak(fake_cilogon, r.text, caplog.text)
    assert "id_token" not in r.text and "eyJ" not in r.text


async def test_ndjson_events(client, install_auth, fake_cilogon):
    install_auth()
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert r.complete and r.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(ln) for ln in r.lines]
    assert events[0] == {
        "event": "auth_required",
        "url": f"{ISSUER}/device/?user_code={fake_cilogon.last_user_code}",
        "user_code": fake_cilogon.last_user_code,
        "expires_in": 600,
    }
    assert events[1] == {"event": "waiting"}
    assert events[-1]["event"] == "result" and events[-1]["status"] == 200
    assert events[-1]["body"]["results"][0]["found"] is False
    _no_token_leak(fake_cilogon, r.text)


async def test_per_route_login_link_and_placeholders(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    _route(doc, "/v1/admin/**")["device_login_url"] = (
        "https://osg-htc.org/login?code={user_code}&for={route}"
    )
    install_auth(doc)
    fake_cilogon.device_claims = {"groups": [ADMINS]}
    r = await asgi_request(app, "GET", "/v1/admin/config")
    code = fake_cilogon.last_user_code
    assert f"  https://osg-htc.org/login?code={code}&for=%2Fv1%2Fadmin%2Fconfig\n" in r.text
    assert r.complete and "max_upload_size_bytes" in r.last_json()


async def _failed(r, status: int, code: str):
    """A failed NDJSON stream: last event is the error envelope."""
    assert r.status == 200  # the status line was already on the wire
    assert not r.complete  # no terminating chunk: the server drops the connection
    last = r.last_json()
    assert (last["event"], last["status"]) == ("error", status)
    err = last["error"]
    assert (err["status"], err["code"]) == (status, code)
    return err


async def test_denied_login_is_in_band_401_and_aborts(client, install_auth, fake_cilogon):
    install_auth()
    fake_cilogon.device_outcome = "deny"
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    err = await _failed(r, 401, "unauthenticated")
    assert "denied" in err["message"]


async def test_expired_login_is_in_band_401(client, install_auth, fake_cilogon):
    install_auth()
    fake_cilogon.device_outcome = "expire"
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    await _failed(r, 401, "unauthenticated")


async def test_never_approved_times_out_as_401(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    doc["device_flow"]["max_wait_seconds"] = 30
    runtime = install_auth(doc)
    fake_cilogon.device_outcome = "pending"
    fake_cilogon.device_interval = 5
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    err = await _failed(r, 401, "unauthenticated")
    assert "in time" in err["message"]
    assert fake_cilogon.calls["token"] == 6  # 30 s / 5 s interval, then give up
    assert json.loads(r.lines[-1])["event"] == "error"
    assert runtime.device.pending_total == 0


async def test_login_from_wrong_client_audience_is_401(client, install_auth, fake_cilogon):
    install_auth()
    fake_cilogon.device_claims = {"groups": [USERS], "aud": "cilogon:/client_id/other"}
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    await _failed(r, 401, "unauthenticated")


async def test_idp_outage_while_polling_ends_as_401(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    doc["device_flow"]["max_wait_seconds"] = 10
    install_auth(doc)
    fake_cilogon.device_interval = 5
    orig = fake_cilogon.handler

    async def flaky(request):
        if request.url.path == "/oauth2/token":
            fake_cilogon.mode = "error"
        try:
            return await orig(request)
        finally:
            fake_cilogon.mode = "ok"

    fake_cilogon.handler = flaky
    # the runtime's http client was built from the original handler; rebuild
    import httpx

    app.state.auth.oidc._http = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    await app.state.auth.oidc._http.aclose()
    await _failed(r, 401, "unauthenticated")


async def test_unenrolled_login_is_in_band_403_with_enrollment(
    client, install_auth, fake_cilogon
):
    install_auth()
    fake_cilogon.device_claims = {"groups": [MEMBERS_ALL], "eppn": "new.person@example.edu"}
    r = await asgi_request(app, "POST", "/v1/uploads/request", json=UPLOAD, headers=NDJSON)
    err = await _failed(r, 403, "forbidden")
    assert err["enrollment"] == {
        "url": "https://osg-htc.org/alignment-library-enrollment",
        "message": "Your Alignment Service membership is not active.",
    }

    # for a person at a terminal: laid out like the login prompt, no JSON
    r = await asgi_request(app, "POST", "/v1/uploads/request", json=UPLOAD)
    assert not r.complete
    assert r.text.endswith(
        "\nAuthenticated.\n"
        "\nNot authorized. You are signed in as new.person@example.edu, but your "
        "account does not have access to this route.\n"
        "\n  Your Alignment Service membership is not active.\n"
        "\n  https://osg-htc.org/alignment-library-enrollment\n\n"
    )
    assert "{" not in r.text


async def test_failed_login_text_is_readable(client, install_auth, fake_cilogon):
    install_auth()
    fake_cilogon.device_outcome = "deny"
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert not r.complete
    assert r.text.endswith(
        "\nSign-in was not completed. The login was denied. "
        "Run the request again to get a new link.\n\n"
    )
    assert "{" not in r.text


async def test_rate_limit_after_login_is_in_band_429(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    _route(doc, "/v2/query")["tiers"][0]["rate_limit"] = {
        "per_minute": 1, "burst": 1, "key": "identity"}
    doc["device_flow"]["max_pending_per_ip"] = 5
    install_auth(doc)
    fake_cilogon.device_claims = {
        "groups": [USERS], "sub": "http://cilogon.org/serverE/users/same"}
    assert (await asgi_request(app, "POST", "/v2/query", json=Q)).complete
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    await _failed(r, 429, "rate_limited")


async def test_validation_error_after_login_is_in_band_422(client, install_auth, fake_cilogon):
    install_auth()
    r = await asgi_request(app, "POST", "/v2/query", json={"nonsense": 1}, headers=NDJSON)
    assert not r.complete
    assert r.last_json()["error"]["status"] == 422
    r = await asgi_request(app, "POST", "/v2/query", json={"nonsense": 1})
    assert not r.complete and "The request failed (HTTP 422)." in r.text


async def test_upload_via_device_login_records_identity_and_source(
    client, install_auth, fake_cilogon, db_session
):
    from sqlalchemy import text

    install_auth()
    fake_cilogon.device_claims = {"groups": [USERS, ADMINS], "eppn": "admin@wisc.edu"}
    r = await asgi_request(
        app, "POST", "/v1/uploads/request", json={**UPLOAD, "requester": "someone-else"})
    assert r.complete, r.text
    assert r.last_json()["write_token"].startswith("stub.")
    row = (await db_session.execute(text(
        "select requester, publish_source from public.msa_ingestions"))).one()
    assert (row.requester, row.publish_source) == ("admin@wisc.edu", "OSG-Generated")


async def test_streaming_route_body_is_delivered_after_login(client, install_auth, fake_cilogon):
    install_auth()
    fake_cilogon.device_claims = {"groups": [ADMINS]}
    r = await asgi_request(app, "GET", "/v1/admin/classification/pending.fa", headers=NDJSON)
    assert r.complete, r.text
    last = json.loads(r.lines[-1])
    assert last["event"] == "result" and isinstance(last["body"], str)


async def test_auth_none_and_reject_give_a_real_401(client, install_auth, fake_cilogon):
    install_auth()
    r = await asgi_request(app, "POST", "/v2/query", json=Q, query="auth=none")
    assert (r.status, r.complete) == (401, True)
    assert json.loads(r.text)["error"]["code"] == "unauthenticated"
    doc = base_auth_doc()
    _route(doc, "/v2/query")["on_no_credential"] = "reject"
    install_auth(doc)
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert (r.status, r.complete) == (401, True)
    assert fake_cilogon.calls["device_authorization"] == 0


async def test_v1_query_prompts_only_when_asked(client, install_auth, fake_cilogon):
    install_auth()
    r = await asgi_request(app, "POST", "/v1/query", json=Q)
    assert r.status == 200 and "notice" in json.loads(r.text)
    assert fake_cilogon.calls["device_authorization"] == 0
    r = await asgi_request(app, "POST", "/v1/query", json=Q, query="auth=device")
    assert "open this link" in r.text and r.complete
    assert "notice" not in r.last_json()  # logged in as a member: no hint


async def test_caps_are_real_http_statuses(client, install_auth, fake_cilogon):
    doc = base_auth_doc()
    doc["device_flow"].update(starts_per_minute_per_ip=2, max_pending_per_ip=1)
    runtime = install_auth(doc)
    assert (await asgi_request(app, "POST", "/v2/query", json=Q)).complete
    # a login already waiting from this address
    runtime.device.add("203.0.113.9")
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert (r.status, r.complete) == (429, True)
    runtime.device.remove("203.0.113.9")
    # start-rate cap: 2 per minute per address (the refused one above counted)
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert r.status == 429 and r.headers["retry-after"] == "60"
    # another address is unaffected
    r = await asgi_request(app, "POST", "/v2/query", json=Q, client=("198.51.100.7", 1))
    assert r.status == 200 and r.complete
    assert runtime.device.pending_total == 0 and runtime.device.pending_per_ip == {}


async def test_idp_down_before_the_stream_starts_is_a_real_503(
    client, install_auth, fake_cilogon
):
    install_auth()
    fake_cilogon.mode = "timeout"
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert (r.status, r.complete) == (503, True)
    assert json.loads(r.text)["error"]["code"] == "idp_unavailable"


async def test_device_login_is_kept_out_of_the_latency_histogram(
    client, install_auth, fake_cilogon
):
    from prometheus_client import REGISTRY

    def count():
        return REGISTRY.get_sample_value(
            "af3cache_http_request_duration_seconds_count",
            {"method": "POST", "route": "/v2/query"}) or 0.0

    def reqs():
        return REGISTRY.get_sample_value(
            "af3cache_http_requests_total",
            {"method": "POST", "route": "/v2/query", "status": "200"}) or 0.0

    install_auth()
    before = (count(), reqs())
    await asgi_request(app, "POST", "/v2/query", json=Q)
    assert count() == before[0]  # human wait time is not request latency
    assert reqs() == before[1] + 1  # but the request is counted


# --- the re-run must unwind its dependencies like a normal request ----------------


def _mini_app(fake_cilogon, clock, log: list[str]):
    """A tiny app with the real enforcement stack and a yield dependency that
    records whether it was closed cleanly (commit) or with an exception
    (rollback), the way app/db/session.py::get_session behaves."""
    from fastapi import APIRouter, Depends, FastAPI, Security

    from app.auth.access import AuthRuntime, enforce_access
    from app.auth.device_route import PolicyRoute
    from app.core.auth_config import parse_auth_config
    from app.core.errors import Forbidden, register_exception_handlers

    async def session():
        try:
            yield log
            log.append("COMMIT")
        except Exception:
            log.append("ROLLBACK")
            raise

    router = APIRouter(route_class=PolicyRoute)

    @router.post("/ok")
    async def ok(s: list = Depends(session)):
        s.append("write")
        return {"ok": True}

    @router.post("/fails")
    async def fails(s: list = Depends(session)):
        s.append("write")
        raise Forbidden("no")

    @router.post("/crashes")
    async def crashes(s: list = Depends(session)):
        s.append("write")
        raise RuntimeError("boom")

    doc = base_auth_doc()
    doc["routes"] = [{
        "match": {"path": "/**"}, "on_no_credential": "device_flow",
        "tiers": [{"who": ["users"], "credentials": ["bearer", "device"]}],
    }]
    doc["upload_sources"] = []

    async def _no_sleep(seconds):
        clock.advance(seconds)

    mini = FastAPI(dependencies=[Security(enforce_access)])
    register_exception_handlers(mini)
    mini.include_router(router)
    rt = AuthRuntime(parse_auth_config(doc), http=fake_cilogon.client(),
                     clock=clock, monotonic=clock, sleep=_no_sleep)
    rt.bind(mini)
    mini.state.auth = rt
    return mini


async def test_rerun_commits_on_success_and_rolls_back_on_failure(fake_cilogon, clock):
    log: list[str] = []
    mini = _mini_app(fake_cilogon, clock, log)

    r = await asgi_request(mini, "POST", "/ok")
    assert r.complete and log == ["write", "COMMIT"]
    # committed before the client is told it worked
    assert r.last_json() == {"ok": True}

    log.clear()
    r = await asgi_request(mini, "POST", "/fails", headers=NDJSON)
    assert not r.complete and r.last_json()["error"]["status"] == 403
    assert log == ["write", "ROLLBACK"]  # same as a bearer-token request

    log.clear()
    tok = fake_cilogon.issue_token([USERS])
    r = await asgi_request(mini, "POST", "/fails", headers={"Authorization": f"Bearer {tok}"})
    assert r.status == 403 and log == ["write", "ROLLBACK"]

    log.clear()
    r = await asgi_request(mini, "POST", "/crashes", headers=NDJSON)
    assert not r.complete and r.last_json()["error"]["status"] == 500
    assert log == ["write", "ROLLBACK"]
    assert "boom" not in r.text
    assert mini.state.auth.device.pending_total == 0


async def test_poll_interval_has_a_floor(client, install_auth, fake_cilogon, clock):
    doc = base_auth_doc()
    doc["device_flow"]["max_wait_seconds"] = 10
    install_auth(doc)
    fake_cilogon.device_outcome = "pending"
    fake_cilogon.device_interval = 0  # a provider asking for a busy loop
    await asgi_request(app, "POST", "/v2/query", json=Q)
    assert fake_cilogon.calls["token"] == 10  # once a second, not unbounded


async def test_malformed_authorization_is_401_not_a_login_prompt(
    client, install_auth, fake_cilogon
):
    install_auth()
    for value in ("Bearer", "Bearer ", "Basic dXNlcjpwYXNz", "Token abc"):
        r = await asgi_request(
            app, "POST", "/v1/uploads/request", json=UPLOAD, headers={"Authorization": value})
        assert (r.status, r.complete) == (401, True), value
        r = await asgi_request(app, "POST", "/v1/query", json=Q, headers={"Authorization": value})
        assert r.status == 401, value
    assert fake_cilogon.calls["device_authorization"] == 0


async def test_route_without_policy_route_class_answers_401(install_auth):
    doc = base_auth_doc()
    stats = _route(doc, "/v1/stats")
    stats.pop("public")
    stats.update(on_no_credential="device_flow",
                 tiers=[{"who": ["users"], "credentials": ["bearer", "device"]}])
    install_auth(doc)
    r = await asgi_request(app, "GET", "/v1/stats")
    assert (r.status, r.complete) == (401, True)


async def test_refused_client_is_reported_as_a_server_fault(
    client, install_auth, fake_cilogon, caplog
):
    """CILogon reachable but refusing OUR client (wrong client_id) is not an
    outage: say so, and log the provider's error code."""
    from prometheus_client import REGISTRY

    doc = base_auth_doc()
    doc["issuers"]["cilogon"]["client_id"] = "cilogon:/client_id/cilogon:oa4mp,2012:/client_id/x"
    install_auth(doc)
    before = REGISTRY.get_sample_value(
        "af3cache_device_flow_total", {"result": "idp_rejected"}) or 0.0
    with caplog.at_level(logging.ERROR):
        r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert (r.status, r.complete) == (503, True)
    err = json.loads(r.text)["error"]
    assert err["code"] == "login_unavailable"
    assert "invalid_client" in err["message"] and "unreachable" not in err["message"]
    assert "retry-after" not in r.headers
    assert "refused the device authorization request: invalid_client" in caplog.text
    assert "test-client-secret" not in caplog.text
    assert REGISTRY.get_sample_value(
        "af3cache_device_flow_total", {"result": "idp_rejected"}) == before + 1
    assert app.state.auth.device.pending_total == 0


# --- portal link ---------------------------------------------------------------------

PORTAL = "https://portal.example.org"


def _portal_doc(base: str = PORTAL) -> dict:
    doc = base_auth_doc()
    doc["device_flow"]["portal_base_url"] = base
    return doc


async def test_portal_link_comes_first_with_the_idp_link_as_fallback(
    client, install_auth, fake_cilogon
):
    install_auth(_portal_doc())
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    code = fake_cilogon.last_user_code
    assert r.status == 200 and r.complete
    assert r.text.startswith(
        "To continue, open this link and approve the request:\n\n"
        f"  {PORTAL}/device?code={code}\n\n"
        "If that page is unavailable, use the identity provider directly:\n\n"
        f"  {ISSUER}/device/?user_code={code}\n\n"
        "Waiting for authentication (expires in 10 min) "
    )
    assert "Authenticated." in r.text and r.last_json()["results"][0]["found"] is False


async def test_portal_link_in_ndjson(client, install_auth, fake_cilogon):
    install_auth(_portal_doc(PORTAL + "/"))  # a trailing slash is tolerated
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    code = fake_cilogon.last_user_code
    assert json.loads(r.lines[0]) == {
        "event": "auth_required",
        "url": f"{PORTAL}/device?code={code}",
        "fallback_url": f"{ISSUER}/device/?user_code={code}",
        "user_code": code,
        "expires_in": 600,
    }
    assert json.loads(r.lines[-1])["event"] == "result"  # polling is unchanged


async def test_portal_fallback_is_the_routes_own_link(client, install_auth, fake_cilogon):
    doc = _portal_doc()
    _route(doc, "/v2/query")["device_login_url"] = (
        "https://example.org/login?user_code={user_code}"
    )
    install_auth(doc)
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    first = json.loads(r.lines[0])
    assert first["url"] == f"{PORTAL}/device?code={fake_cilogon.last_user_code}"
    assert first["fallback_url"] == (
        f"https://example.org/login?user_code={fake_cilogon.last_user_code}"
    )


async def test_without_a_portal_nothing_changes(client, install_auth, fake_cilogon):
    install_auth()
    text = (await asgi_request(app, "POST", "/v2/query", json=Q)).text
    assert "unavailable" not in text and "portal" not in text
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert set(json.loads(r.lines[0])) == {"event", "url", "user_code", "expires_in"}


def test_portal_link_encodes_the_code_and_validates_the_base():
    import pytest

    from app.core.auth_config import AuthConfigError, parse_auth_config

    cfg = parse_auth_config(_portal_doc())
    assert cfg.portal_device_url("AB C/&?") == f"{PORTAL}/device?code=AB%20C%2F%26%3F"
    assert parse_auth_config(base_auth_doc()).portal_device_url("X") is None
    for bad in ("portal.example.org", "ftp://portal.example.org", f"{PORTAL}/?x=1",
                f"{PORTAL}/{{user_code}}", "https://portal example.org"):
        with pytest.raises(AuthConfigError):
            parse_auth_config(_portal_doc(bad))


# --- rejecting a pending login ---------------------------------------------------------


async def _reject(code: str, *, client_ip: str = "198.51.100.7"):
    return await asgi_request(
        app, "POST", f"/v1/device/{code}/reject", client=(client_ip, 40000)
    )


def _pending_forever(install_auth, fake_cilogon, **device_flow):
    doc = base_auth_doc()
    doc["device_flow"].update(device_flow)
    runtime = install_auth(doc)
    fake_cilogon.device_outcome = "pending"
    fake_cilogon.device_interval = 5
    return runtime


def _reject_during_sleep(runtime, fake_cilogon, *, on_sleep: int, code=lambda c: c):
    """Make the Nth wait between polls the moment the portal rejects."""
    inner = runtime.sleep
    seen = {"sleeps": 0, "polls_at_reject": None, "response": None}

    async def sleep(seconds: float) -> None:
        seen["sleeps"] += 1
        if seen["sleeps"] == on_sleep:
            seen["polls_at_reject"] = fake_cilogon.calls["token"]
            seen["response"] = await _reject(code(fake_cilogon.last_user_code))
        await inner(seconds)

    runtime.sleep = sleep
    return seen


async def test_rejected_login_ends_at_once_and_is_not_polled_again(
    client, install_auth, fake_cilogon
):
    runtime = _pending_forever(install_auth, fake_cilogon)
    seen = _reject_during_sleep(runtime, fake_cilogon, on_sleep=3)

    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)

    err = await _failed(r, 401, "login_rejected")
    assert err["message"].startswith("The request was rejected.")
    assert seen["response"].status == 204
    # two polls happened before the rejection; none after it
    assert seen["polls_at_reject"] == 2 and fake_cilogon.calls["token"] == 2
    assert seen["sleeps"] == 3  # the wait it was rejected in was the last
    assert not fake_cilogon.issued_device_tokens
    # the slot and the registry entry are released
    assert runtime.device.pending_total == 0 and runtime.device._rejections == {}
    assert [json.loads(ln)["event"] for ln in r.lines] == [
        "auth_required", "waiting", "waiting", "error",
    ]


async def test_rejected_login_is_readable_as_text(client, install_auth, fake_cilogon):
    runtime = _pending_forever(install_auth, fake_cilogon)
    _reject_during_sleep(runtime, fake_cilogon, on_sleep=1)
    r = await asgi_request(app, "POST", "/v2/query", json=Q)
    assert not r.complete
    assert "Sign-in was not completed. The request was rejected." in r.text
    assert fake_cilogon.calls["token"] == 0


async def test_user_code_is_matched_case_insensitively(client, install_auth, fake_cilogon):
    for mangle in (str.lower, str.swapcase, lambda c: f"  {c.lower()} "):
        runtime = _pending_forever(install_auth, fake_cilogon)
        _reject_during_sleep(runtime, fake_cilogon, on_sleep=1, code=mangle)
        r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
        await _failed(r, 401, "login_rejected")


async def test_rejection_wakes_a_login_that_is_waiting(client, install_auth, fake_cilogon):
    """With a real, long wait between polls the rejection does not have to
    wait for it to end."""
    import asyncio
    import time

    runtime = _pending_forever(install_auth, fake_cilogon)
    waiting = asyncio.Event()

    async def long_sleep(seconds: float) -> None:
        waiting.set()
        await asyncio.sleep(30)

    runtime.sleep = long_sleep

    async def press_reject():
        await waiting.wait()  # the login is now parked between polls
        return await _reject(fake_cilogon.last_user_code)

    t0 = time.monotonic()
    r, rejected = await asyncio.gather(
        asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON), press_reject()
    )
    assert time.monotonic() - t0 < 5
    assert rejected.status == 204
    await _failed(r, 401, "login_rejected")
    assert fake_cilogon.calls["token"] == 0


async def test_reject_answers_204_whatever_the_code(client, install_auth, fake_cilogon):
    """A waiting code, an unknown one, a finished one and junk: the same
    response, so the endpoint cannot be used to test which codes exist."""
    runtime = _pending_forever(install_auth, fake_cilogon)
    seen = _reject_during_sleep(runtime, fake_cilogon, on_sleep=1)
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    matched = seen["response"]
    finished = fake_cilogon.last_user_code

    others = [
        await _reject(code)
        for code in ("ABC-DEF-999", finished, "x", "%20", "a" * 500, "..%2F..%2Fetc")
    ]
    for r in (matched, *others):
        assert (r.status, r.body, r.complete) == (204, b"", True)
        assert r.headers == matched.headers
    assert "content-type" not in matched.headers


async def test_reject_can_only_cancel(client, install_auth, fake_cilogon):
    """Rejecting never approves, and a login that already succeeded is not
    undone or affected."""
    install_auth()
    fake_cilogon.pending_polls = 0
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert json.loads(r.lines[-1])["event"] == "result"
    assert (await _reject(fake_cilogon.last_user_code)).status == 204

    # a pending login that is rejected is never run and never gets a token
    runtime = _pending_forever(install_auth, fake_cilogon)
    _reject_during_sleep(runtime, fake_cilogon, on_sleep=1)
    r = await asgi_request(app, "POST", "/v1/uploads/request", json=UPLOAD, headers=NDJSON)
    await _failed(r, 401, "login_rejected")
    assert not any(json.loads(ln)["event"] == "result" for ln in r.lines)


async def test_reject_is_rate_limited_per_address(client, install_auth, fake_cilogon):
    install_auth()
    statuses = [(await _reject("ABC-DEF-001")).status for _ in range(31)]
    assert statuses == [204] * 30 + [429]
    limited = await _reject("ABC-DEF-001")
    assert limited.status == 429 and limited.headers["retry-after"] == "60"
    assert json.loads(limited.body)["error"]["code"] == "rate_limited"
    # another address is unaffected
    assert (await _reject("ABC-DEF-001", client_ip="198.51.100.8")).status == 204


async def test_a_limited_address_cannot_cancel(client, install_auth, fake_cilogon):
    runtime = _pending_forever(install_auth, fake_cilogon, rejects_per_minute_per_ip=2,
                               max_wait_seconds=15)
    for _ in range(2):
        assert (await _reject("nope")).status == 204
    seen = _reject_during_sleep(runtime, fake_cilogon, on_sleep=1)
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert seen["response"].status == 429
    err = await _failed(r, 401, "unauthenticated")  # it ran to its timeout instead
    assert "in time" in err["message"]


async def test_reject_needs_no_credential_and_is_limited_in_every_mode(client):
    """Default harness policy (`enabled: false`): no device logins exist, the
    endpoint still answers 204 and still enforces its own limit."""
    bound = app.state.auth.bound[("/v1/device/{user_code}/reject", "POST")]
    assert bound.public and bound.match.path == "/v1/device/**"
    ip = "198.51.100.77"
    statuses = [(await _reject("ABC-DEF-001", client_ip=ip)).status for _ in range(31)]
    assert statuses == [204] * 30 + [429]


# --- GET /v1/device/{user_code}: the state of a device login ---------------------------


async def _status(code: str, *, client_ip: str = "198.51.100.20"):
    r = await asgi_request(app, "GET", f"/v1/device/{code}", client=(client_ip, 40000))
    return r.status, (json.loads(r.body) if r.body else None)


def _status_during_sleep(runtime, fake_cilogon, *, on_sleep: int = 1, code=lambda c: c):
    """Ask for the status from inside the Nth wait between polls."""
    inner = runtime.sleep
    seen: dict = {"sleeps": 0, "answer": None}

    async def sleep(seconds: float) -> None:
        seen["sleeps"] += 1
        if seen["sleeps"] == on_sleep:
            seen["answer"] = await _status(code(fake_cilogon.last_user_code))
        await inner(seconds)

    runtime.sleep = sleep
    return seen


async def test_status_is_pending_while_waiting_then_approved(client, install_auth, fake_cilogon):
    runtime = install_auth()
    fake_cilogon.pending_polls = 2
    seen = _status_during_sleep(runtime, fake_cilogon)
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert json.loads(r.lines[-1])["event"] == "result"
    code = fake_cilogon.last_user_code
    assert seen["answer"] == (200, {"status": "pending"})
    assert await _status(code) == (200, {"status": "approved"})
    # case-insensitive, like the reject endpoint
    assert await _status(code.lower()) == (200, {"status": "approved"})
    assert await _status(f" {code.swapcase()} ") == (200, {"status": "approved"})


async def test_status_of_each_way_a_login_can_end(client, install_auth, fake_cilogon):
    # denied at the identity provider
    install_auth()
    fake_cilogon.device_outcome = "deny"
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert await _status(fake_cilogon.last_user_code) == (200, {"status": "denied"})

    # the code's lifetime ran out
    install_auth()
    fake_cilogon.device_outcome = "expire"
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert await _status(fake_cilogon.last_user_code) == (200, {"status": "expired"})

    # never approved: the Library stopped waiting, so it cannot be approved any more
    runtime = _pending_forever(install_auth, fake_cilogon, max_wait_seconds=15)
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert await _status(fake_cilogon.last_user_code) == (200, {"status": "expired"})
    assert runtime.device._rejections == {}

    # rejected through the portal
    runtime = _pending_forever(install_auth, fake_cilogon)
    _reject_during_sleep(runtime, fake_cilogon, on_sleep=1)
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert await _status(fake_cilogon.last_user_code) == (200, {"status": "denied"})


async def test_status_is_denied_as_soon_as_it_is_rejected(client, install_auth, fake_cilogon):
    """Between the reject call and the waiting connection winding up."""
    runtime = _pending_forever(install_auth, fake_cilogon)
    inner = runtime.sleep
    answers = []

    async def sleep(seconds: float) -> None:
        code = fake_cilogon.last_user_code
        answers.append((await _status(code))[1]["status"])
        # Reject and look again without yielding: the rejection cancels this
        # very wait, so an awaited call here would never get to run.
        assert runtime.device.reject(code.lower()) is True
        answers.append(runtime.device.status(code, runtime.monotonic(), 3600))
        await inner(seconds)

    runtime.sleep = sleep
    r = await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    assert answers == ["pending", "denied"]
    await _failed(r, 401, "login_rejected")
    assert await _status(fake_cilogon.last_user_code) == (200, {"status": "denied"})


async def test_status_unknown_and_nothing_else_in_the_body(client, install_auth, fake_cilogon):
    install_auth()
    for code in ("ABC-DEF-999", "x", "%20", "a" * 300):
        assert await _status(code) == (200, {"status": "unknown"})
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    r = await asgi_request(app, "GET", f"/v1/device/{fake_cilogon.last_user_code}")
    assert json.loads(r.body) == {"status": "approved"}  # no client, user or times
    for secret in (*fake_cilogon.device_codes, *fake_cilogon.issued_device_tokens, "203.0.113"):
        assert secret not in r.text


async def test_finished_logins_are_remembered_for_about_an_hour(
    client, install_auth, fake_cilogon, clock
):
    install_auth()
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    first = fake_cilogon.last_user_code
    clock.advance(1800)
    fake_cilogon.device_outcome = "deny"
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    second = fake_cilogon.last_user_code

    clock.advance(1790)  # first: just under an hour old
    assert (await _status(first))[1] == {"status": "approved"}
    clock.advance(20)  # first: just over; second: half an hour
    assert (await _status(first))[1] == {"status": "unknown"}
    assert (await _status(second))[1] == {"status": "denied"}
    clock.advance(1800)
    assert (await _status(second))[1] == {"status": "unknown"}


async def test_status_retention_is_configurable_and_bounded(client, install_auth, fake_cilogon,
                                                             clock):
    doc = base_auth_doc()
    doc["device_flow"]["status_retention_seconds"] = 60
    runtime = install_auth(doc)
    await asgi_request(app, "POST", "/v2/query", json=Q, headers=NDJSON)
    code = fake_cilogon.last_user_code
    clock.advance(61)
    assert (await _status(code))[1] == {"status": "unknown"}
    # the memory of finished logins cannot grow without limit
    state = runtime.device
    for n in range(state._MAX_FINISHED + 5):
        event = state.register(f"bulk-{n}")
        state.finish(f"bulk-{n}", event, "approved", clock())
    assert len(state._finished) == state._MAX_FINISHED
    assert state.status("bulk-0", clock(), 3600) == "unknown"
    assert state.status(f"BULK-{state._MAX_FINISHED + 4}", clock(), 3600) == "approved"


async def test_a_reused_code_starts_again_as_pending(install_auth, clock):
    state = install_auth().device
    done = state.register("ABC-DEF-123")
    state.finish("ABC-DEF-123", done, "denied", clock())
    assert state.status("abc-def-123", clock(), 3600) == "denied"
    again = state.register("abc-def-123")
    assert state.status("ABC-DEF-123", clock(), 3600) == "pending"
    # a stale connection's finish does not clobber the new login
    state.finish("ABC-DEF-123", done, "approved", clock())
    assert state.status("ABC-DEF-123", clock(), 3600) == "pending"
    state.finish("ABC-DEF-123", again, "disconnected", clock())
    assert state.status("ABC-DEF-123", clock(), 3600) == "expired"


async def test_status_is_rate_limited_per_address_in_every_mode(client, install_auth):
    # default harness policy first (`enabled: false`), then enforcing
    for ip, setup in (("198.51.100.40", None), ("198.51.100.41", install_auth)):
        if setup:
            setup()
        statuses = [(await _status("ABC-DEF-001", client_ip=ip))[0] for _ in range(61)]
        assert statuses == [200] * 60 + [429]
        r = await asgi_request(app, "GET", "/v1/device/ABC-DEF-001", client=(ip, 40000))
        assert r.status == 429 and r.headers["retry-after"] == "60"
        assert json.loads(r.body)["error"]["code"] == "rate_limited"
        assert (await _status("ABC-DEF-001", client_ip="198.51.100.99"))[0] == 200
    # its own bucket: the reject limit is separate
    assert (await _reject("ABC-DEF-001", client_ip="198.51.100.41")).status == 204
    bound = app.state.auth.bound[("/v1/device/{user_code}", "GET")]
    assert bound.public and bound.match.path == "/v1/device/**"
