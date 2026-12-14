"""auth.yaml: the whole inbound access policy in one file.

Issuer (CILogon), named group rules, enrollment flows, and one entry per route
pattern listing ordered access tiers with their accepted credentials, rate and
concurrency limits, device-flow behaviour and outage behaviour, plus optional per-option controls
(`options:`) for opt-in request features. Reference and
examples: deploy/jetstream2/auth.yaml.example, deploy/jetstream2/docs/auth.md.

Loaded once at app construction (same pattern as app/core/namespaces.py). The
file is MANDATORY: a missing or invalid file stops the container. So does a
route no entry covers, so a route added later cannot ship unprotected, and an
entry that matches no route or an option name no route supports, so a typo
cannot silently protect nothing.

Check a file without starting the app:

    python -m app.core.auth_config deploy/jetstream2/auth.yaml
"""

from __future__ import annotations

import logging
import os
import re
import string
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app.auth.groups import Rule

log = logging.getLogger("af3cache.auth.config")

CredentialType = Literal["bearer", "device", "api_key", "admin_key"]
BUILTIN_WHO = ("anonymous", "authenticated")
_ENROLLMENT_PLACEHOLDERS = frozenset({"route", "groups"})
_DEVICE_PLACEHOLDERS = frozenset({"user_code", "route", "groups"})
_OPTION_NAME = re.compile(r"[a-z][a-z0-9_]*")


class AuthConfigError(ValueError):
    """auth.yaml is missing, unparseable, invalid, or does not line up with
    the app's routes. Raised at startup, never on a request path."""


# --- URL templates ------------------------------------------------------------


def _placeholders(template: str) -> set[str]:
    try:
        return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}
    except ValueError as e:
        raise ValueError(f"bad URL template {template!r}: {e}") from e


def _check_template(template: str, allowed: frozenset[str], *, require: str | None = None) -> str:
    template = template.strip()
    if not (template.startswith("https://") or template.startswith("http://")):
        raise ValueError(f"URL {template!r} must be http(s)")
    if not template.isascii() or any(ch.isspace() for ch in template):
        raise ValueError(f"URL {template!r} must be ASCII without whitespace")
    found = _placeholders(template)
    unknown = found - allowed
    if unknown:
        raise ValueError(
            f"URL {template!r}: unknown placeholder(s) {sorted(unknown)}; "
            f"allowed: {sorted(allowed)}"
        )
    if require and require not in found:
        raise ValueError(f"URL {template!r} must contain {{{require}}}")
    return template


def render_url(template: str, **values: str) -> str:
    """Fill a validated template; every value is URL-encoded."""
    return template.format(**{k: quote(str(v), safe="") for k, v in values.items()})


# --- models -------------------------------------------------------------------


class TokenCacheConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revalidate_after_seconds: float = Field(default=60, gt=0)
    negative_cache_seconds: float = Field(default=60, gt=0)
    token_lifetime_seconds: float = Field(default=900, gt=0)
    upstream_timeout_seconds: float = Field(default=5, gt=0)
    max_entries: int = Field(default=10000, gt=0)


class IssuerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Plain str: compared byte-for-byte with the `iss` claim.
    issuer: str
    client_id: str
    client_secret: str = Field(repr=False)
    device_scopes: list[str] = ["openid", "profile", "email", "org.cilogon.userinfo"]
    requester_claims: list[str] = Field(default=["eppn", "email", "sub"], min_length=1)
    accepted_audiences: list[str] = []
    token_cache: TokenCacheConfig = TokenCacheConfig()

    @field_validator("issuer")
    @classmethod
    def _issuer(cls, v: str) -> str:
        v = v.strip()
        if not (v.startswith("https://") or v.startswith("http://")):
            raise ValueError("issuer must be an http(s) URL")
        return v

    @field_validator("client_id", "client_secret")
    @classmethod
    def _nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v.strip()

    @property
    def audiences(self) -> frozenset[str]:
        """Accepted userinfo `aud` values: our own client plus the listed ones."""
        return frozenset({self.client_id, *self.accepted_audiences})


class RateLimit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    per_minute: int = Field(gt=0)
    burst: int | None = Field(default=None, gt=0)
    key: Literal["ip", "identity"] = "ip"


