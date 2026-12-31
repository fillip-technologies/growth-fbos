from typing import Optional
import uuid

from pydantic import BaseModel, Field, model_validator


class ServiceChange(BaseModel):
    """Told to a whole company, or (things only one person sees) to one user."""

    organization_id: Optional[uuid.UUID] = None
    user_id: Optional[uuid.UUID] = None
    resources: list[str] = Field(max_length=500)

    @model_validator(mode="after")
    def names_one_audience(self) -> "ServiceChange":
        if (self.organization_id is None) == (self.user_id is None):
            raise ValueError("Give organization_id or user_id, not both")
        return self


class ServiceChanges(BaseModel):
    """What a service changed by itself (a background job, a webhook), in resource names only."""

    service: str = Field(pattern="^[a-z]+$", max_length=40)
    age_ms: int = Field(0, ge=0, description="How long ago the last of these was saved")
    changes: list[ServiceChange] = Field(max_length=1000)
