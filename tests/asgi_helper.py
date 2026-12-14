"""Drive the app over raw ASGI.

httpx's ASGITransport asserts that every response completes, so it cannot
observe a response that is deliberately left incomplete (the device-flow
failure path, which makes the server drop the connection). This calls the app
directly and records every message it sends.
"""

from __future__ import annotations

import json as jsonlib
from dataclasses import dataclass, field
from typing import Any


@dataclass
class AsgiResult:
    status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    chunks: list[bytes] = field(default_factory=list)
    complete: bool = False  # saw the terminating `more_body: False` message

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)

    @property
    def text(self) -> str:
        return self.body.decode()

    @property
    def lines(self) -> list[str]:
        return [ln for ln in self.text.splitlines() if ln.strip()]

    def last_json(self) -> Any:
        return jsonlib.loads(self.lines[-1])


async def asgi_request(
    app,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json: Any = None,
    query: str = "",
    client: tuple[str, int] = ("203.0.113.9", 40000),
) -> AsgiResult:
    body = b"" if json is None else jsonlib.dumps(json).encode()
    hdrs = {"host": "t"}
    if json is not None:
        hdrs["content-type"] = "application/json"
        hdrs["content-length"] = str(len(body))
    hdrs.update({k.lower(): v for k, v in (headers or {}).items()})
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
        "client": client,
        "server": ("t", 80),
    }
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        # Never report a disconnect: the test client stays connected.
        import asyncio

        await asyncio.Event().wait()

    out = AsgiResult()

    async def send(message):
        if message["type"] == "http.response.start":
            out.status = message["status"]
            out.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            if message.get("body"):
                out.chunks.append(message["body"])
            if not message.get("more_body", False):
                out.complete = True

    await app(scope, receive, send)
    return out
