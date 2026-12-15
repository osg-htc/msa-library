"""auth.yaml loading, validation, route matching and URL templates."""

from __future__ import annotations

import pytest
import yaml

from app.core.auth_config import (
    AuthConfigError,
    load_auth_config,
    parse_auth_config,
    path_matches,
    render_url,
)
from app.core.config import get_settings
from tests.fake_cilogon import base_auth_doc


def _routes(doc):
    return {r["match"]["path"]: r for r in doc["routes"]}


def test_shipped_example_is_valid_and_disabled(tmp_path):
    from tests.fake_cilogon import _EXAMPLE

    cfg = load_auth_config(_EXAMPLE)
    assert cfg.enabled is False  # safe for a first deploy
    assert cfg.issuer.issuer == "https://cilogon.org"
    assert set(cfg.groups) >= {"users", "admins", "enrolled_inactive"}


def test_missing_file_and_directory_and_empty(tmp_path):
    with pytest.raises(AuthConfigError, match="not found"):
        load_auth_config(tmp_path / "nope.yaml")
    with pytest.raises(AuthConfigError, match="directory"):
        load_auth_config(tmp_path)
    p = tmp_path / "empty.yaml"
    p.write_text("")
    with pytest.raises(AuthConfigError, match="empty"):
        load_auth_config(p)
    p.write_text("- a\n- b\n")
    with pytest.raises(AuthConfigError, match="mapping"):
        load_auth_config(p)
    p.write_text("enabled: [unclosed\n")
    with pytest.raises(AuthConfigError, match="cannot parse"):
        load_auth_config(p)


def test_roundtrip_from_file(tmp_path):
    p = tmp_path / "auth.yaml"
    p.write_text(yaml.safe_dump(base_auth_doc()))
    cfg = load_auth_config(p)
    assert cfg.enabled and not cfg.monitor
    assert cfg.source == str(p)


@pytest.fixture
def client_env(monkeypatch):
    """Set the CILOGON_CLIENT_* variables and drop the cached settings."""

    def set_env(client_id, client_secret):
        monkeypatch.setenv("CILOGON_CLIENT_ID", client_id)
        monkeypatch.setenv("CILOGON_CLIENT_SECRET", client_secret)
        get_settings.cache_clear()

    yield set_env
    monkeypatch.undo()
    get_settings.cache_clear()


def _write(tmp_path, doc):
    p = tmp_path / "auth.yaml"
    p.write_text(yaml.safe_dump(doc))
    return p


def test_client_from_env_when_file_omits_it(tmp_path, client_env, caplog):
    doc = base_auth_doc()
    del doc["issuers"]["cilogon"]["client_id"]
    del doc["issuers"]["cilogon"]["client_secret"]
    p = _write(tmp_path, doc)
    client_env("", "")
    with pytest.raises(AuthConfigError, match="client_id.*client_secret"):
        load_auth_config(p)
    client_env("cilogon:/client_id/env", "env-s3cret")
    with caplog.at_level("INFO"):
        cfg = load_auth_config(p)
    assert cfg.issuer.client_id == "cilogon:/client_id/env"
    assert cfg.issuer.client_secret == "env-s3cret"
    assert "cilogon:/client_id/env" in cfg.issuer.audiences
    assert "env-s3cret" not in caplog.text
    assert "env-s3cret" not in repr(get_settings())


def test_client_env_overrides_file_per_value_and_blank_is_unset(tmp_path, client_env):
    doc = base_auth_doc()
    p = _write(tmp_path, doc)
    client_env("  ", "env-s3cret")
    cfg = load_auth_config(p)
    assert cfg.issuer.client_id == doc["issuers"]["cilogon"]["client_id"]
    assert cfg.issuer.client_secret == "env-s3cret"


def test_client_env_leaves_bad_issuers_to_validation(tmp_path, client_env):
    client_env("id", "env-s3cret")
    for issuers in ({}, [], {"cilogon": None}):
        doc = base_auth_doc()
        doc["issuers"] = issuers
        with pytest.raises(AuthConfigError, match="issuer"):
            load_auth_config(_write(tmp_path, doc))


