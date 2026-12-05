from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from booksync.api.schemas.auth import DeviceInfo


class DeviceDetails(DeviceInfo):
    current: bool


class DeviceRename(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    scopes: list[Literal["read", "write"]] = Field(default_factory=lambda: ["read"])
    expires_at: AwareDatetime | None = None

    @field_validator("expires_at")
    @classmethod
    def utc_expiry(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class TokenCreated(BaseModel):
    id: UUID
    token: str
    prefix: str
    device_id: UUID
    scopes: list[str]
    expires_at: datetime | None


class TokenDetails(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    device_id: UUID
    kind: str
    name: str | None
    scopes: list[str]
    prefix: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
