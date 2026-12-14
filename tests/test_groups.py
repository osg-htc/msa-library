"""Claim rules: operators, nesting, and the exact-element guarantee."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.auth.groups import Rule, evaluate, resolve_groups
from tests.fake_cilogon import ADMINS, MEMBERS_ALL, USERS

# The real userinfo response shape (identifying values replaced).
REAL_USERINFO = {
    "osg-username": "test.user",
    "sub": "http://cilogon.org/serverE/users/1",
    "idp_name": "University of Wisconsin-Madison",
    "eppn": "tuser@wisc.edu",
    "iss": "https://cilogon.org",
    "eduPersonAssurance": '["https://refeds.org/assurance/IAP/low"]',
    "acr": "https://refeds.org/profile/mfa",
    "aud": "cilogon:oa4mp,2012:/client_id/abc",
    "nbf": 1794796313,
    "affiliation": "MEMBER@wisc.edu;EMPLOYEE@wisc.edu",
    "isMemberOf": [
        "CO:members:all",
        "testgroup",
        "CO:members:active",
        "CO:admins",
        USERS,
        MEMBERS_ALL,
        ADMINS,
    ],
    "email": "tuser@wisc.edu",
}


def R(**kw) -> Rule:
    return Rule.model_validate(kw)


def test_contains_is_exact_element_on_lists():
    claims = {"isMemberOf": [MEMBERS_ALL]}
    assert evaluate(R(claim="isMemberOf", contains=MEMBERS_ALL), claims)
    # members:all must never satisfy a rule for members:active
    assert not evaluate(R(claim="isMemberOf", contains=USERS), claims)
    # and a prefix / substring of an element is not a match
    assert not evaluate(
        R(claim="isMemberOf", contains="CO:COU:Alignment Service User"), claims
    )
    assert not evaluate(R(claim="isMemberOf", contains="CO:admins"), {"isMemberOf": [ADMINS]})


def test_contains_on_string_needs_separator():
    claims = {"affiliation": "MEMBER@wisc.edu;EMPLOYEE@wisc.edu"}
    assert not evaluate(R(claim="affiliation", contains="MEMBER@wisc.edu"), claims)
    assert evaluate(R(claim="affiliation", contains="MEMBER@wisc.edu", separator=";"), claims)
    assert not evaluate(R(claim="affiliation", contains="MEMBER", separator=";"), claims)


def test_equals_and_matches():
    claims = {"acr": "https://refeds.org/profile/mfa", "nbf": 5, "eppn": "a@wisc.edu"}
    assert evaluate(R(claim="acr", equals="https://refeds.org/profile/mfa"), claims)
    assert not evaluate(R(claim="acr", equals="https://refeds.org/profile"), claims)
    assert evaluate(R(claim="nbf", equals="5"), claims)
    assert evaluate(R(claim="eppn", matches=r".*@wisc\.edu"), claims)
    assert not evaluate(R(claim="eppn", matches=r"wisc"), claims)  # fullmatch
    assert not evaluate(R(claim="isMemberOf", equals="x"), {"isMemberOf": ["x"]})


def test_missing_claim_never_matches_and_not_inverts():
    assert not evaluate(R(claim="isMemberOf", contains=USERS), {})
    assert evaluate(Rule.model_validate({"not": {"claim": "isMemberOf", "contains": USERS}}), {})


def test_any_all_not_nesting():
    rule = Rule.model_validate({
        "all_of": [
            {"any_of": [
                {"claim": "isMemberOf", "contains": USERS},
                {"claim": "isMemberOf", "contains": ADMINS},
            ]},
            {"not": {"claim": "acr", "equals": "none"}},
        ]
    })
    assert evaluate(rule, {"isMemberOf": [ADMINS], "acr": "mfa"})
    assert not evaluate(rule, {"isMemberOf": [ADMINS], "acr": "none"})
    assert not evaluate(rule, {"isMemberOf": [MEMBERS_ALL]})


INACTIVE = Rule.model_validate({
    "all_of": [
        {"claim": "isMemberOf", "contains": MEMBERS_ALL},
        {"not": {"claim": "isMemberOf", "contains": USERS}},
    ]
})


@pytest.mark.parametrize(
    ("groups", "expected"),
    [
        ([MEMBERS_ALL], True),
        ([MEMBERS_ALL, USERS], False),
        ([USERS], False),
        ([], False),
        (None, False),
    ],
)
def test_enrolled_inactive(groups, expected):
    claims = {} if groups is None else {"isMemberOf": groups}
    assert evaluate(INACTIVE, claims) is expected


def test_resolve_groups_against_real_userinfo_shape():
    groups = {
        "users": R(claim="isMemberOf", contains=USERS),
        "admins": R(claim="isMemberOf", contains=ADMINS),
        "enrolled_inactive": INACTIVE,
        "mfa": R(claim="acr", equals="https://refeds.org/profile/mfa"),
    }
    assert resolve_groups(groups, REAL_USERINFO) == {"users", "admins", "mfa"}


@pytest.mark.parametrize(
    "doc",
    [
        {},
        {"claim": "x"},
        {"claim": "x", "contains": "a", "equals": "b"},
        {"claim": "x", "equals": "a", "separator": ";"},
        {"claim": "x", "matches": "("},
        {"any_of": []},
        {"all_of": []},
        {"claim": "x", "contains": "a", "any_of": [{"claim": "y", "equals": "z"}]},
        {"contains": "a"},
        {"claim": "x", "contains": "a", "bogus": 1},
    ],
)
def test_invalid_rules_rejected(doc):
    with pytest.raises(ValidationError):
        Rule.model_validate(doc)
