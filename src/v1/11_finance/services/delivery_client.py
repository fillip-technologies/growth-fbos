"""Best-effort project name lookup from Delivery's internal work-unit names endpoint."""

from dataclasses import dataclass
from typing import Optional
import uuid

import httpx

from exceptions import DeliveryUnavailableError, ProjectImportNotFoundError

WORK_UNIT_NAMES_PATH = "/api/delivery/v1/internal/work-units/names"
WORK_UNIT_REFS_PATH = "/api/delivery/v1/internal/work-units/refs"
WORK_UNIT_BY_CODE_PATH = "/api/delivery/v1/internal/work-units/by-code"
PROJECT_IMPORT_RESOLVE_PATH = "/api/delivery/v1/internal/project-imports/{import_id}/resolve"


@dataclass(frozen=True)
class ProjectRef:
    id: uuid.UUID
    name: str
    client_id: Optional[uuid.UUID]
    code: Optional[str] = None


@dataclass(frozen=True)
class ProjectCodeAnswer:
    """What a projects import of the same file makes of one project code (will_be_added | exists | has_errors | unknown)."""

    code: str
    status: str
    row_no: Optional[int] = None
    project_id: Optional[uuid.UUID] = None
    project_code: Optional[str] = None
    project_name: Optional[str] = None
    client_id: Optional[uuid.UUID] = None
    customer_pending: bool = False
    message: Optional[str] = None


@dataclass(frozen=True)
class ProjectImportAnswer:
    import_id: uuid.UUID
    import_status: str  # checking | imported | failed
    # Keyed by the code, lower case, no surrounding spaces.
    codes: dict[str, ProjectCodeAnswer]


class DeliveryClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def work_unit_names(self, organization_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        unique = list(dict.fromkeys(ids))
        if not unique:
            return {}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        names: dict[uuid.UUID, str] = {}
        for start in range(0, len(unique), 200):
            chunk = unique[start : start + 200]
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("id", str(item)) for item in chunk)
            try:
                response = await self._http.get(WORK_UNIT_NAMES_PATH, params=params, headers=headers)
            except httpx.HTTPError:
                continue
            if response.status_code >= 400:
                continue
            for item in response.json().get("data", []):
                if item.get("id") and item.get("name"):
                    names[uuid.UUID(item["id"])] = item["name"]
        return names

    # Unlike the name lookup above, these are checks a change depends on: when Delivery cannot answer,
    # they refuse (DeliveryUnavailableError) rather than let a payment point at an unchecked project.

    async def project_refs(self, organization_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, ProjectRef]:
        unique = list(dict.fromkeys(ids))
        found: dict[uuid.UUID, ProjectRef] = {}
        for start in range(0, len(unique), 200):
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("id", str(item)) for item in unique[start : start + 200])
            for ref in await self._get(WORK_UNIT_REFS_PATH, params):
                found[ref.id] = ref
        return found

    async def projects_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, ProjectRef]:
        """Projects by code, keyed by the code in lower case; codes no project has are missing."""
        unique = list(dict.fromkeys(code.strip().lower() for code in codes if code.strip()))
        found: dict[str, ProjectRef] = {}
        for start in range(0, len(unique), 200):
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("code", item) for item in unique[start : start + 200])
            for ref in await self._get(WORK_UNIT_BY_CODE_PATH, params):
                if ref.code:
                    found[ref.code.lower()] = ref
        return found

    async def project_import(self, organization_id: uuid.UUID, import_id: uuid.UUID, codes: list[str]) -> ProjectImportAnswer:
        """Ask a projects import of the same file what it makes of these project codes; with no codes, only its state.
        ProjectImportNotFoundError for an unknown (or another company's) import; DeliveryUnavailableError when
        Delivery cannot answer, so a code is never taken as "not in the file" then."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        unique = list({c.strip().lower(): c.strip() for c in codes if c.strip()}.values())
        answers: dict[str, ProjectCodeAnswer] = {}
        state: Optional[dict] = None
        for start in range(0, max(len(unique), 1), 200):
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("code", item) for item in unique[start : start + 200])
            try:
                response = await self._http.get(
                    PROJECT_IMPORT_RESOLVE_PATH.format(import_id=import_id), params=params, headers=headers
                )
            except httpx.HTTPError:
                raise DeliveryUnavailableError() from None
            if response.status_code == 404:
                raise ProjectImportNotFoundError()
            if response.status_code >= 400:
                raise DeliveryUnavailableError()
            try:
                state = response.json()
                for item in state["data"]:
                    answers[item["code"].strip().lower()] = ProjectCodeAnswer(
                        code=item["code"],
                        status=item["status"],
                        row_no=item.get("row_no"),
                        project_id=uuid.UUID(item["work_unit_id"]) if item.get("work_unit_id") else None,
                        project_code=item.get("project_code"),
                        project_name=item.get("project_name"),
                        client_id=uuid.UUID(item["client_id"]) if item.get("client_id") else None,
                        customer_pending=bool(item.get("customer_pending")),
                        message=item.get("message"),
                    )
            except (ValueError, KeyError, TypeError, AttributeError):
                raise DeliveryUnavailableError() from None
        return ProjectImportAnswer(import_id=import_id, import_status=state["import_status"], codes=answers)

    async def _get(self, path: str, params: list[tuple[str, str]]) -> list[ProjectRef]:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(path, params=params, headers=headers)
        except httpx.HTTPError:
            raise DeliveryUnavailableError() from None
        if response.status_code >= 400:
            raise DeliveryUnavailableError()
        try:
            return [
                ProjectRef(
                    id=uuid.UUID(item["id"]),
                    name=item.get("name") or "",
                    client_id=uuid.UUID(item["client_id"]) if item.get("client_id") else None,
                    code=item.get("code"),
                )
                for item in response.json().get("data", [])
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise DeliveryUnavailableError() from None
