import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, Integer, LargeBinary, String
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

# Up to 16 MB in MySQL; the API keeps each image far below that (services/letterhead_service.py).
Image = LargeBinary().with_variant(mysql.MEDIUMBLOB(), "mysql")


class OrgLetterhead(Base):
    """
    One organization's letterhead: a top image and a bottom image, each optional, drawn on every page
    of its proposal, quotation and proforma invoice PDFs. Without a row (or an image) the PDF keeps its
    plain text heading. A PDF already sent keeps the letterhead it was drawn with: it is stored, not redrawn.
    Created by the migration `a7c1d2e3f4b5`.
    """

    __tablename__ = "org_letterheads"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True)
    header_image: Mapped[Optional[bytes]] = mapped_column(Image, nullable=True)
    header_mime: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    footer_image: Mapped[Optional[bytes]] = mapped_column(Image, nullable=True)
    footer_mime: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
