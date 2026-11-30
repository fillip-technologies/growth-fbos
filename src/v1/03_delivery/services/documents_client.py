"""
The documents service, for a workflow stage's required documents (B6): which documents are
attached to a task, of what category, and since when (its /internal/subject-documents).

The client is set up once with the service (main.py) and read where a stage is left
(`current()`); when it isn't set up, or the service can't answer, the stage can't be left: a
required document is never passed unchecked.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Protocol
import uuid

import httpx

from exceptions import DocumentsUnavailableError

SUBJECT_DOCUMENTS_PATH = "/api/documents/v1/internal/subject-documents"


@dataclass(frozen=True)
class AttachedDocument:
    document_id: uuid.UUID
    category_code: str
    linked_at: datetime


class DocumentsSource(Protocol):
    async def subject_documents(
        self, organization_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID, linked_since: Optional[datetime]
    ) -> list[AttachedDocument]: ...


class DocumentsClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def subject_documents(
        self, organization_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID, linked_since: Optional[datetime]
    ) -> list[AttachedDocument]:
        params = {"organization_id": str(organization_id), "subject_type": subject_type, "subject_id": str(subject_id)}
        if linked_since is not None:
            params["linked_since"] = linked_since.isoformat()
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(SUBJECT_DOCUMENTS_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise DocumentsUnavailableError() from exc
        if response.status_code >= 400:
            raise DocumentsUnavailableError()
        try:
            return [
                AttachedDocument(
                    document_id=uuid.UUID(d["document_id"]),
                    category_code=d["category_code"],
                    linked_at=datetime.fromisoformat(d["linked_at"]),
                )
                for d in response.json()["data"]
            ]
        except (ValueError, KeyError, TypeError) as exc:
            raise DocumentsUnavailableError() from exc


_configured: dict[str, Optional[DocumentsSource]] = {"client": None}


def configure(client: Optional[DocumentsSource]) -> None:
    _configured["client"] = client


def current() -> Optional[DocumentsSource]:
    return _configured["client"]
