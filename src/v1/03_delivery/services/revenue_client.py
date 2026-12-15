"""Lookups in the revenue service: customers for project imports (I5), and a contract read as the
caller when a project is linked to it (B1)."""

from dataclasses import dataclass
from typing import Optional
import uuid

from fastapi import status
import httpx

from exceptions import DeliveryServiceError

CLIENTS_BY_CODE_PATH = "/api/revenue/v1/internal/clients/by-code"
RECORD_OWNER_PATH = "/api/revenue/v1/internal/record-owner"
CONTRACT_PATH = "/api/revenue/v1/contracts/{contract_id}"
CONTRACTS_BY_NUMBER_PATH = "/api/revenue/v1/internal/contracts/by-number"


class RevenueUnavailableError(DeliveryServiceError):
    def __init__(self, message: str = "Revenue service is unavailable; could not look up customer codes.") -> None:
        super().__init__(status.HTTP_503_SERVICE_UNAVAILABLE, "REVENUE_UNAVAILABLE", message)


CONTRACT_UNAVAILABLE = "The contract could not be checked just now. Try again in a moment."


@dataclass(frozen=True)
class CustomerRef:
    id: uuid.UUID
    code: str
    name: str
    status: str
    external_ref: Optional[str] = None


@dataclass(frozen=True)
class ContractRef:
    id: uuid.UUID
    contract_no: str
    status: str
    client_id: uuid.UUID
    deal_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None


def _optional_uuid(raw: object) -> Optional[uuid.UUID]:
    return uuid.UUID(str(raw)) if raw else None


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

    async def contracts_by_number(self, organization_id: uuid.UUID, numbers: list[str]) -> dict[str, ContractRef]:
        """Lower-cased contract number -> ContractRef for the organization's contracts (the project import)."""
        if not numbers:
            return {}
        if self._http is None:
            raise RevenueUnavailableError()
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("number", n) for n in numbers)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(CONTRACTS_BY_NUMBER_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise RevenueUnavailableError() from exc
        if response.status_code >= 400:
            raise RevenueUnavailableError()
        try:
            result: dict[str, ContractRef] = {}
            for c in response.json()["data"]:
                ref = ContractRef(
                    id=uuid.UUID(c["id"]),
                    contract_no=c["contract_no"],
                    status=c["status"],
                    client_id=uuid.UUID(c["client_id"]),
                    deal_id=_optional_uuid(c.get("deal_id")),
                    opportunity_id=_optional_uuid(c.get("opportunity_id")),
                )
                result[ref.contract_no.lower()] = ref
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

    async def contract(
        self, authorization: str, organization_id: uuid.UUID, contract_id: uuid.UUID
    ) -> Optional[ContractRef]:
        """
        The contract as the caller may see it, read with their own credentials: None when revenue
        says it doesn't exist or the caller may not read it. Raises when revenue can't answer,
        so nothing is ever linked unchecked.
        """
        if self._http is None:
            raise RevenueUnavailableError(CONTRACT_UNAVAILABLE)
        headers = {"Authorization": authorization, "X-Organization-Id": str(organization_id)}
        try:
            response = await self._http.get(CONTRACT_PATH.format(contract_id=contract_id), headers=headers)
        except httpx.HTTPError as exc:
            raise RevenueUnavailableError(CONTRACT_UNAVAILABLE) from exc
        if response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND):
            return None
        if response.status_code >= 400:
            raise RevenueUnavailableError(CONTRACT_UNAVAILABLE)
        try:
            body = response.json()
            return ContractRef(
                id=uuid.UUID(body["id"]),
                contract_no=body["contract_no"],
                status=body["status"],
                client_id=uuid.UUID(body["client"]["id"]),
                deal_id=_optional_uuid(body.get("deal_id")),
                opportunity_id=_optional_uuid(body.get("opportunity_id")),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise RevenueUnavailableError(CONTRACT_UNAVAILABLE) from exc
