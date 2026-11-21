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
