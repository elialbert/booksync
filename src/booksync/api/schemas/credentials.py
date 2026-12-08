from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from booksync.api.schemas.auth import DeviceInfo
from booksync.errors import ApiError


class DeviceDetails(DeviceInfo):
    current: bool
    library_management: dict


class DeviceRename(BaseModel):
    name: str = Field(min_length=1, max_length=255)


def _read_scopes() -> list[Literal["read", "write"]]:
    return ["read"]


class TokenCreate(BaseModel):
    kind: Literal["api", "agent"] = "api"
    name: str = Field(min_length=1, max_length=255)
    scopes: list[Literal["read", "write"]] = Field(
        default_factory=_read_scopes, min_length=1
    )
    expires_at: AwareDatetime | None = None

    @model_validator(mode="before")
    @classmethod
    def strict_agent_fields(cls, value):
        if isinstance(value, dict) and value.get("kind") == "agent":
            if set(value) - {"kind", "name", "scopes", "expires_at"}:
                raise ApiError(
                    422,
                    "unknown_field",
                    "Unknown field",
                    "Unknown agent token creation field.",
                )
            expiry = value.get("expires_at")
            if expiry is not None and not (
                isinstance(expiry, datetime)
                or isinstance(expiry, str)
                and "T" in expiry.upper()
            ):
                raise ValueError("Expiry must be an RFC 3339 timestamp.")
        return value

    @model_validator(mode="after")
    def agent_scopes(self):
        if self.kind == "agent":
            if "scopes" not in self.model_fields_set:
                self.scopes = ["read", "write"]
            elif set(self.scopes) != {"read", "write"}:
                raise ValueError("Agent tokens require read and write scopes.")
            self.scopes = ["read", "write"]
        return self

    @field_validator("expires_at")
    @classmethod
    def utc_expiry(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        try:
            value = value.astimezone(UTC)
        except OverflowError as error:
            raise ValueError(
                "Expiry is outside the supported datetime range."
            ) from error
        if value <= datetime.now(UTC):
            raise ValueError("Expiry must be in the future.")
        return value


class TokenCreated(BaseModel):
    kind: str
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
