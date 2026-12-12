"""Lookup projects (work units) and user memberships in Delivery for the Secrets Vault."""

from dataclasses import dataclass
from typing import Optional
import uuid

import httpx

from exceptions import VaultLookupUnavailableError

WORK_UNIT_REFS_PATH = "/api/delivery/v1/internal/work-units/refs"
WORK_UNIT_MEMBERSHIPS_PATH = "/api/delivery/v1/internal/work-unit-memberships"
_REFS_CHUNK_SIZE = 200


@dataclass(frozen=True)
class WorkUnitRef:
    id: uuid.UUID
    name: str
    client_id: Optional[uuid.UUID] = None


class DeliveryClient:
    def __init__(self, http: Optional[httpx.AsyncClient], internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def work_unit_refs(
        self, organization_id: uuid.UUID, work_unit_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, WorkUnitRef]:
        unique_ids = list(dict.fromkeys(work_unit_ids))
        if not unique_ids:
            return {}
        if self._http is None:
            raise VaultLookupUnavailableError()

        result: dict[uuid.UUID, WorkUnitRef] = {}
        headers = self._headers()
        for start in range(0, len(unique_ids), _REFS_CHUNK_SIZE):
            chunk = unique_ids[start : start + _REFS_CHUNK_SIZE]
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("id", str(wu_id)) for wu_id in chunk)
            try:
                response = await self._http.get(WORK_UNIT_REFS_PATH, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise VaultLookupUnavailableError() from exc
            if response.status_code >= 400:
                raise VaultLookupUnavailableError()
            try:
                for row in response.json()["data"]:
                    ref = WorkUnitRef(
                        id=uuid.UUID(row["id"]),
                        name=row["name"],
                        client_id=uuid.UUID(row["client_id"]) if row.get("client_id") else None,
                    )
                    result[ref.id] = ref
            except (ValueError, KeyError, TypeError) as exc:
                raise VaultLookupUnavailableError() from exc
        return result

    async def work_unit_ref(
        self, organization_id: uuid.UUID, work_unit_id: uuid.UUID
    ) -> Optional[WorkUnitRef]:
        return (await self.work_unit_refs(organization_id, [work_unit_id])).get(work_unit_id)

    async def work_unit_memberships(
        self, organization_id: uuid.UUID, user_id: uuid.UUID
    ) -> frozenset[uuid.UUID]:
        if self._http is None:
            raise VaultLookupUnavailableError()
        try:
            response = await self._http.get(
                WORK_UNIT_MEMBERSHIPS_PATH,
                params={"organization_id": str(organization_id), "user_id": str(user_id)},
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise VaultLookupUnavailableError() from exc
        if response.status_code >= 400:
            raise VaultLookupUnavailableError()
        try:
            return frozenset(uuid.UUID(wu_id) for wu_id in response.json()["data"])
        except (ValueError, KeyError, TypeError) as exc:
            raise VaultLookupUnavailableError() from exc
