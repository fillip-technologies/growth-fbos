"""Best-effort project name lookup from Delivery's internal work-unit names endpoint."""

import uuid

import httpx

WORK_UNIT_NAMES_PATH = "/api/delivery/v1/internal/work-units/names"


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
