"""
Each organization's letterhead: a top and a bottom image for its proposal, quotation and proforma PDFs.

Images are kept in Revenue's own table (they are small and every PDF needs them). An upload must open
as a PNG or JPEG; fully transparent borders are trimmed off, so the visible part spans the page width.
The renderer gets each image as a data URI with its shape, so WeasyPrint never fetches a URL.
"""

import base64
import binascii
from dataclasses import dataclass
from io import BytesIO
from datetime import datetime, timezone
from typing import Optional
import uuid

from PIL import Image, UnidentifiedImageError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import LetterheadImageInvalidError, LetterheadImageNotFoundError
from models.letterhead import OrgLetterhead
from schemas.letterhead import LetterheadPart, LetterheadResponse

MAX_IMAGE_BYTES = 2 * 1024 * 1024
# Far above any letterhead (a 300 dpi A4-wide strip is about 2,500 × 800), far below a decompression bomb.
MAX_IMAGE_PIXELS = 20_000_000

_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg"}


@dataclass(frozen=True)
class LetterheadImage:
    """One image as a data URI, ready for an <img src>, and its shape (height ÷ width) for the page layout."""

    uri: str
    ratio: float


@dataclass(frozen=True)
class LetterheadImages:
    """The top and bottom images; either may be missing."""

    header: Optional[LetterheadImage] = None
    footer: Optional[LetterheadImage] = None


def _open(content: bytes) -> Image.Image:
    """The image, read far enough to know its type and size; LETTERHEAD_IMAGE_INVALID if it isn't one."""
    try:
        image = Image.open(BytesIO(content))
    except (UnidentifiedImageError, OSError):
        raise LetterheadImageInvalidError("Only PNG and JPEG images can be used for a letterhead.")
    if image.format not in _TYPES:
        raise LetterheadImageInvalidError("Only PNG and JPEG images can be used for a letterhead.")
    width, height = image.size
    if width * height > MAX_IMAGE_PIXELS:
        raise LetterheadImageInvalidError("The image is too large. Save it at a smaller size and upload it again.")
    return image


def _trimmed(content: bytes, image: Image.Image) -> bytes:
    """The image without fully transparent borders; unchanged when it has none (and always for a JPEG)."""
    try:
        image.load()
    except (OSError, ValueError):
        raise LetterheadImageInvalidError("The image could not be read. Save it again as a PNG or JPEG.")
    if "A" not in image.getbands() and "transparency" not in image.info:
        return content
    box = image.convert("RGBA").getchannel("A").getbbox()
    if box is None:
        raise LetterheadImageInvalidError("The image is fully transparent.")
    if box == (0, 0, *image.size):
        return content
    out = BytesIO()
    image.crop(box).save(out, format="PNG", optimize=True)
    return out.getvalue()


def decode_image(content_base64: str) -> tuple[bytes, str]:
    """The image bytes (trimmed) and type, or LETTERHEAD_IMAGE_INVALID."""
    text = content_base64.split(",", 1)[1] if content_base64.startswith("data:") else content_base64
    try:
        content = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise LetterheadImageInvalidError("The file could not be read. Upload a PNG or JPEG image.")
    if not content:
        raise LetterheadImageInvalidError("The file is empty. Upload a PNG or JPEG image.")
    if len(content) > MAX_IMAGE_BYTES:
        raise LetterheadImageInvalidError("The image is over 2 MB. Save a smaller PNG or JPEG and upload it again.")
    image = _open(content)
    return _trimmed(content, image), _TYPES[image.format]


def _response(row: Optional[OrgLetterhead]) -> LetterheadResponse:
    if row is None:
        return LetterheadResponse(has_header=False, has_footer=False, version=0)
    return LetterheadResponse(
        has_header=row.header_image is not None,
        has_footer=row.footer_image is not None,
        version=row.version,
        updated_at=row.updated_at,
    )


class LetterheadService:
    @staticmethod
    async def get(session: AsyncSession, org_id: uuid.UUID) -> LetterheadResponse:
        return _response(await session.get(OrgLetterhead, org_id))

    @staticmethod
    async def image(session: AsyncSession, org_id: uuid.UUID, part: LetterheadPart) -> tuple[bytes, str, int]:
        """The image's bytes, type and the letterhead version (for caching)."""
        row = await session.get(OrgLetterhead, org_id)
        content = getattr(row, f"{part}_image", None) if row else None
        if row is None or content is None:
            raise LetterheadImageNotFoundError(part)
        return content, getattr(row, f"{part}_mime") or "image/png", row.version

    @staticmethod
    async def set_image(
        session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, part: LetterheadPart, content_base64: str
    ) -> LetterheadResponse:
        content, mime = decode_image(content_base64)
        row = await session.get(OrgLetterhead, org_id)
        if row is None:
            row = OrgLetterhead(organization_id=org_id, version=0)
            session.add(row)
        setattr(row, f"{part}_image", content)
        setattr(row, f"{part}_mime", mime)
        return await LetterheadService._touch(session, row, user_id)

    @staticmethod
    async def clear_image(
        session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, part: LetterheadPart
    ) -> LetterheadResponse:
        row = await session.get(OrgLetterhead, org_id)
        if row is None or getattr(row, f"{part}_image") is None:
            return _response(row)
        setattr(row, f"{part}_image", None)
        setattr(row, f"{part}_mime", None)
        return await LetterheadService._touch(session, row, user_id)

    @staticmethod
    async def _touch(session: AsyncSession, row: OrgLetterhead, user_id: uuid.UUID) -> LetterheadResponse:
        row.version = (row.version or 0) + 1
        row.updated_by = user_id
        row.updated_at = datetime.now(timezone.utc)
        await session.flush()
        return _response(row)

    @staticmethod
    async def images(session: AsyncSession, org_id: uuid.UUID) -> Optional[LetterheadImages]:
        """The images for a PDF, or None when the organization has neither."""
        row = await session.get(OrgLetterhead, org_id)
        if row is None or (row.header_image is None and row.footer_image is None):
            return None

        return LetterheadImages(
            header=_for_pdf(row.header_image, row.header_mime), footer=_for_pdf(row.footer_image, row.footer_mime)
        )


def _for_pdf(content: Optional[bytes], mime: Optional[str]) -> Optional[LetterheadImage]:
    if content is None:
        return None
    try:
        width, height = Image.open(BytesIO(content)).size
    except (UnidentifiedImageError, OSError):
        # Stored before a check existed, or damaged: leave it off rather than fail the PDF.
        return None
    uri = f"data:{mime or 'image/png'};base64,{base64.b64encode(content).decode('ascii')}"
    return LetterheadImage(uri=uri, ratio=height / width if width else 0.0)
