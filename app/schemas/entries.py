"""Schemas for the /v1/entries/{entry_id} endpoints."""

from __future__ import annotations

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


class EntryResponse(QueryHit):
    """The entry in the shape of a query hit (same fields, same meaning)."""
