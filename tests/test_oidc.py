"""OidcClient against the in-memory CILogon (tests/fake_cilogon.py)."""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from app.auth.oidc import (
    DEVICE_GRANT,
    DeviceAuthorization,
    DevicePoll,
    IdpError,
    OidcClient,
    UserinfoResult,
)
from app.core.auth_config import parse_auth_config
from tests.fake_cilogon import CLIENT_ID, CLIENT_SECRET, ISSUER, USERS, FakeCILogon, base_auth_doc


def _issuer():
    return parse_auth_config(base_auth_doc()).issuer


@pytest.fixture
def fake():
    return FakeCILogon()


@pytest.fixture
async def oidc(fake):
    async with fake.client() as http:
        yield OidcClient(_issuer(), http)


def scripted(fake: FakeCILogon, path: str, response: httpx.Response | Exception, seen=None):
    """An OidcClient whose transport answers `path` with a canned response and
    hands everything else to the fake. `seen` collects every request."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path == path:
            if isinstance(response, Exception):
                raise response
            return response
        return await fake.handler(request)

    return OidcClient(_issuer(), httpx.AsyncClient(transport=httpx.MockTransport(handler)))


# --- discovery ----------------------------------------------------------------


async def test_discovery_is_lazy_and_cached(fake, oidc):
    assert fake.calls["discovery"] == 0
    doc = await oidc.discovery()
    assert doc["userinfo_endpoint"] == f"{ISSUER}/oauth2/userinfo"
    assert await oidc.discovery() is doc
    await oidc.userinfo(fake.issue_token())
    assert fake.calls["discovery"] == 1


@pytest.mark.parametrize("mode", ["timeout", "error"])
async def test_discovery_failure_raises_and_is_retried(fake, oidc, mode):
    fake.mode = mode
    with pytest.raises(IdpError):
        await oidc.discovery()
    with pytest.raises(IdpError):
        await oidc.discovery()
    assert fake.calls["discovery"] == 2  # the failure was not cached
    fake.mode = "ok"
    assert "token_endpoint" in await oidc.discovery()
    await oidc.discovery()
    assert fake.calls["discovery"] == 3


async def test_discovery_concurrent_first_calls_fetch_once(fake, oidc):
    docs = await asyncio.gather(*(oidc.discovery() for _ in range(20)))
    assert fake.calls["discovery"] == 1
    assert all(d is docs[0] for d in docs)


async def test_discovery_non_object_body_is_an_error(fake):
    client = scripted(
        fake, "/.well-known/openid-configuration", httpx.Response(200, json=["nope"])
    )
    with pytest.raises(IdpError):
        await client.discovery()


async def test_missing_endpoint_in_discovery(fake):
    client = scripted(
        fake,
        "/.well-known/openid-configuration",
        httpx.Response(200, json={"issuer": ISSUER, "token_endpoint": f"{ISSUER}/oauth2/token"}),
    )
    res = await client.userinfo(fake.issue_token())
    assert res.status == "unavailable"
    with pytest.raises(IdpError, match="device_authorization_endpoint"):
        await client.start_device()
    assert fake.calls["userinfo"] == 0


# --- userinfo -----------------------------------------------------------------


async def test_userinfo_ok(fake, oidc):
    token = fake.issue_token(groups=[USERS], sub="http://cilogon.org/serverE/users/42")
    res = await oidc.userinfo(token)
    assert res.status == "ok"
    assert res.claims["sub"] == "http://cilogon.org/serverE/users/42"
    assert res.claims["isMemberOf"] == [USERS]
    assert res.claims["aud"] == CLIENT_ID


async def test_userinfo_sends_bearer_header_and_timeout(fake):
    seen: list[httpx.Request] = []
    client = scripted(fake, "/nowhere", httpx.Response(404), seen)
    token = fake.issue_token()
    await client.userinfo(token)
    req = seen[-1]
    assert req.method == "GET"
    assert req.headers["authorization"] == f"Bearer {token}"
    expected = _issuer().token_cache.upstream_timeout_seconds
    for r in seen:  # discovery too
        assert set(r.extensions["timeout"].values()) == {expected}


async def test_userinfo_unknown_token_rejected(fake, oidc):
    res = await oidc.userinfo("not-a-real-token")
    assert res.status == "rejected"
    assert res.claims is None
    assert res.detail == "http_401"


@pytest.mark.parametrize("code", [400, 401, 403, 404])
async def test_userinfo_4xx_rejected(fake, code):
    client = scripted(fake, "/oauth2/userinfo", httpx.Response(code, json={"error": "x"}))
    assert (await client.userinfo("tok")).status == "rejected"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="boom"),
        httpx.Response(502),
        httpx.Response(302, headers={"location": "https://elsewhere.test/"}),
        httpx.Response(429, json={"error": "slow down"}),  # throttled is not "token is bad"
        httpx.Response(408),
        httpx.Response(200, json=["a", "list"]),
        httpx.Response(200, json="a string"),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, content=b"\xff\xfe"),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("refused"),
    ],
    ids=lambda r: type(r).__name__ if isinstance(r, Exception) else str(r.status_code),
)
async def test_userinfo_unavailable(fake, response):
    client = scripted(fake, "/oauth2/userinfo", response)
    res = await client.userinfo("tok")
    assert res.status == "unavailable"
    assert res.claims is None


@pytest.mark.parametrize("mode", ["timeout", "error"])
async def test_userinfo_unavailable_when_idp_down(fake, oidc, mode):
    token = fake.issue_token()
    assert (await oidc.userinfo(token)).status == "ok"
    fake.mode = mode
    assert (await oidc.userinfo(token)).status == "unavailable"


@pytest.mark.parametrize("mode", ["timeout", "error"])
async def test_userinfo_discovery_failure_is_unavailable_not_raised(fake, oidc, mode):
    fake.mode = mode
    res = await oidc.userinfo(fake.issue_token())
    assert res.status == "unavailable"
    assert fake.calls["userinfo"] == 0


async def test_userinfo_result_never_carries_the_token(fake):
    token = fake.issue_token()
    for response in (
        httpx.Response(401, json={"error": "invalid_token"}),
        httpx.Response(503),
        httpx.ConnectTimeout("timeout"),
    ):
        res = await scripted(fake, "/oauth2/userinfo", response).userinfo(token)
        assert token not in repr(res)
        assert token not in (res.detail or "")
    ok = await scripted(fake, "/nowhere", httpx.Response(404)).userinfo(token)
    assert ok.status == "ok" and token not in repr(ok)


# --- device authorization -------------------------------------------------------


async def test_start_device_fields(fake, oidc):
    fake.device_interval = 7
    fake.device_expires_in = 300
    auth = await oidc.start_device()
    assert isinstance(auth, DeviceAuthorization)
    assert auth.device_code in fake.device_codes
    assert auth.user_code == fake.last_user_code
    assert auth.verification_uri == f"{ISSUER}/device/"
    assert auth.verification_uri_complete == f"{ISSUER}/device/?user_code={auth.user_code}"
    assert auth.expires_in == 300
    assert auth.interval == 7


async def test_start_device_keeps_zero_interval(fake, oidc):
    assert (await oidc.start_device()).interval == 0


async def test_start_device_defaults(fake):
    client = scripted(
        fake,
        "/oauth2/device_authorization",
        httpx.Response(200, json={
            "device_code": "dc-1", "user_code": "AAA-BBB",
            "verification_uri": f"{ISSUER}/device/", "expires_in": 600,
        }),
    )
    auth = await client.start_device()
    assert auth.interval == 5
    assert auth.verification_uri_complete is None


async def test_start_device_sends_client_credentials_and_scopes(fake):
    seen: list[httpx.Request] = []
    client = scripted(fake, "/nowhere", httpx.Response(404), seen)
    await client.start_device()
    req = seen[-1]
    assert req.method == "POST"
    assert req.url.path == "/oauth2/device_authorization"
    form = parse_qs(req.content.decode())
    assert form["client_id"] == [CLIENT_ID]
    assert form["client_secret"] == [CLIENT_SECRET]
    assert form["scope"] == [" ".join(_issuer().device_scopes)]
    assert "openid" in form["scope"][0].split()


@pytest.mark.parametrize("mode", ["timeout", "error"])
async def test_start_device_idp_down_raises(fake, oidc, mode):
    await oidc.discovery()
    fake.mode = mode
    with pytest.raises(IdpError):
        await oidc.start_device()
    assert fake.calls["device_authorization"] == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": "invalid_client"}),
        httpx.Response(200, json={"user_code": "AAA", "verification_uri": "https://x.test/"}),
        httpx.Response(200, json={"device_code": "dc", "user_code": "AAA",
                                  "verification_uri": "https://x.test/"}),  # no expires_in
        httpx.Response(200, text="not json"),
    ],
)
async def test_start_device_bad_answer_raises_without_secrets(fake, response):
    client = scripted(fake, "/oauth2/device_authorization", response)
    with pytest.raises(IdpError) as exc:
        await client.start_device()
    assert CLIENT_SECRET not in str(exc.value)


# --- device poll ----------------------------------------------------------------


async def test_poll_pending_then_approved(fake, oidc):
    fake.pending_polls = 2
    auth = await oidc.start_device()
    assert (await oidc.poll_device(auth.device_code)) == DevicePoll("pending")
    assert (await oidc.poll_device(auth.device_code)).status == "pending"
    done = await oidc.poll_device(auth.device_code)
    assert done.status == "approved"
    assert done.access_token == fake.issued_device_tokens[-1]
    # The token it returned is a live one.
    assert (await oidc.userinfo(done.access_token)).status == "ok"


@pytest.mark.parametrize(
    ("outcome", "status"),
    [("deny", "denied"), ("expire", "expired"), ("pending", "pending")],
)
async def test_poll_outcomes(fake, oidc, outcome, status):
    fake.device_outcome = outcome
    fake.pending_polls = 0
    auth = await oidc.start_device()
    res = await oidc.poll_device(auth.device_code)
    assert res.status == status
    assert res.access_token is None


async def test_poll_unknown_device_code_denied(fake, oidc):
    # 400 invalid_grant: an error we have no special meaning for.
    assert (await oidc.poll_device("no-such-code")).status == "denied"


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (httpx.Response(400, json={"error": "slow_down"}), "slow_down"),
        (httpx.Response(400, json={"error": "authorization_pending"}), "pending"),
        (httpx.Response(400, json={"error": "access_denied"}), "denied"),
        (httpx.Response(400, json={"error": "expired_token"}), "expired"),
        (httpx.Response(400, json={"error": "invalid_request"}), "denied"),
        (httpx.Response(400, json={"error": ["weird"]}), "denied"),
        (httpx.Response(400, text="not json"), "denied"),
        (httpx.Response(401, json={"error": "invalid_client"}), "denied"),
        (httpx.Response(403), "denied"),
        (httpx.Response(429), "unavailable"),
        (httpx.Response(500, json={"error": "authorization_pending"}), "unavailable"),
        (httpx.Response(503), "unavailable"),
        (httpx.Response(200, json={"token_type": "Bearer"}), "unavailable"),
        (httpx.Response(200, text="not json"), "unavailable"),
        (httpx.ReadTimeout("slow"), "unavailable"),
        (httpx.ConnectError("refused"), "unavailable"),
    ],
)
async def test_poll_status_mapping(fake, response, status):
    client = scripted(fake, "/oauth2/token", response)
    res = await client.poll_device("device-code-x")
    assert res.status == status
    assert res.access_token is None


@pytest.mark.parametrize("mode", ["timeout", "error"])
async def test_poll_unavailable_when_idp_down(fake, oidc, mode):
    auth = await oidc.start_device()
    fake.mode = mode
    assert (await oidc.poll_device(auth.device_code)).status == "unavailable"


async def test_poll_discovery_failure_is_unavailable_not_raised(fake, oidc):
    fake.mode = "timeout"
    assert (await oidc.poll_device("device-code-x")).status == "unavailable"
    assert fake.calls["token"] == 0


async def test_poll_sends_grant_and_client_credentials(fake):
    seen: list[httpx.Request] = []
    client = scripted(fake, "/nowhere", httpx.Response(404), seen)
    auth = await client.start_device()
    await client.poll_device(auth.device_code)
    req = seen[-1]
    assert req.method == "POST"
    assert req.url.path == "/oauth2/token"
    form = parse_qs(req.content.decode())
    assert form == {
        "grant_type": [DEVICE_GRANT],
        "device_code": [auth.device_code],
        "client_id": [CLIENT_ID],
        "client_secret": [CLIENT_SECRET],
    }
    assert DEVICE_GRANT == "urn:ietf:params:oauth:grant-type:device_code"


async def test_poll_ignores_id_and_refresh_tokens(fake):
    client = scripted(
        fake,
        "/oauth2/token",
        httpx.Response(200, json={
            "access_token": "opaque-access", "id_token": "eyJ.id.token",
            "refresh_token": "refresh-me", "token_type": "Bearer",
        }),
    )
    res = await client.poll_device("device-code-x")
    assert res == DevicePoll("approved", access_token="opaque-access")
    assert not hasattr(res, "id_token") and not hasattr(res, "refresh_token")


# --- reprs --------------------------------------------------------------------


async def test_reprs_hide_secrets(fake, oidc):
    fake.pending_polls = 0
    auth = await oidc.start_device()
    assert auth.device_code not in repr(auth)
    assert auth.user_code in repr(auth)  # the user code is meant to be shown
    poll = await oidc.poll_device(auth.device_code)
    assert poll.status == "approved"
    assert poll.access_token not in repr(poll)
    assert "access_token" not in repr(poll)
    info = await oidc.userinfo(poll.access_token)
    assert poll.access_token not in repr(info)
    assert repr(UserinfoResult("rejected", detail="http_401")) == (
        "UserinfoResult(status='rejected', detail='http_401')"
    )


# --- metrics ------------------------------------------------------------------


async def test_every_request_is_counted(fake, oidc, monkeypatch):
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "app.auth.oidc.record_idp_request", lambda endpoint, result: recorded.append(
            (endpoint, result)
        )
    )
    token = fake.issue_token()
    await oidc.userinfo(token)
    await oidc.userinfo("bogus")
    auth = await oidc.start_device()
    await oidc.poll_device(auth.device_code)  # pending
    await oidc.poll_device(auth.device_code)  # approved
    await oidc.poll_device("no-such-code")  # denied
    fake.mode = "error"
    await oidc.userinfo(token)
    await oidc.poll_device(auth.device_code)
    with pytest.raises(IdpError):
        await oidc.start_device()
    assert recorded == [
        ("discovery", "ok"),
        ("userinfo", "ok"),
        ("userinfo", "rejected"),
        ("device_authorization", "ok"),
        ("token", "ok"),
        ("token", "ok"),
        ("token", "rejected"),
        ("userinfo", "unavailable"),
        ("token", "unavailable"),
        ("device_authorization", "unavailable"),
    ]
    assert len(recorded) == sum(fake.calls.values())


async def test_failed_discovery_is_not_retried_for_a_moment(monkeypatch):
    """During an outage that began before the first successful discovery,
    callers must fail fast instead of each waiting out its own timeout."""
    import contextlib

    import app.auth.oidc as oidc_mod
    from app.auth.oidc import IdpError, OidcClient
    from app.core.auth_config import parse_auth_config
    from tests.fake_cilogon import FakeCILogon, base_auth_doc

    monkeypatch.setattr(oidc_mod, "_DISCOVERY_RETRY_SECONDS", 60.0)
    fake = FakeCILogon()
    fake.mode = "timeout"
    async with fake.client() as http:
        client = OidcClient(parse_auth_config(base_auth_doc()).issuer, http)
        for _ in range(5):
            with contextlib.suppress(IdpError):
                await client.discovery()
        assert fake.calls["discovery"] == 1
        assert (await client.userinfo("anything")).status == "unavailable"
        assert fake.calls["discovery"] == 1
        # once the pause has passed and the provider is back, it recovers
        fake.mode = "ok"
        client._discovery_retry_at = 0.0
        assert "userinfo_endpoint" in await client.discovery()
