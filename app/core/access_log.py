"""Per-request notes for the access log line.

Layers that learn something worth one field on the request's log line (the
access dependency, the token cache outcome, the query handlers) call
`note(request, key=value, ...)`. The notes live in a plain dict on
`request.state`, which Starlette keeps in the ASGI scope, so
`AccessLogMiddleware` (app/core/middleware.py) can read them after the
response without importing any of those layers.

Never note a token, a key, claims or request content: only short labels,
the caller's requester / sub / group names, and counts.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

STATE_KEY = "access_log"


def note(request: Request, **fields: Any) -> None:
    """Set fields on this request's access log line. A None value removes the
    field. Never raises: logging must not break a request."""
    try:
        notes = getattr(request.state, STATE_KEY, None)
        if notes is None:
            notes = {}
            setattr(request.state, STATE_KEY, notes)
        for k, v in fields.items():
            if v is None:
                notes.pop(k, None)
            else:
                notes[k] = v
    except Exception:  # noqa: BLE001
        pass
