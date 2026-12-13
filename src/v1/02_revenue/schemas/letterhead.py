from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

LetterheadPart = Literal["header", "footer"]


class LetterheadResponse(BaseModel):
    """Which letterhead images the organization has. The images themselves come from GET /letterhead/{part}."""

    has_header: bool
    has_footer: bool
    # 0 until the organization first sets an image.
    version: int
    updated_at: Optional[datetime] = None


class LetterheadImageUpload(BaseModel):
    """A PNG or JPEG, base64 encoded. Its type is read from the file itself, not from the name."""

    model_config = ConfigDict(extra="forbid")

    # The service checks the decoded size (services/letterhead_service.py MAX_IMAGE_BYTES).
    content_base64: str = Field(min_length=1)
