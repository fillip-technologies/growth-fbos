"""
Stores generated meeting minutes PDFs in the Documents service via `/internal/service-documents`.
"""

import base64
from typing import Optional
import uuid

import httpx

from exceptions import UpstreamServiceUnavailableError
from services.identity_client import relayed_error

SERVICE_DOCUMENTS_PATH = "/api/documents/v1/internal/service-documents"


class DocumentsClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    async def store_service_document(
        self,
        *,
        organization_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        file_name: str,
        content: bytes,
        title: str,
        subject_type: str,
        subject_id: uuid.UUID,
        category_code: str = "report",
        mime_type: str = "application/pdf",
        document_id: Optional[uuid.UUID] = None,
        change_note: Optional[str] = None,
    ) -> uuid.UUID:
        payload = {
            "organization_id": str(organization_id),
            "owner_user_id": str(owner_user_id),
            "file_name": file_name,
            "mime_type": mime_type,
            "content_base64": base64.b64encode(content).decode("ascii"),
            "category_code": category_code,
            "title": title,
            "subject": {"type": subject_type, "id": str(subject_id)},
            "document_id": str(document_id) if document_id else None,
            "change_note": change_note,
        }
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.post(SERVICE_DOCUMENTS_PATH, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamServiceUnavailableError("documents") from exc

        if response.status_code >= 400:
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or UpstreamServiceUnavailableError("documents")

        body = response.json()
        return uuid.UUID(body["id"])
