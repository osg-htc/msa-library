"""Schemas for the /v1/entries endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.query import QueryHit


class EntryUpdate(BaseModel):
    visibility: Literal["public", "private"] = Field(
        description=(
            "The only supported change is 'public': the owner of a private "
            "entry publishes it. It is one-way; asking for 'private' on a "
            "public entry is refused with 409 visibility_change_not_allowed."
        )
    )


class ReadTokenResponse(BaseModel):
    read_token: str = Field(
        description=(
            "Bearer token for the OSDF origin, scoped to reading this entry's "
            "one object (`storage.read:<object path>`) and nothing else."
        )
    )
    token_type: str = "Bearer"
    expires_at: datetime = Field(description="When the token stops working (UTC).")


class EntryResponse(QueryHit):
    """The entry in the shape of a query hit (same fields, same meaning),
    plus when it was first published."""

    created_at: datetime | None = Field(
        default=None,
        description="When the entry was first published (UTC). Listings are "
        "ordered by it, newest first.",
    )


class EntryListResponse(BaseModel):
    items: list[EntryResponse]
    next_cursor: str | None = Field(
        description="Pass as `cursor` for the next page; null on the last page."
    )
