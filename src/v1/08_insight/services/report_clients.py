"""
Internal HTTP clients used by Insight's report worker to read rows from source domains and
upload finished CSV exports to document storage via `/internal/service-documents`.
"""

import base64
from dataclasses import dataclass
from typing import Any, Optional
import uuid

import httpx


SOURCE_PATHS: dict[str, str] = {
    "sales": "/api/revenue/v1/internal/report-rows/sales",
    "tasks": "/api/delivery/v1/internal/report-rows/tasks",
    "leave": "/api/people/v1/internal/report-rows/leave",
    "expenses": "/api/finance/v1/internal/report-rows/expenses",
}
SERVICE_DOCUMENTS_PATH = "/api/documents/v1/internal/service-documents"


class ReportSourceFetchError(Exception):
    """Plain-language failure fetching rows from an owning source."""

    def __init__(self, user_message: str, *, status_code: int = 502) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.status_code = status_code


class ReportStorageError(Exception):
    """Plain-language failure uploading the finished report CSV."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


@dataclass
class ReportClients:
    documents_http: httpx.AsyncClient
    source_clients: dict[str, httpx.AsyncClient]
    internal_token: str = ""

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self.internal_token} if self.internal_token else {}

    async def fetch_source_page(
        self,
        source_key: str,
        organization_id: uuid.UUID,
        user_id: uuid.UUID,
        filters: dict[str, Any],
        *,
        after: Optional[str],
        limit: int,
    ) -> tuple[list[dict[str, Any]], Optional[str]]:
        http = self.source_clients.get(source_key)
        path = SOURCE_PATHS.get(source_key)
        if http is None or path is None:
            raise ReportSourceFetchError("This report data source is not available.")

        params: dict[str, Any] = {
            "organization_id": str(organization_id),
            "user_id": str(user_id),
            "limit": limit,
        }
        if after is not None:
            params["after"] = after
        for k, v in filters.items():
            if v is not None and v != "":
                params[k] = v

        try:
            response = await http.get(path, params=params, headers=self._headers())
        except httpx.HTTPError as exc:
            raise ReportSourceFetchError("Report data could not be loaded right now. Try again.", status_code=503) from exc

        if response.status_code == 403:
            raise ReportSourceFetchError("You do not have permission to view this report's data.", status_code=403)
        if response.status_code in (400, 422):
            raise ReportSourceFetchError("The report filters are invalid.", status_code=response.status_code)
        if response.status_code >= 400:
            raise ReportSourceFetchError("Report data could not be loaded right now. Try again.", status_code=503)

        try:
            body = response.json()
            rows = body["rows"]
            next_after = body.get("next_after")
            if not isinstance(rows, list):
                raise ValueError("rows is not a list")
            return rows, next_after
        except (ValueError, KeyError, TypeError) as exc:
            raise ReportSourceFetchError("Report data could not be loaded right now. Try again.", status_code=502) from exc

    async def upload_report_csv(
        self,
        *,
        organization_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        run_id: uuid.UUID,
        file_name: str,
        title: str,
        csv_bytes: bytes,
    ) -> uuid.UUID:
        payload = {
            "organization_id": str(organization_id),
            "owner_user_id": str(owner_user_id),
            "file_name": file_name[:255],
            "mime_type": "text/csv",
            "content_base64": base64.b64encode(csv_bytes).decode("ascii"),
            "category_code": "report",
            "title": title[:500] if title else None,
            "subject": {"type": "insight.report_run", "id": str(run_id)},
            "link_role": "report_output",
        }
        try:
            response = await self.documents_http.post(
                SERVICE_DOCUMENTS_PATH,
                json=payload,
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise ReportStorageError("The generated file could not be saved right now. Try again.") from exc

        if response.status_code == 413:
            raise ReportStorageError("The generated file exceeded the maximum allowed size. Narrow the filters and try again.")
        if response.status_code >= 400:
            raise ReportStorageError("The generated file could not be saved right now. Try again.")

        try:
            return uuid.UUID(response.json()["id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ReportStorageError("The generated file could not be saved right now. Try again.") from exc