def _bad(mutate, match):
    doc = base_auth_doc()
    mutate(doc)
    with pytest.raises(AuthConfigError, match=match):
        parse_auth_config(doc)


def test_unknown_keys_rejected():
    _bad(lambda d: d.update(bogus=1), "bogus")
    _bad(lambda d: _routes(d)["/v2/query"].update(bogus=1), "bogus")


def test_exactly_one_issuer():
    _bad(lambda d: d["issuers"].update(other=dict(d["issuers"]["cilogon"])), "exactly one issuer")
    _bad(lambda d: d["issuers"].clear(), "exactly one issuer")


def test_undefined_group_and_reserved_names():
    _bad(lambda d: _routes(d)["/v2/query"]["tiers"][0].update(who=["nobody"]), "undefined group")
    _bad(lambda d: d["groups"].update(anonymous={"claim": "a", "equals": "b"}), "reserved")
    _bad(lambda d: d["upload_sources"][0].update(who=["nobody"]), "undefined group")
    _bad(
        lambda d: _routes(d)["/v2/query"]["tiers"][0].update(who=["anonymous"]),
        "built-in",
    )


def test_anonymous_tier_rules():
    q = "/v1/query"
    _bad(lambda d: _routes(d)[q]["tiers"].reverse(), "must be last")
    _bad(lambda d: _routes(d)[q]["tiers"].pop(), "needs an anonymous tier")
    _bad(
        lambda d: _routes(d)[q]["tiers"][1].update(
            rate_limit={"per_minute": 5, "key": "identity"}
        ),
        "anonymous tier",
    )
    _bad(lambda d: _routes(d)["/v2/query"].update(on_no_credential="anonymous"), "anonymous tier")
    _bad(lambda d: _routes(d)["/v2/query"].update(on_idp_unavailable="anonymous"), "anonymous tier")
    _bad(lambda d: _routes(d)["/v2/query"].update(anonymous_hint="signin"), "anonymous tier")


def test_device_flow_needs_a_device_tier():
    _bad(
        lambda d: _routes(d)["/v2/query"]["tiers"][0].update(credentials=["bearer"]),
        "accepting `device`",
    )


def test_enrollment_references():
    _bad(lambda d: d.update(default_enrollment="nope"), "undefined enrollment")
    _bad(lambda d: _routes(d)["/v1/query"].update(anonymous_hint="nope"), "undefined enrollment")
    _bad(lambda d: _routes(d)["/v2/query"].update(on_forbidden="nope"), "undefined enrollment")
    up = "/v1/uploads/**"
    _bad(lambda d: _routes(d)[up]["on_forbidden"].pop(), "fallback")
    _bad(
        lambda d: _routes(d)[up]["on_forbidden"].insert(0, {"enrollment": "member"}),
        "only the last",
    )
    _bad(
        lambda d: _routes(d)[up]["on_forbidden"][0].update(who=["nobody"]), "undefined group"
    )


def test_url_templates_validated():
    _bad(
        lambda d: d["enrollments"]["member"].update(url="https://x/?u={user_code}"),
        "unknown placeholder",
    )
    _bad(lambda d: d["enrollments"]["member"].update(url="ftp://x"), "http")
    _bad(
        lambda d: d["device_flow"].update(verification_url_template="https://x/device"),
        "user_code",
    )
    _bad(
        lambda d: _routes(d)["/v1/admin/**"].update(device_login_url="https://x/?c={nope}"),
        "unknown placeholder",
    )
    _bad(lambda d: d["enrollments"]["member"].update(message="two\nlines"), "single line")


def test_public_route_takes_no_tiers():
    _bad(
        lambda d: _routes(d)["/healthz"].update(tiers=[{"who": "anonymous"}]),
        "public route",
    )
    _bad(lambda d: _routes(d)["/v2/query"].update(tiers=[]), "needs `tiers:`")


