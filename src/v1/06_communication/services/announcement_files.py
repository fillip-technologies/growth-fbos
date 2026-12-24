"""Content-based validation for announcement attachments (PDF and common images, max 10 MB)."""

import base64
import binascii
import hashlib
import re

from exceptions import AnnouncementFileInvalidError

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILES_PER_ANNOUNCEMENT = 10

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def detect_mime(content: bytes) -> str | None:
    """Sniff PDF or image type from file magic bytes; never trusts client-supplied MIME or extension."""
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def clean_file_name(raw: str) -> str:
    base = raw.replace("\\", "/").split("/")[-1]
    cleaned = _CONTROL_CHARS.sub("", base).strip()
    if not cleaned:
        raise AnnouncementFileInvalidError("File name is required.")
    return cleaned[:255]


def decode_and_validate(content_base64: str) -> tuple[bytes, str, str]:
    """Return `(bytes, detected_mime, sha256_hex)` or raise `AnnouncementFileInvalidError`."""
    encoded = content_base64.split(",", 1)[1] if content_base64.startswith("data:") else content_base64
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AnnouncementFileInvalidError("The file could not be read. Upload a PDF or image.") from exc
    if not content:
        raise AnnouncementFileInvalidError("The file is empty. Upload a PDF or image.")
    if len(content) > MAX_FILE_BYTES:
        raise AnnouncementFileInvalidError("Files may be at most 10 MB.")
    mime_type = detect_mime(content)
    if mime_type is None:
        raise AnnouncementFileInvalidError("Only PDF, PNG, JPEG, GIF, and WebP files are allowed.")
    return content, mime_type, hashlib.sha256(content).hexdigest()