class Concurrency(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_in_flight: int = Field(gt=0)
    key: Literal["ip", "identity"] = "ip"


class Tier(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A list of group names (any one suffices), or a built-in.
    who: list[str] | Literal["anonymous", "authenticated"]
    credentials: list[CredentialType] = ["bearer", "device"]
    rate_limit: RateLimit | None = None
    concurrency: Concurrency | None = None
    stale_claims: Literal["allow", "deny"] = "deny"

    @field_validator("rate_limit", "concurrency", mode="before")
    @classmethod
    def _none_word(cls, v: Any) -> Any:
        return None if isinstance(v, str) and v.strip().lower() == "none" else v

    @field_validator("who")
    @classmethod
    def _who(cls, v: Any) -> Any:
        if isinstance(v, list):
            if not v:
                raise ValueError("who must not be an empty list")
            for name in v:
                if name in BUILTIN_WHO:
                    raise ValueError(
                        f"{name!r} is a built-in: write `who: {name}`, not a list"
                    )
        return v

    @field_validator("credentials")
    @classmethod
    def _creds(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("credentials must not be empty")
        return v

    @property
    def is_anonymous(self) -> bool:
        return self.who == "anonymous"

    @property
    def group_names(self) -> list[str]:
        return list(self.who) if isinstance(self.who, list) else []


class Match(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    methods: list[str] | None = None

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith("/"):
            raise ValueError("path must start with '/'")
        return v

    @field_validator("methods")
    @classmethod
    def _methods(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if not v:
            raise ValueError("methods must not be empty (omit it to match all)")
        return [m.upper() for m in v]


class ForbiddenRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    who: list[str] | None = None
    enrollment: str


def _check_tiers(where: str, tiers: list[Tier]) -> list[int]:
    """Rules every ordered tier list obeys. Returns the anonymous tier's
    index as a 0- or 1-element list."""
    anon = [i for i, t in enumerate(tiers) if t.is_anonymous]
    if len(anon) > 1:
        raise ValueError(f"{where}: more than one anonymous tier")
    if anon and anon[0] != len(tiers) - 1:
        raise ValueError(
            f"{where}: the anonymous tier must be last (it matches every caller)"
        )
    for t in tiers:
        if t.is_anonymous:
            for lim in (t.rate_limit, t.concurrency):
                if lim is not None and lim.key == "identity":
                    raise ValueError(
                        f"{where}: `key: identity` cannot be used on the anonymous tier"
                    )
    return anon


def _check_forbidden(where: str, on_forbidden: str | list[ForbiddenRule] | None) -> None:
    if not isinstance(on_forbidden, list):
        return
    if not on_forbidden:
        raise ValueError(f"{where}: on_forbidden list must not be empty")
    for r in on_forbidden[:-1]:
        if not r.who:
            raise ValueError(f"{where}: only the last on_forbidden rule may omit `who`")
    if on_forbidden[-1].who:
        raise ValueError(f"{where}: on_forbidden must end with a fallback rule (no `who`)")


def _accepted_groups(tiers: list[Tier]) -> list[str]:
    out: list[str] = []
    for t in tiers:
        for g in t.group_names:
            if g not in out:
                out.append(g)
    return out


class RouteOption(BaseModel):
    """Extra controls for one opt-in feature of a route (a request flag such
    as /v2/query's `similarity_search`). The route entry still decides who the
    caller is; these tiers are then tried against that caller, on top of the
    route's own tier and limits, with their own limit buckets."""

    model_config = ConfigDict(extra="forbid")

    on_forbidden: str | list[ForbiddenRule] | None = None
    tiers: list[Tier] = Field(min_length=1)

    @property
    def accepted_groups(self) -> list[str]:
        return _accepted_groups(self.tiers)


class RouteEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    match: Match
    public: bool = False
    optional: bool = False
    on_no_credential: Literal["anonymous", "device_flow", "reject"] = "reject"
    on_idp_unavailable: Literal["503", "401", "anonymous"] = "503"
    on_forbidden: str | list[ForbiddenRule] | None = None
    device_login_url: str | None = None
    anonymous_hint: str | None = None
    tiers: list[Tier] = []
    options: dict[str, RouteOption] = {}

    @field_validator("options")
    @classmethod
    def _option_names(cls, v: dict[str, RouteOption]) -> dict[str, RouteOption]:
        for name in v:
            if not _OPTION_NAME.fullmatch(name):
                raise ValueError(
                    f"option name {name!r} must be lower-case letters, digits and '_'"
                )
        return v

    @field_validator("on_idp_unavailable", mode="before")
    @classmethod
    def _status_as_str(cls, v: Any) -> Any:
        # YAML reads a bare 503 as an int.
        return str(v) if isinstance(v, int) and not isinstance(v, bool) else v

    @field_validator("device_login_url")
    @classmethod
    def _device_url(cls, v: str | None) -> str | None:
        return None if v is None else _check_template(
            v, _DEVICE_PLACEHOLDERS, require="user_code"
        )

    @model_validator(mode="after")
    def _shape(self) -> RouteEntry:
        where = f"route {self.match.path!r}"
        if self.public:
            if (
                self.tiers or self.on_forbidden or self.anonymous_hint
                or self.device_login_url or self.options
            ):
                raise ValueError(f"{where}: a public route takes no tiers or auth options")
            return self
        if not self.tiers:
            raise ValueError(f"{where}: needs `tiers:` (or `public: true`)")
        anon = _check_tiers(where, self.tiers)
        if self.on_no_credential == "anonymous" and not anon:
            raise ValueError(f"{where}: on_no_credential: anonymous needs an anonymous tier")
        if self.on_idp_unavailable == "anonymous" and not anon:
            raise ValueError(f"{where}: on_idp_unavailable: anonymous needs an anonymous tier")
        if self.anonymous_hint and not anon:
            raise ValueError(f"{where}: anonymous_hint needs an anonymous tier")
        if self.on_no_credential == "device_flow" and not self.accepts("device"):
            raise ValueError(
                f"{where}: on_no_credential: device_flow needs a tier accepting `device`"
            )
        _check_forbidden(where, self.on_forbidden)
        for name, opt in self.options.items():
            _check_tiers(f"{where} option {name!r}", opt.tiers)
            _check_forbidden(f"{where} option {name!r}", opt.on_forbidden)
        return self

    @property
    def anonymous_tier(self) -> int | None:
        for i, t in enumerate(self.tiers):
            if t.is_anonymous:
                return i
        return None

    def accepts(self, credential: str) -> bool:
        """Does any non-anonymous tier accept this credential type?"""
        return any(credential in t.credentials for t in self.tiers if not t.is_anonymous)

    @property
    def accepted_groups(self) -> list[str]:
        return _accepted_groups(self.tiers)


class Enrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    message: str

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return _check_template(v, _ENROLLMENT_PLACEHOLDERS)

    @field_validator("message")
    @classmethod
    def _msg(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("message must not be empty")
        if "\n" in v or "\r" in v:
            raise ValueError("message must be a single line (it is sent as a header)")
        if not v.isascii() or not v.isprintable():
            raise ValueError(
                "message must be printable ASCII (it is sent as an HTTP header)"
            )
        return v


class UploadSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    who: list[str] = Field(min_length=1)
    # Never api_key: its requester is self-declared.
    credentials: list[Literal["bearer", "device"]] = ["bearer", "device"]


class DeviceFlowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verification_url_template: str = "https://cilogon.org/device/?user_code={user_code}"
    max_wait_seconds: float = Field(default=600, gt=0)
    max_pending_total: int = Field(default=50, gt=0)
    max_pending_per_ip: int = Field(default=2, gt=0)
    starts_per_minute_per_ip: int = Field(default=5, gt=0)
    # Base URL of the web portal, whose /device page signs the person in,
    # checks enrolment, then sends them on to the identity provider's device
    # page. When set, `<portal_base_url>/device?code=<user_code>` is the link
    # a device login tells people to open, and the link built from
    # `verification_url_template` is shown as a fallback. Unset: only the
    # latter is shown, as before.
    portal_base_url: str | None = None
    # POST /v1/device/{user_code}/reject calls allowed per client address.
    rejects_per_minute_per_ip: int = Field(default=30, gt=0)
    # GET /v1/device/{user_code} calls allowed per client address. It answers
    # whether a code exists, so this is what bounds guessing.
    status_checks_per_minute_per_ip: int = Field(default=60, gt=0)
    # How long a finished login is remembered, so that endpoint can answer
    # approved / denied / expired instead of unknown.
    status_retention_seconds: float = Field(default=3600, gt=0)

    @field_validator("verification_url_template")
    @classmethod
    def _tmpl(cls, v: str) -> str:
        return _check_template(v, _DEVICE_PLACEHOLDERS, require="user_code")

    @field_validator("portal_base_url")
    @classmethod
    def _portal(cls, v: str | None) -> str | None:
        if v is None:
            return None
        # A plain base URL: http(s), no placeholders, no query or fragment
        # (the path and the `code` parameter are appended to it).
        v = _check_template(v, frozenset()).rstrip("/")
        if "?" in v or "#" in v:
            raise ValueError(f"portal_base_url {v!r} must not carry a query or fragment")
        return v


class AuthFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    enforcement: Literal["enforce", "monitor"] = "enforce"
    issuers: dict[str, IssuerConfig]
    groups: dict[str, Rule]
    enrollments: dict[str, Enrollment] = {}
    default_enrollment: str | None = None
    routes: list[RouteEntry]
    upload_sources: list[UploadSource] = []
    device_flow: DeviceFlowConfig = DeviceFlowConfig()

    @model_validator(mode="after")
    def _cross_refs(self) -> AuthFile:
        # Opaque access tokens do not say who issued them, so there is no way
        # to route a token to one of several issuers.
        if len(self.issuers) != 1:
            raise ValueError("exactly one issuer must be configured")
        for name in self.groups:
            if name in BUILTIN_WHO:
                raise ValueError(f"group name {name!r} is reserved")

        def need_groups(names: Iterable[str], where: str) -> None:
            for g in names:
                if g not in self.groups:
                    raise ValueError(f"{where}: undefined group {g!r}")

        def need_flow(name: str | None, where: str) -> None:
            if name is not None and name not in self.enrollments:
                raise ValueError(f"{where}: undefined enrollment {name!r}")

        need_flow(self.default_enrollment, "default_enrollment")
        if not self.routes:
            raise ValueError("routes must not be empty")
        def need_forbidden(on_forbidden: str | list[ForbiddenRule] | None, where: str) -> None:
            if isinstance(on_forbidden, str):
                need_flow(on_forbidden, f"{where}: on_forbidden")
            elif isinstance(on_forbidden, list):
                for fr in on_forbidden:
                    need_flow(fr.enrollment, f"{where}: on_forbidden")
                    need_groups(fr.who or [], f"{where}: on_forbidden")

        for r in self.routes:
            where = f"route {r.match.path!r}"
            for t in r.tiers:
                need_groups(t.group_names, where)
            need_flow(r.anonymous_hint, f"{where}: anonymous_hint")
            need_forbidden(r.on_forbidden, where)
            for name, opt in r.options.items():
                owhere = f"{where} option {name!r}"
                for t in opt.tiers:
                    need_groups(t.group_names, owhere)
                need_forbidden(opt.on_forbidden, owhere)
        for u in self.upload_sources:
            need_groups(u.who, f"upload_sources {u.source!r}")
        return self


# --- route matching -----------------------------------------------------------


def path_matches(pattern: str, path: str) -> bool:
    """Match a route TEMPLATE against a pattern. Segments compare literally
    (`{ingestion_id}` is just text); `*` is exactly one segment; `**` is any
    number of trailing or intermediate segments, including none."""
    pat = [s for s in pattern.split("/") if s != ""]
    segs = [s for s in path.split("/") if s != ""]

    def rec(i: int, j: int) -> bool:
        if i == len(pat):
            return j == len(segs)
        if pat[i] == "**":
            return any(rec(i + 1, k) for k in range(j, len(segs) + 1))
        if j == len(segs):
            return False
        if pat[i] == "*" or pat[i] == segs[j]:
            return rec(i + 1, j + 1)
        return False

    return rec(0, 0)


def _entry_matches(entry: RouteEntry, path: str, method: str) -> bool:
    if entry.match.methods is not None and method.upper() not in entry.match.methods:
        return False
    return path_matches(entry.match.path, path)


# --- loaded config ------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedEnrollment:
    name: str
    url: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"url": self.url, "message": self.message}


@dataclass(frozen=True)
class AuthConfig:
    """Immutable view of a validated auth.yaml."""

    file: AuthFile
    source: str | None = None

    @property
    def enabled(self) -> bool:
        return self.file.enabled

    @property
    def monitor(self) -> bool:
        return self.file.enforcement == "monitor"

    @property
    def issuer_name(self) -> str:
        return next(iter(self.file.issuers))

    @property
    def issuer(self) -> IssuerConfig:
        return next(iter(self.file.issuers.values()))

    @property
    def groups(self) -> Mapping[str, Rule]:
        return self.file.groups

    @property
    def device_flow(self) -> DeviceFlowConfig:
        return self.file.device_flow

    def entry_for(self, path: str, method: str) -> RouteEntry | None:
        """First entry matching a route template + method."""
        for e in self.file.routes:
            if _entry_matches(e, path, method):
                return e
        return None

    def bind_routes(
        self,
        routes: Iterable[tuple[str, Iterable[str]]],
        declared_options: Mapping[str, Iterable[str]] | None = None,
    ) -> dict[tuple[str, str], RouteEntry]:
        """Resolve every (route template, method) of the app to its entry.

        `declared_options` maps a route template to the option names its
        handler gates (app/auth/access.py `option_gate`). When given, an
        `options:` name that no route bound to its entry declares is an error.

        Raises AuthConfigError naming each uncovered route, each non-optional
        entry that matched nothing, and each undeclared option."""
        bound: dict[tuple[str, str], RouteEntry] = {}
        uncovered: list[str] = []
        used: set[int] = set()
        declared: dict[int, set[str]] = {}
        for path, methods in routes:
            for method in sorted(m.upper() for m in methods):
                entry = self.entry_for(path, method)
                if entry is None:
                    uncovered.append(f"{method} {path}")
                    continue
                bound[(path, method)] = entry
                used.add(id(entry))
                if declared_options is not None:
                    declared.setdefault(id(entry), set()).update(
                        declared_options.get(path, ())
                    )
        problems: list[str] = []
        if uncovered:
            problems.append(
                "route(s) not covered by any `routes:` entry: " + ", ".join(sorted(uncovered))
            )
        dead = [
            e.match.path for e in self.file.routes if id(e) not in used and not e.optional
        ]
        if dead:
            problems.append(
                "`routes:` entr(ies) matching no route (typo? shadowed by an earlier "
                "entry? else mark `optional: true`): " + ", ".join(dead)
            )
        if declared_options is not None:
            for e in self.file.routes:
                if id(e) not in used:
                    continue
                known = declared.get(id(e), set())
                unknown = sorted(set(e.options) - known)
                if unknown:
                    problems.append(
                        f"route {e.match.path!r}: `options:` name(s) no matching route "
                        f"supports (typo?): {', '.join(unknown)}; supported here: "
                        f"{', '.join(sorted(known)) or 'none'}"
                    )
        if problems:
            raise AuthConfigError(f"{self.source or 'auth config'}: " + "; ".join(problems))
        return bound

    # -- enrollment / hint / device link resolution --

    def _resolve_flow(
        self, name: str | None, entry: RouteEntry | RouteOption, route: str
    ) -> ResolvedEnrollment | None:
        if name is None:
            return None
        flow = self.file.enrollments[name]
        return ResolvedEnrollment(
            name=name,
            url=render_url(flow.url, route=route, groups=",".join(entry.accepted_groups)),
            message=flow.message,
        )

    def _forbidden_flow(
        self, on_forbidden: str | list[ForbiddenRule] | None, groups: frozenset[str]
    ) -> str | None:
        if isinstance(on_forbidden, list):
            for rule in on_forbidden:
                if not rule.who or any(g in groups for g in rule.who):
                    return rule.enrollment
            return None
        if isinstance(on_forbidden, str):
            return on_forbidden
        return self.file.default_enrollment

    def forbidden_enrollment(
        self, entry: RouteEntry, groups: frozenset[str], route: str
    ) -> ResolvedEnrollment | None:
        """The flow to show a valid but refused caller on this route."""
        return self._resolve_flow(self._forbidden_flow(entry.on_forbidden, groups), entry, route)

    def option_forbidden_enrollment(
        self, entry: RouteEntry, option: str, groups: frozenset[str], route: str
    ) -> ResolvedEnrollment | None:
        """The flow to show a caller the route admits but the option refuses.
        The option's own `on_forbidden`, else the route's; `{groups}` is the
        option's groups."""
        opt = entry.options[option]
        on_forbidden = opt.on_forbidden if opt.on_forbidden is not None else entry.on_forbidden
        return self._resolve_flow(self._forbidden_flow(on_forbidden, groups), opt, route)

    def anonymous_hint(self, entry: RouteEntry, route: str) -> ResolvedEnrollment | None:
        return self._resolve_flow(entry.anonymous_hint, entry, route)

    def device_login_url(self, entry: RouteEntry, user_code: str, route: str) -> str:
        template = entry.device_login_url or self.file.device_flow.verification_url_template
        return render_url(
            template, user_code=user_code, route=route,
            groups=",".join(entry.accepted_groups),
        )

    def portal_device_url(self, user_code: str) -> str | None:
        """The portal's device page for this code, or None when no portal is
        configured (`device_flow.portal_base_url`)."""
        base = self.file.device_flow.portal_base_url
        if base is None:
            return None
        return f"{base}/device?code={quote(user_code, safe='')}"

    def publish_source_for(self, method: str, groups: frozenset[str]) -> str | None:
        """Source a verified caller's uploads publish under, or None for the
        default (community). First matching `upload_sources` entry wins."""
        for u in self.file.upload_sources:
            if method in u.credentials and any(g in groups for g in u.who):
                return u.source
        return None


def _describe(e: ValidationError) -> str:
    parts = []
    for err in e.errors(include_input=False, include_url=False, include_context=False):
        loc = ".".join(str(x) for x in err["loc"]) or "(top level)"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def parse_auth_config(data: Any, *, source: str | None = None) -> AuthConfig:
    """Validate an already-parsed document (tests build configs from dicts)."""
    label = source or "auth config"
    if data is None:
        raise AuthConfigError(f"{label}: file is empty")
    if not isinstance(data, dict):
        raise AuthConfigError(f"{label}: top level must be a mapping")
    try:
        parsed = AuthFile.model_validate(data)
    except ValidationError as e:
        # Never str(e): pydantic echoes the offending input, and the issuer
        # block holds the client secret. Location and message only.
        raise AuthConfigError(f"{label}: invalid: {_describe(e)}") from None
    return AuthConfig(file=parsed, source=source)


def load_auth_config(path: str | os.PathLike) -> AuthConfig:
    path = os.fspath(path)
    if not os.path.exists(path):
        raise AuthConfigError(
            f"auth config {path!r} not found (AUTH_CONFIG_FILE). The file is "
            "mandatory; start from deploy/jetstream2/auth.yaml.example with "
            "`enabled: false` for today's behaviour"
        )
    if os.path.isdir(path):
        raise AuthConfigError(
            f"auth config {path!r} is a directory (bind mount of a missing host file?)"
        )
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except OSError as e:
        raise AuthConfigError(f"{path}: cannot parse: {e.strerror or e}") from e
    except yaml.YAMLError as e:
        # Position only: the full message quotes the offending source line,
        # which may be the client secret.
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = getattr(e, "problem", None) or "invalid YAML"
        raise AuthConfigError(f"{path}: cannot parse: {problem}{where}") from None
    cfg = parse_auth_config(data, source=path)
    f = cfg.file
    log.info(
        "auth: loaded %s: enabled=%s enforcement=%s issuer=%s groups=%s routes=%d",
        path, f.enabled, f.enforcement, cfg.issuer.issuer,
        ",".join(sorted(f.groups)), len(f.routes),
    )
    return cfg


def _main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m app.core.auth_config <auth.yaml>", file=sys.stderr)
        return 2
    try:
        cfg = load_auth_config(argv[1])
    except AuthConfigError as e:
        print(f"INVALID: {e}", file=sys.stderr)
        return 1
    f = cfg.file
    print(f"OK: {argv[1]}")
    print(f"  enabled={f.enabled} enforcement={f.enforcement} issuer={cfg.issuer.issuer}")
    print(f"  groups: {', '.join(sorted(f.groups))}")
    for r in f.routes:
        methods = ",".join(r.match.methods) if r.match.methods else "*"
        if r.public:
            desc = "public"
        else:
            desc = " > ".join(
                (t.who if isinstance(t.who, str) else "|".join(t.who)) for t in r.tiers
            )
        print(f"  {methods:8} {r.match.path:32} {desc}")
        for name, opt in r.options.items():
            odesc = " > ".join(
                (t.who if isinstance(t.who, str) else "|".join(t.who)) for t in opt.tiers
            )
            print(f"  {'':8} {'  option ' + name:32} {odesc}")
    print("  note: route coverage and option names are checked against the app at "
          "startup, not here")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