def test_yaml_scalars_normalised():
    doc = base_auth_doc()
    r = _routes(doc)["/v2/query"]
    r["on_idp_unavailable"] = 401  # bare YAML int
    r["tiers"][0]["rate_limit"] = "none"
    cfg = parse_auth_config(doc)
    e = cfg.entry_for("/v2/query", "POST")
    assert e.on_idp_unavailable == "401"
    assert e.tiers[0].rate_limit is None
    assert cfg.entry_for("/v1/query", "POST").tiers[0].rate_limit is None


@pytest.mark.parametrize(
    ("pattern", "path", "ok"),
    [
        ("/v1/query", "/v1/query", True),
        ("/v1/query", "/v1/query/x", False),
        ("/v1/admin/**", "/v1/admin/config", True),
        ("/v1/admin/**", "/v1/admin/classification/jobs/{job_id}/poll", True),
        ("/v1/admin/**", "/v1/admin", True),
        ("/v1/admin/**", "/v1/administrator", False),
        ("/v1/uploads/*", "/v1/uploads/request", True),
        ("/v1/uploads/*", "/v1/uploads/{ingestion_id}/complete", False),
        ("/v1/uploads/*/complete", "/v1/uploads/{ingestion_id}/complete", True),
        ("/v1/**/poll", "/v1/admin/classification/jobs/poll", True),
        ("/**", "/anything/at/all", True),
        ("/.well-known/jwks.json", "/.well-known/jwks.json", True),
    ],
)
def test_path_matches(pattern, path, ok):
    assert path_matches(pattern, path) is ok


def test_first_entry_wins_and_methods_filter():
    doc = base_auth_doc()
    doc["routes"].insert(0, {"match": {"path": "/v1/admin/config", "methods": ["get"]},
                             "public": True})
    cfg = parse_auth_config(doc)
    assert cfg.entry_for("/v1/admin/config", "GET").public is True
    assert cfg.entry_for("/v1/admin/config", "PUT").public is False
    assert cfg.entry_for("/v1/query", "GET") is None  # entry is POST-only
    assert cfg.entry_for("/nope", "GET") is None


APP_ROUTES = [
    ("/healthz", {"GET"}),
    ("/v1/stats", {"GET"}),
    ("/v1/query", {"POST"}),
    ("/v2/query", {"POST"}),
    ("/v1/uploads/request", {"POST"}),
    ("/v1/uploads/{ingestion_id}/complete", {"POST"}),
    ("/v1/admin/config", {"GET", "PUT"}),
]


def test_bind_routes_ok_and_optional_entries_may_be_dead():
    cfg = parse_auth_config(base_auth_doc())
    bound = cfg.bind_routes(APP_ROUTES)  # /metrics and jwks entries are optional
    assert bound[("/v1/admin/config", "PUT")].match.path == "/v1/admin/**"
    assert bound[("/healthz", "GET")].public


def test_uncovered_route_fails_startup():
    cfg = parse_auth_config(base_auth_doc())
    with pytest.raises(AuthConfigError, match=r"not covered.*GET /v3/new"):
        cfg.bind_routes([*APP_ROUTES, ("/v3/new", {"GET"})])
    with pytest.raises(AuthConfigError, match=r"not covered.*GET /v1/query"):
        cfg.bind_routes([*APP_ROUTES, ("/v1/query", {"GET"})])


def test_dead_entry_fails_startup():
    doc = base_auth_doc()
    doc["routes"].append({"match": {"path": "/v1/typo"}, "public": True})
    with pytest.raises(AuthConfigError, match=r"matching no route.*/v1/typo"):
        parse_auth_config(doc).bind_routes(APP_ROUTES)
    # shadowed by an earlier, broader entry -> also dead
    doc = base_auth_doc()
    doc["routes"].append({"match": {"path": "/v1/admin/config"}, "public": True})
    with pytest.raises(AuthConfigError, match="matching no route"):
        parse_auth_config(doc).bind_routes(APP_ROUTES)


