"""Lookup customers in the revenue service for project imports (I5)."""

from dataclasses import dataclass
from typing import Optional
import uuid

from fastapi import status
import httpx

from exceptions import DeliveryServiceError

CLIENTS_BY_CODE_PATH = "/api/revenue/v1/internal/clients/by-code"
RECORD_OWNER_PATH = "/api/revenue/v1/internal/record-owner"


class RevenueUnavailableError(DeliveryServiceError):
    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "REVENUE_UNAVAILABLE",
            "Revenue service is unavailable; could not look up customer codes.",
        )


@dataclass(frozen=True)
class CustomerRef:
    id: uuid.UUID
    code: str
    name: str
    status: str
    external_ref: Optional[str] = None


class RevenueClient:
    def __init__(self, http: Optional[httpx.AsyncClient], internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def clients_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, CustomerRef]:
        """Lower-cased code (and external_ref) -> CustomerRef for matching customers."""
        if not codes:
            return {}
        if self._http is None:
            raise RevenueUnavailableError()
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("code", c) for c in codes)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(CLIENTS_BY_CODE_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise RevenueUnavailableError() from exc
        if response.status_code >= 400:
            raise RevenueUnavailableError()
        try:
            result: dict[str, CustomerRef] = {}
            for c in response.json()["data"]:
                ref = CustomerRef(
                    id=uuid.UUID(c["id"]),
                    code=c["code"],
                    name=c["name"],
                    status=c["status"],
                    external_ref=c.get("external_ref"),
                )
                result[ref.code.lower()] = ref
                if ref.external_ref:
                    result.setdefault(ref.external_ref.lower(), ref)
            return result
        except (ValueError, KeyError, TypeError) as exc:
            raise RevenueUnavailableError() from exc

    async def record_owner(
        self, organization_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID
    ) -> Optional[uuid.UUID]:
        """Owner user id for a revenue record (`lead`, `opportunity`, `client`, `quotation`, `contract`, `deal`)."""
        if self._http is None:
            return None
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                RECORD_OWNER_PATH,
                params={
                    "organization_id": str(organization_id),
                    "subject_type": subject_type,
                    "subject_id": str(subject_id),
                },
                headers=headers,
            )
        except httpx.HTTPError:
            return None
        if response.status_code >= 400:
            return None
        try:
            raw = response.json().get("owner_user_id")
            return uuid.UUID(raw) if raw else None
        except (ValueError, KeyError, TypeError):
            return None
