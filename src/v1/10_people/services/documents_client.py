"""
Files of employee records, fetched from the documents service on the internal token.

People decides who may see a file; the documents service only checks that the file belongs to the
employee record People names, signs a 60-second link to its current version and logs the download
under the person it is for.
"""

from dataclasses import dataclass
from typing import Optional
import uuid

import httpx

from exceptions import DocumentsUnavailableError

EMPLOYEE_SUBJECT = "people.employee"
SERVICE_DOWNLOAD_PATH = "/api/documents/v1/internal/service-documents/{document_id}/download"


@dataclass(frozen=True)
class FileLink:
    url: str
    expires_at: str
    file_name: str


class DocumentsClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    async def employee_file_link(
        self,
        organization_id: uuid.UUID,
        worker_id: uuid.UUID,
        document_id: uuid.UUID,
        for_user_id: uuid.UUID,
    ) -> Optional[FileLink]:
        """A link to one file of an employee record; None when the store no longer has it there."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params = {
            "organization_id": str(organization_id),
            "subject_type": EMPLOYEE_SUBJECT,
            "subject_id": str(worker_id),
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
        body = response.json()
        return FileLink(url=body["url"], expires_at=body["expires_at"], file_name=body["file_name"])