def test_render_url_encodes_values():
    assert (
        render_url("https://x/?r={route}&g={groups}", route="/v1/uploads/{id}", groups="a,b")
        == "https://x/?r=%2Fv1%2Fuploads%2F%7Bid%7D&g=a%2Cb"
    )


def test_enrollment_and_device_link_resolution():
    doc = base_auth_doc()
    doc["enrollments"]["member"]["url"] = "https://e/?route={route}&g={groups}"
    _routes(doc)["/v1/admin/**"]["device_login_url"] = "https://r/admin?c={user_code}"
    cfg = parse_auth_config(doc)
    up = cfg.entry_for("/v1/uploads/request", "POST")
    adm = cfg.entry_for("/v1/admin/config", "GET")
    v2 = cfg.entry_for("/v2/query", "POST")

    e = cfg.forbidden_enrollment(up, frozenset(), "/v1/uploads/request")
    assert e.name == "member"
    assert e.url == "https://e/?route=%2Fv1%2Fuploads%2Frequest&g=users"
    assert cfg.forbidden_enrollment(
        up, frozenset({"enrolled_inactive"}), "/v1/uploads/request"
    ).name == "inactive"
    assert cfg.forbidden_enrollment(adm, frozenset({"users"}), "/v1/admin/config").name == "admin"
    assert cfg.forbidden_enrollment(adm, frozenset(), "/v1/admin/config").name == "member"
    # no on_forbidden on the route -> default_enrollment
    assert cfg.forbidden_enrollment(v2, frozenset(), "/v2/query").name == "member"

    assert cfg.anonymous_hint(cfg.entry_for("/v1/query", "POST"), "/v1/query").name == "signin"
    assert cfg.anonymous_hint(v2, "/v2/query") is None

    assert cfg.device_login_url(adm, "AB-CD", "/v1/admin/config") == "https://r/admin?c=AB-CD"
    assert cfg.device_login_url(v2, "AB CD", "/v2/query").endswith("/device/?user_code=AB%20CD")


def test_publish_source_for():
    cfg = parse_auth_config(base_auth_doc())
    assert cfg.publish_source_for("bearer", frozenset({"users", "admins"})) == "OSG-Generated"
    assert cfg.publish_source_for("device", frozenset({"admins"})) == "OSG-Generated"
    assert cfg.publish_source_for("bearer", frozenset({"users"})) is None
    assert cfg.publish_source_for("api_key", frozenset({"admins"})) is None
    doc = base_auth_doc()
    doc["upload_sources"][0]["credentials"] = ["api_key"]
    with pytest.raises(AuthConfigError):
        parse_auth_config(doc)


def test_validation_errors_never_echo_the_client_secret(tmp_path):
    doc = base_auth_doc()
    doc["issuers"]["cilogon"]["client_secret"] = "S3CR3T-VALUE-xyz"
    del doc["issuers"]["cilogon"]["client_id"]
    with pytest.raises(AuthConfigError) as e:
        parse_auth_config(doc)
    assert "client_id" in str(e.value) and "S3CR3T" not in str(e.value)
    assert e.value.__cause__ is None  # the pydantic error (with inputs) is not chained

    p = tmp_path / "auth.yaml"
    p.write_text("issuers:\n  cilogon:\n    client_secret: S3CR3T-VALUE-xyz: oops\n")
    with pytest.raises(AuthConfigError, match="cannot parse.*line 3") as e:
        load_auth_config(p)
    assert "S3CR3T" not in str(e.value)


def test_header_bound_strings_must_be_ascii():
    _bad(lambda d: d["enrollments"]["signin"].update(message="Sign in \u2014 now"), "ASCII")
    _bad(lambda d: d["enrollments"]["signin"].update(url="https://x/\u00e9"), "ASCII")
    _bad(lambda d: d["enrollments"]["signin"].update(url="https://x/a b"), "ASCII")


# --- route options -------------------------------------------------------------


def _option(doc, **option):
    option.setdefault("tiers", [{"who": ["users"]}])
    _routes(doc)["/v2/query"]["options"] = {"similarity_search": option}


