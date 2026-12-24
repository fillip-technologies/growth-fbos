"""Shared validation and normalization for uploaded PDF, PNG, and JPEG base64 files."""

import base64
import binascii
from pathlib import PurePosixPath
import re

from exceptions import ValidationFailedError

MAX_SCAN_BYTES = 10 * 1024 * 1024
PDF_MEDIA_TYPE = "application/pdf"


def detect_scan_type(content: bytes, field: str) -> tuple[str, str]:
    """Detect supported file type from magic bytes; never trust the filename or caller MIME type."""
    if content.startswith(b"%PDF-"):
        return PDF_MEDIA_TYPE, ".pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    raise ValidationFailedError(field, "File must be a PDF, PNG or JPEG")


def safe_filename(raw_name: str, ext: str, *, default_stem: str = "file") -> str:
    stem = PurePosixPath(raw_name.replace("\\", "/")).stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or default_stem
    return f"{cleaned[:120]}{ext}"


def decode_scan(
    file_name: str,
    content_base64: str,
    field: str,
    *,
    default_stem: str = "file",
) -> tuple[bytes, str, str]:
    """Decode base64, enforce size and content-based type checks, and return (bytes, mime_type, safe_name)."""
    try:
        content = base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValidationFailedError(field, "Invalid base64 file content") from exc
    if not content:
        raise ValidationFailedError(field, "File must not be empty")
    if len(content) > MAX_SCAN_BYTES:
        raise ValidationFailedError(field, "File must be 10 MB or smaller")
    mime_type, ext = detect_scan_type(content, field)
    return content, mime_type, safe_filename(file_name, ext, default_stem=default_stem)
