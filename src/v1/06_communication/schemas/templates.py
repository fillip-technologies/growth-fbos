from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class TemplateUpsert(BaseModel):
    subject: Optional[str] = Field(None, max_length=255)
    body: str = Field(..., min_length=1, max_length=4000)
    # SMS and WhatsApp: the template's ID at the provider (DLT template, MSG91 flow, Fast2SMS message ID,
    # WhatsApp template name), and what fills its variables, in order: each may use {{variables}}.
    provider_template_id: Optional[str] = Field(None, max_length=100)
    values: list[str] = Field(default_factory=list, max_length=10)


class TemplateResponse(BaseModel):
    event_type: str
    channel_type: str
    locale: str
    subject: Optional[str]
    body: str
    version_no: int
    provider_template_id: Optional[str] = None
    values: list[str] = []
    # The variables this event offers (from the catalog), for the editor.
    variables: list[str]