def test_route_options_parse():
    doc = base_auth_doc()
    _option(doc, tiers=[
        {"who": ["admins"], "rate_limit": "none"},
        {"who": ["users"], "rate_limit": {"per_minute": 30, "key": "identity"},
         "concurrency": {"max_in_flight": 1, "key": "identity"}},
    ])
    entry = parse_auth_config(doc).entry_for("/v2/query", "POST")
    opt = entry.options["similarity_search"]
    assert opt.tiers[0].rate_limit is None
    assert opt.tiers[1].concurrency.max_in_flight == 1
    assert opt.accepted_groups == ["admins", "users"]
    # no block: nothing extra
    assert parse_auth_config(base_auth_doc()).entry_for("/v2/query", "POST").options == {}


def test_route_option_validation():
    _bad(lambda d: _option(d, tiers=[]), "options.similarity_search.tiers")
    _bad(lambda d: _option(d, bogus=1), "bogus")
    _bad(lambda d: _option(d, tiers=[{"who": ["nobody"]}]),
         "option 'similarity_search': undefined group 'nobody'")
    _bad(lambda d: _option(d, on_forbidden="nope"),
         "option 'similarity_search': on_forbidden: undefined enrollment 'nope'")
    _bad(lambda d: _option(d, on_forbidden=[]), "on_forbidden list must not be empty")
    _bad(lambda d: _option(d, tiers=[{"who": "anonymous"}, {"who": ["users"]}]),
         "option 'similarity_search': the anonymous tier must be last")
    _bad(lambda d: _option(d, tiers=[
        {"who": "anonymous", "rate_limit": {"per_minute": 1, "key": "identity"}}]),
        "option 'similarity_search': `key: identity` cannot be used")
    _bad(lambda d: _routes(d)["/v2/query"].update(
        options={"Similarity-Search": {"tiers": [{"who": ["users"]}]}}), "option name")
    _bad(lambda d: _routes(d)["/healthz"].update(
        options={"x": {"tiers": [{"who": ["users"]}]}}), "public route takes no tiers")


def test_bind_routes_checks_option_names_against_declared():
    doc = base_auth_doc()
    _option(doc)
    cfg = parse_auth_config(doc)
    cfg.bind_routes(APP_ROUTES, {"/v2/query": {"similarity_search"}})
    cfg.bind_routes(APP_ROUTES)  # no declarations given: names are not checked
    with pytest.raises(
        AuthConfigError, match=r"'/v2/query'.*similarity_search.*supported here: none"
    ):
        cfg.bind_routes(APP_ROUTES, {})
    with pytest.raises(AuthConfigError, match="supported here: other"):
        cfg.bind_routes(APP_ROUTES, {"/v2/query": {"other"}, "/v1/query": {"similarity_search"}})


def test_option_enrollment_resolution():
    doc = base_auth_doc()
    doc["enrollments"]["member"]["url"] = "https://e.test/join?g={groups}&r={route}"
    _routes(doc)["/v2/query"]["on_forbidden"] = "member"
    _option(doc, tiers=[{"who": ["admins"]}])
    cfg = parse_auth_config(doc)
    entry = cfg.entry_for("/v2/query", "POST")
    # falls back to the route's flow; {groups} is the option's groups
    flow = cfg.option_forbidden_enrollment(entry, "similarity_search", frozenset(), "/v2/query")
    assert flow.name == "member"
    assert flow.url == "https://e.test/join?g=admins&r=%2Fv2%2Fquery"

    _option(doc, tiers=[{"who": ["admins"]}],
            on_forbidden=[{"who": ["users"], "enrollment": "admin"}, {"enrollment": "inactive"}])
    cfg = parse_auth_config(doc)
    entry = cfg.entry_for("/v2/query", "POST")
    pick = lambda groups: cfg.option_forbidden_enrollment(  # noqa: E731
        entry, "similarity_search", frozenset(groups), "/v2/query").name
    assert pick({"users"}) == "admin"
    assert pick(set()) == "inactive"
