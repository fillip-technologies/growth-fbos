"""Lookup customers in Revenue for the Secrets Vault."""

from dataclasses import dataclass
from typing import Optional
import uuid

import httpx

from exceptions import VaultLookupUnavailableError

CLIENT_REFS_PATH = "/api/revenue/v1/internal/clients/refs"
_REFS_CHUNK_SIZE = 200


@dataclass(frozen=True)
class ClientRef:
    id: uuid.UUID
    code: str
    name: str
    status: str


class RevenueClient:
    def __init__(self, http: Optional[httpx.AsyncClient], internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def client_refs(
        self, organization_id: uuid.UUID, client_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, ClientRef]:
        unique_ids = list(dict.fromkeys(client_ids))
        if not unique_ids:
            return {}
        if self._http is None:
            raise VaultLookupUnavailableError()

        result: dict[uuid.UUID, ClientRef] = {}
        headers = self._headers()
        for start in range(0, len(unique_ids), _REFS_CHUNK_SIZE):
            chunk = unique_ids[start : start + _REFS_CHUNK_SIZE]
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("id", str(client_id)) for client_id in chunk)
            try:
                response = await self._http.get(CLIENT_REFS_PATH, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise VaultLookupUnavailableError() from exc
            if response.status_code >= 400:
                raise VaultLookupUnavailableError()
            try:
                for row in response.json()["data"]:
                    ref = ClientRef(
                        id=uuid.UUID(row["id"]),
                        code=row["code"],
                        name=row["name"],
                        status=row["status"],
                    )
                    result[ref.id] = ref
            except (ValueError, KeyError, TypeError) as exc:
                raise VaultLookupUnavailableError() from exc
        return result

    async def client_ref(
        self, organization_id: uuid.UUID, client_id: uuid.UUID
    ) -> Optional[ClientRef]:
        return (await self.client_refs(organization_id, [client_id])).get(client_id)
