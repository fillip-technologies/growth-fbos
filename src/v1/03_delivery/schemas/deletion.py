from typing import Optional
import uuid

from pydantic import BaseModel, Field


class Blocker(BaseModel):
    code: str
    message: str
    count: int = 0


class ImpactRow(BaseModel):
    kind: str
    label: str
    count: int


class DeletionImpact(BaseModel):
    subject_type: str
    subject_id: uuid.UUID
    name: str
    can_delete: bool
    blockers: list[Blocker] = Field(default_factory=list)
    deletes: list[ImpactRow] = Field(default_factory=list)
    unlinks: list[ImpactRow] = Field(default_factory=list)


class InternalSubjectImpact(BaseModel):
    deletes: list[ImpactRow] = Field(default_factory=list)
    unlinks: list[ImpactRow] = Field(default_factory=list)
