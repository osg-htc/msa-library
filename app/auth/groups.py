"""Named claim rules ("groups") evaluated against userinfo claims.

A rule is one of:

    {claim: isMemberOf, contains: "CO:COU:X:members:active"}
    {claim: acr, equals: "https://refeds.org/profile/mfa"}
    {claim: eppn, matches: ".*@wisc\\.edu"}
    {any_of: [<rule>, ...]}
    {all_of: [<rule>, ...]}
    {not: <rule>}

`contains` is an EXACT ELEMENT match on a list claim, never a substring test:
`...:members:all` must not satisfy a rule for `...:members:active`. On a string
claim it only works with an explicit `separator` (e.g. ";" for `affiliation`).
A missing claim never matches, so `not` of a rule on a missing claim is true.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    claim: str | None = None
    contains: str | None = None
    equals: str | None = None
    matches: str | None = None
    separator: str | None = None
    any_of: list[Rule] | None = None
    all_of: list[Rule] | None = None
    not_: Rule | None = Field(default=None, alias="not")

    @model_validator(mode="after")
    def _one_form(self) -> Rule:
        forms = [
            self.claim is not None,
            self.any_of is not None,
            self.all_of is not None,
            self.not_ is not None,
        ]
        if sum(forms) != 1:
            raise ValueError(
                "a rule needs exactly one of: claim, any_of, all_of, not"
            )
        ops = [self.contains is not None, self.equals is not None, self.matches is not None]
        if self.claim is not None:
            if not self.claim.strip():
                raise ValueError("claim must not be empty")
            if sum(ops) != 1:
                raise ValueError(
                    f"claim rule on {self.claim!r} needs exactly one of: "
                    "contains, equals, matches"
                )
            if self.separator is not None and self.contains is None:
                raise ValueError("separator is only valid with contains")
            if self.separator == "":
                raise ValueError("separator must not be empty")
            if self.matches is not None:
                try:
                    re.compile(self.matches)
                except re.error as e:
                    raise ValueError(f"matches: invalid regex: {e}") from e
        else:
            if any(ops) or self.separator is not None:
                raise ValueError(
                    "contains/equals/matches/separator need a claim"
                )
            if self.any_of is not None and not self.any_of:
                raise ValueError("any_of must not be empty")
            if self.all_of is not None and not self.all_of:
                raise ValueError("all_of must not be empty")
        return self


Rule.model_rebuild()


def evaluate(rule: Rule, claims: Mapping[str, Any]) -> bool:
    if rule.any_of is not None:
        return any(evaluate(r, claims) for r in rule.any_of)
    if rule.all_of is not None:
        return all(evaluate(r, claims) for r in rule.all_of)
    if rule.not_ is not None:
        return not evaluate(rule.not_, claims)

    value = claims.get(rule.claim)  # type: ignore[arg-type]
    if value is None:
        return False
    if rule.contains is not None:
        if isinstance(value, (list, tuple)):
            return any(isinstance(v, str) and v == rule.contains for v in value)
        if isinstance(value, str) and rule.separator is not None:
            return rule.contains in [p.strip() for p in value.split(rule.separator)]
        return False
    if rule.equals is not None:
        if isinstance(value, bool):
            return str(value).lower() == rule.equals.lower()
        if isinstance(value, (str, int, float)):
            return str(value) == rule.equals
        return False
    if rule.matches is not None:
        return isinstance(value, str) and re.fullmatch(rule.matches, value) is not None
    return False


def resolve_groups(groups: Mapping[str, Rule], claims: Mapping[str, Any]) -> frozenset[str]:
    """Names of every configured group the claims satisfy."""
    return frozenset(name for name, rule in groups.items() if evaluate(rule, claims))
