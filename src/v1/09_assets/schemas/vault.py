from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

SecretScope = Literal["company", "client", "project"]
SecretKind = Literal[
    "login",
    "api_key",
    "ssh_key",
    "database",
    "server",
    "bank_card",
    "note",
    "other",
]
PrincipalType = Literal["user", "org_unit", "project_team"]
GrantLevel = Literal["view", "edit", "manage"]


class ExtraFieldItem(BaseModel):
    label: str = Field(..., min_length=1, max_length=100)
    value: str = Field(..., max_length=2000)

    @field_validator("label")
    @classmethod
    def _strip_label(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("label cannot be blank")
        return cleaned


class VaultSecretCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    kind: SecretKind
    scope: SecretScope
    client_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    username: Optional[str] = Field(None, max_length=255)
    url: Optional[str] = Field(None, max_length=500)
    description: Optional[str] = Field(None, max_length=500)
    secret: str = Field(..., min_length=1, max_length=10000)
    notes: Optional[str] = Field(None, max_length=10000)
    extra_fields: list[ExtraFieldItem] = Field(default_factory=list, max_length=20)
    share_with_project_team: bool = False

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name cannot be blank")
        return cleaned


class VaultSecretUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    kind: Optional[SecretKind] = None
    scope: Optional[SecretScope] = None
    client_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    username: Optional[str] = Field(None, max_length=255)
    url: Optional[str] = Field(None, max_length=500)
    description: Optional[str] = Field(None, max_length=500)
    secret: Optional[str] = Field(None, min_length=1, max_length=10000)
    notes: Optional[str] = Field(None, max_length=10000)
    extra_fields: Optional[list[ExtraFieldItem]] = Field(None, max_length=20)

    @field_validator("name")
    @classmethod
    def _strip_optional_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name cannot be blank")
        return cleaned


class VaultSecretResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: str
    scope: str
    client_id: Optional[uuid.UUID] = None
    client_name: Optional[str] = None
    client_status: Optional[str] = None
    work_unit_id: Optional[uuid.UUID] = None
    project_name: Optional[str] = None
    username: Optional[str] = None
    url: Optional[str] = None
    description: Optional[str] = None
    current_version: Optional[int] = None
    my_level: Optional[GrantLevel] = None
    created_by: Optional[uuid.UUID] = None
    updated_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime
    archived_at: Optional[datetime] = None


class VaultRevealRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=500)
    version: Optional[int] = Field(None, ge=1)


class VaultRevealResponse(BaseModel):
    secret: str
    notes: Optional[str] = None
    extra_fields: list[ExtraFieldItem] = Field(default_factory=list)
    version: int
    revealed_at: datetime


class VaultVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version: int
    created_by: Optional[uuid.UUID] = None
    created_at: datetime


class VaultGrantCreate(BaseModel):
    principal_type: PrincipalType
    principal_id: uuid.UUID
    level: GrantLevel
    valid_to: Optional[datetime] = None


class VaultGrantResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    credential_id: uuid.UUID
    principal_type: str
    principal_id: uuid.UUID
    level: str
    granted_by: Optional[uuid.UUID] = None
    valid_to: Optional[datetime] = None
    created_at: datetime


class VaultAccessEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    credential_id: uuid.UUID
    user_id: uuid.UUID
    action: str
    version: Optional[int] = None
    reason: Optional[str] = None
    detail: Optional[str] = None
    created_at: datetime
