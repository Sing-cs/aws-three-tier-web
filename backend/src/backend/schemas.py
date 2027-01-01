"""Pydantic request/response schemas."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    StrictBool,
    StringConstraints,
    field_serializer,
)

TitleStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
]


class TodoCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TitleStr


class TodoUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    completed: StrictBool


def _to_utc_z(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


class TodoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    completed: bool
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _serialize_dt(self, value: datetime, _info) -> str:
        return _to_utc_z(value)


class HealthOut(BaseModel):
    status: str
    db: str


class LivenessOut(BaseModel):
    status: str
