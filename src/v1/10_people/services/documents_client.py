"""
Files of employee records, fetched from the documents service on the internal token.

People decides who may see a file; the documents service only checks that the file belongs to the
employee record People names, signs a 60-second link to its current version and logs the download
under the person it is for.
"""

import base64
from dataclasses import dataclass
from typing import Optional
import uuid

import httpx

from exceptions import DocumentsUnavailableError
from services.identity_client import relayed_error

EMPLOYEE_SUBJECT = "people.employee"
# HR letters have their own subject, which People's subject-access route does not know: whoever may read an
# employee's documents must not reach their salary and other letters through the documents pages.
LETTER_SUBJECT = "people.letter"
# Education, certificate, and extra document files also use their own subject so People enforces
# hr_only, unit reach, and permission checks instead of the general documents pages.
CREDENTIAL_SUBJECT = "people.credential"
# Verification proof and consent scan files use their own subject, unknown to subject-access, so
# only People's verification routes open them and log each opening.
VERIFICATION_SUBJECT = "people.verification"
SERVICE_STORE_PATH = "/api/documents/v1/internal/service-documents"
SERVICE_DOWNLOAD_PATH = "/api/documents/v1/internal/service-documents/{document_id}/download"
STORE_TIMEOUT_SECONDS = 30.0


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
        return await self._file_link(organization_id, EMPLOYEE_SUBJECT, worker_id, document_id, for_user_id)

    async def letter_file_link(
        self, organization_id: uuid.UUID, letter_id: uuid.UUID, document_id: uuid.UUID, for_user_id: uuid.UUID
    ) -> Optional[FileLink]:
        """A link to a letter's file; None when the store no longer has it there."""
        return await self._file_link(organization_id, LETTER_SUBJECT, letter_id, document_id, for_user_id)

    async def credential_file_link(
        self, organization_id: uuid.UUID, entry_id: uuid.UUID, document_id: uuid.UUID, for_user_id: uuid.UUID
    ) -> Optional[FileLink]:
        """A link to a credential entry's file; None when the store no longer has it there."""
        return await self._file_link(organization_id, CREDENTIAL_SUBJECT, entry_id, document_id, for_user_id)

    async def verification_file_link(
        self, organization_id: uuid.UUID, record_id: uuid.UUID, document_id: uuid.UUID, for_user_id: uuid.UUID
    ) -> Optional[FileLink]:
        """A link to a verification proof or consent scan; None when the store no longer has it there."""
        return await self._file_link(organization_id, VERIFICATION_SUBJECT, record_id, document_id, for_user_id)

    async def store_letter_file(
        self, organization_id: uuid.UUID, letter_id: uuid.UUID, *, file_name: str, mime_type: str, content: bytes, title: str
    ) -> uuid.UUID:
        """Keep a letter's file owned by the organization so only People decides who opens it."""
        return await self._store_service_file(
            organization_id,
            LETTER_SUBJECT,
            letter_id,
            file_name=file_name,
            mime_type=mime_type,
            content=content,
            title=title,
        )

    async def store_credential_file(
        self, organization_id: uuid.UUID, entry_id: uuid.UUID, *, file_name: str, mime_type: str, content: bytes, title: str
    ) -> uuid.UUID:
        """Keep a credential file owned by the organization so only People decides who opens it."""
        return await self._store_service_file(
            organization_id,
            CREDENTIAL_SUBJECT,
            entry_id,
            file_name=file_name,
            mime_type=mime_type,
            content=content,
            title=title,
        )

    async def store_verification_file(
        self, organization_id: uuid.UUID, record_id: uuid.UUID, *, file_name: str, mime_type: str, content: bytes, title: str
    ) -> uuid.UUID:
        """Keep a verification proof or consent scan owned by the organization so only People opens it."""
        return await self._store_service_file(
            organization_id,
            VERIFICATION_SUBJECT,
            record_id,
            file_name=file_name,
            mime_type=mime_type,
            content=content,
            title=title,
        )

    async def _store_service_file(
        self,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        file_name: str,
        mime_type: str,
        content: bytes,
        title: str,
    ) -> uuid.UUID:
        # The documents service lets a file's owner read it permanently, so owner_user_id is the
        # organization's own id (no user matches it): only People decides who opens the file.
        payload = {
            "organization_id": str(organization_id),
            "owner_user_id": str(organization_id),
            "file_name": file_name,
            "mime_type": mime_type,
            "content_base64": base64.b64encode(content).decode("ascii"),
            "category_code": "employee_record",
            "title": title,
            "subject": {"type": subject_type, "id": str(subject_id)},
        }
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.post(
                SERVICE_STORE_PATH, json=payload, headers=headers, timeout=STORE_TIMEOUT_SECONDS
            )
        except httpx.HTTPError as exc:
            raise DocumentsUnavailableError() from exc
        if response.status_code >= 400:
            # Relay coded 4xx rejections (e.g. disallowed file type); keep auth and 5xx failures opaque.
            if 400 <= response.status_code < 500 and response.status_code not in (401, 403):
                relayed = relayed_error(response)
                if relayed is not None:
                    raise relayed
            raise DocumentsUnavailableError()
        return uuid.UUID(response.json()["id"])

    async def _file_link(
        self, organization_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID, document_id: uuid.UUID, for_user_id: uuid.UUID
    ) -> Optional[FileLink]:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params = {
            "organization_id": str(organization_id),
            "subject_type": subject_type,
            "subject_id": str(subject_id),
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
