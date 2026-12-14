"""Read tokens: a short-lived, read-only OSDF token for ONE object.

For a private entry whose file sits in a protected namespace, this is how a
caller who may see the entry gets the bytes: the Library signs a token whose
only scope is `storage.read:<that object's path>`.

The feature is OFF unless the namespaces file says
`read_tokens: {enabled: true}`. While it is off nothing here mints: the flag
is checked in `issue()` itself, not only in the route, so no other caller of
this service can mint either.

Signing is the upload path's: the same TokenIssuer, the same per-namespace
issuer and key from the registry, the same scope path. The only difference is
the scope verb (`access="read"`).

Authorization is not decided here. `issue()` takes an EntryRecord, which
entry_access only ever builds for a viewer who may read that entry, so a token
cannot be requested for an entry without going through that decision. Entries
shared with a group later need no change in this file.
"""

from __future__ import annotations

import logging

from app.core.errors import ReadTokensDisabled, ReadTokenUnsupported, Unauthenticated
from app.core.namespaces import NamespaceRegistry
from app.services.entry_access import EntryRecord, Viewer
from app.services.token_issuer import IssuedToken, TokenIssuer

log = logging.getLogger("af3cache.read_tokens")


class ReadTokenService:
    def __init__(self, tokens: TokenIssuer, namespaces: NamespaceRegistry):
        self.tokens = tokens
        self.namespaces = namespaces

    @property
    def enabled(self) -> bool:
        return self.namespaces.read_tokens.enabled

    async def issue(self, entry: EntryRecord, viewer: Viewer) -> IssuedToken:
        """A read token for `entry`'s object, for a viewer who may read it
        (which is what holding the EntryRecord means)."""
        if not self.enabled:
            raise ReadTokensDisabled(
                "read tokens are not enabled on this deployment"
            )
        if not viewer.identified:
            # Tokens go to a known user, never to an anonymous or key caller.
            raise Unauthenticated(
                "a read token needs a signed-in user",
                extra={"remedy": "Send a CILogon access token as "
                                 "'Authorization: Bearer <token>'."},
            )
        if self.namespaces.resolve(entry.osdf_uri) is None:
            raise ReadTokenUnsupported(
                "this entry's object is not in a store the Library can issue "
                "tokens for"
            )
        issued = await self.tokens.issue(
            subject=viewer.sub or "",
            object_uri=entry.osdf_uri,
            ttl_seconds=self.namespaces.read_tokens.ttl_seconds,
            access="read",
        )
        log.info(
            "read token issued entry=%s visibility=%s sub=%s jti=%s expires=%s",
            entry.entry_id, entry.visibility, viewer.sub, issued.claim_jti,
            issued.expires_at.isoformat(),
        )
        return issued
