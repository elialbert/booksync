from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class DeviceInput(BaseModel):
    id: UUID | None = None
    name: str = Field(min_length=1, max_length=255)
    platform: Literal["ios", "android", "web", "agent", "other"]
    client_version: str | None = Field(default=None, max_length=255)


class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=4096)
    device: DeviceInput


class UserInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str


class DeviceInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    platform: str
    client_version: str | None
    created_at: datetime
    last_seen_at: datetime | None
    last_pull_rev: int
    revoked_at: datetime | None


class LoginResult(BaseModel):
    token: str
    token_id: UUID
    device_id: UUID
    user: UserInfo
    scopes: list[str]


class MeResult(BaseModel):
    user: UserInfo
    tenant_id: UUID
    share_with_team: bool
    device: DeviceInfo
    scopes: list[str]
