from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class TemplateUpsert(BaseModel):
    subject: Optional[str] = Field(None, max_length=255)
    body: str = Field(..., min_length=1, max_length=4000)


class TemplateResponse(BaseModel):
    event_type: str
    channel_type: str
    locale: str
    subject: Optional[str]
    body: str
    version_no: int
    # The variables this event offers (from the catalog), for the editor.
    variables: list[str]
