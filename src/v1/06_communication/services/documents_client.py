"""
Announcement attachments stored in the documents service on the internal token.

Communication decides who may see or attach to an announcement; Documents stores bytes under
subject_type `communication.announcement` and signs 60-second download links.
"""

import base64
import uuid
from dataclasses import dataclass
from typing import Optional

import httpx

from exceptions import DocumentsUnavailableError
from services.identity_client import _relayed_error

ANNOUNCEMENT_SUBJECT = "communication.announcement"
ANNOUNCEMENT_CATEGORY_CODE = "attachment"
SERVICE_STORE_PATH = "/api/documents/v1/internal/service-documents"
SERVICE_DOWNLOAD_PATH = "/api/documents/v1/internal/service-documents/{document_id}/download"
# File rejections from Documents that belong to the uploaded file itself rather than an outage.
_RELAYED_FILE_ERROR_CODES = frozenset({"FILE_TOO_LARGE", "MIME_TYPE_NOT_ALLOWED"})


@dataclass(frozen=True)
class StoredDocument:
    document_id: uuid.UUID
    file_name: str
    mime_type: str
    size_bytes: int


@dataclass(frozen=True)
class FileLink:
    url: str
    expires_at: str
    file_name: str


class DocumentsClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    async def store_file(
        self,
        organization_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        announcement_id: uuid.UUID,
        file_name: str,
        mime_type: str,
        content: bytes,
    ) -> StoredDocument:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        payload = {
            "organization_id": str(organization_id),
            "owner_user_id": str(owner_user_id),
            "file_name": file_name,
            "mime_type": mime_type,
            "content_base64": base64.b64encode(content).decode("ascii"),
            "category_code": ANNOUNCEMENT_CATEGORY_CODE,
            "title": file_name,
            "subject": {"type": ANNOUNCEMENT_SUBJECT, "id": str(announcement_id)},
            "link_role": "attachment",
        }
        try:
            response = await self._http.post(SERVICE_STORE_PATH, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise DocumentsUnavailableError() from exc
        if response.status_code >= 400:
            if response.status_code < 500:
                relayed = _relayed_error(response)
                if relayed is not None and relayed.code in _RELAYED_FILE_ERROR_CODES:
                    raise relayed
            raise DocumentsUnavailableError()
        try:
            body = response.json()
            return StoredDocument(
                document_id=uuid.UUID(body["id"]),
                file_name=file_name,
                mime_type=mime_type,
                size_bytes=len(content),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise DocumentsUnavailableError() from exc

    async def file_link(
        self,
        organization_id: uuid.UUID,
        announcement_id: uuid.UUID,
        document_id: uuid.UUID,
        for_user_id: uuid.UUID,
    ) -> Optional[FileLink]:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params = {
            "organization_id": str(organization_id),
            "subject_type": ANNOUNCEMENT_SUBJECT,
            "subject_id": str(announcement_id),
            "user_id": str(for_user_id),
        }
        try:
            response = await self._http.get(
                SERVICE_DOWNLOAD_PATH.format(document_id=document_id), headers=headers, params=params
            )
        except httpx.HTTPError as exc:
            raise DocumentsUnavailableError() from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise DocumentsUnavailableError()
        try:
            body = response.json()
            return FileLink(url=body["url"], expires_at=body["expires_at"], file_name=body["file_name"])
        except (ValueError, KeyError, TypeError) as exc:
            raise DocumentsUnavailableError() from exc
