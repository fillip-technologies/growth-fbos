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
AMC_COVERAGE_PATH = "/api/revenue/v1/internal/amcs/{amc_id}/coverage"
AMC_USAGE_PATH = "/api/revenue/v1/internal/amcs/{amc_id}/usage"
CLIENT_IMPORT_RESOLVE_PATH = "/api/revenue/v1/internal/client-imports/{import_id}/resolve"
RESOLVE_BATCH_SIZE = 200


class RevenueUnavailableError(DeliveryServiceError):
    def __init__(self, message: str = "Revenue service is unavailable; could not look up customer codes.") -> None:
        super().__init__(status.HTTP_503_SERVICE_UNAVAILABLE, "REVENUE_UNAVAILABLE", message)


class CustomerImportNotFoundError(DeliveryServiceError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_404_NOT_FOUND, "CUSTOMER_IMPORT_NOT_FOUND",
            f"Customer import '{import_id}' was not found. Start the customers of the file first.",
        )


CUSTOMER_IMPORT_UNAVAILABLE = "The customers of this file could not be checked just now. Try again in a moment."
CONTRACT_UNAVAILABLE = "The contract could not be checked just now. Try again in a moment."
AMC_UNAVAILABLE = "The AMC could not be checked just now. Try again in a moment."


@dataclass(frozen=True)
class CustomerRef:
    id: uuid.UUID
    code: str
    name: str
    status: str
    external_ref: Optional[str] = None


@dataclass(frozen=True)
class CustomerCodeAnswer:
    """What a customer import of the same file makes of one customer code (will_be_added | exists | has_errors | unknown)."""

    code: str
    status: str
    row_no: Optional[int] = None
    client_id: Optional[uuid.UUID] = None
    client_code: Optional[str] = None
    client_name: Optional[str] = None
    message: Optional[str] = None


@dataclass(frozen=True)
class CustomerImportAnswer:
    import_id: uuid.UUID
    import_status: str  # checking | imported | failed
    total_rows: int
    checked_rows: int
    # Keyed by the code, lower case, no surrounding spaces.
    codes: dict[str, CustomerCodeAnswer]


@dataclass(frozen=True)
class ContractRef:
    id: uuid.UUID
    contract_no: str
    status: str
    client_id: uuid.UUID
    deal_id: Optional[uuid.UUID] = None
    opportunity_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class AmcServiceLevelRef:
    response_hours: int
    resolution_hours: int
    on_site: bool = False


@dataclass(frozen=True)
class AmcCoverageRef:
    amc_id: uuid.UUID
    amc_no: Optional[str]
    client_id: Optional[uuid.UUID]
    kind: Optional[str]
    covered: bool
    over_limit: bool
    reason: Optional[str] = None
    service_level: Optional[AmcServiceLevelRef] = None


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

    async def customer_import(
        self, organization_id: uuid.UUID, import_id: uuid.UUID, codes: list[str]
    ) -> CustomerImportAnswer:
        """Ask a customer import (Revenue) what it makes of these customer codes; with no codes, only its state.
        Raises CustomerImportNotFoundError for an unknown (or another company's) import, RevenueUnavailableError when
        Revenue cannot answer: a code is never taken as "not in the file" then."""
        if self._http is None:
            raise RevenueUnavailableError(CUSTOMER_IMPORT_UNAVAILABLE)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        unique = list({c.strip().lower(): c.strip() for c in codes if c.strip()}.values())
        answers: dict[str, CustomerCodeAnswer] = {}
        state: Optional[dict] = None
        for start in range(0, max(len(unique), 1), RESOLVE_BATCH_SIZE):
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("code", c) for c in unique[start : start + RESOLVE_BATCH_SIZE])
            try:
                response = await self._http.get(
                    CLIENT_IMPORT_RESOLVE_PATH.format(import_id=import_id), params=params, headers=headers
                )
            except httpx.HTTPError as exc:
                raise RevenueUnavailableError(CUSTOMER_IMPORT_UNAVAILABLE) from exc
            if response.status_code == status.HTTP_404_NOT_FOUND:
                raise CustomerImportNotFoundError(import_id)
            if response.status_code >= 400:
                raise RevenueUnavailableError(CUSTOMER_IMPORT_UNAVAILABLE)
            try:
                state = response.json()
                for item in state["data"]:
                    answers[item["code"].strip().lower()] = CustomerCodeAnswer(
                        code=item["code"], status=item["status"], row_no=item.get("row_no"),
                        client_id=_optional_uuid(item.get("client_id")), client_code=item.get("client_code"),
                        client_name=item.get("client_name"), message=item.get("message"),
                    )
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise RevenueUnavailableError(CUSTOMER_IMPORT_UNAVAILABLE) from exc
        try:
            return CustomerImportAnswer(
                import_id=import_id, import_status=state["import_status"], total_rows=int(state["total_rows"]),
                checked_rows=int(state["checked_rows"]), codes=answers,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RevenueUnavailableError(CUSTOMER_IMPORT_UNAVAILABLE) from exc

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

    async def amc_coverage(
        self,
        organization_id: uuid.UUID,
        amc_id: uuid.UUID,
        *,
        priority: Optional[str] = None,
        counted_by: str = "tickets",
    ) -> Optional[AmcCoverageRef]:
        """Check whether an AMC covers a ticket of this priority, and which SLA / usage kind applies."""
        if self._http is None:
            raise RevenueUnavailableError(AMC_UNAVAILABLE)
        params: dict[str, str] = {"organization_id": str(organization_id), "counted_by": counted_by}
        if priority:
            params["priority"] = priority
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                AMC_COVERAGE_PATH.format(amc_id=amc_id),
                params=params,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise RevenueUnavailableError(AMC_UNAVAILABLE) from exc
        if response.status_code == status.HTTP_404_NOT_FOUND:
            return None
        if response.status_code >= 400:
            raise RevenueUnavailableError(AMC_UNAVAILABLE)
        try:
            body = response.json()
            sl_raw = body.get("service_level")
            sl = (
                AmcServiceLevelRef(
                    response_hours=int(sl_raw["response_hours"]),
                    resolution_hours=int(sl_raw["resolution_hours"]),
                    on_site=bool(sl_raw.get("on_site", False)),
                )
                if isinstance(sl_raw, dict)
                else None
            )
            return AmcCoverageRef(
                amc_id=amc_id,
                amc_no=body.get("amc_no"),
                client_id=_optional_uuid(body.get("client_id")),
                kind=body.get("kind"),
                covered=bool(body["covered"]),
                over_limit=bool(body.get("over_limit", False)),
                reason=body.get("reason"),
                service_level=sl,
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise RevenueUnavailableError(AMC_UNAVAILABLE) from exc

    async def record_amc_usage(
        self,
        organization_id: uuid.UUID,
        amc_id: uuid.UUID,
        *,
        kind: str,
        source_id: uuid.UUID,
        used_on: str,
        quantity: float = 1.0,
        source: str = "ticket",
    ) -> None:
        """Record AMC usage idempotently in revenue when a covered ticket is resolved."""
        if self._http is None:
            raise RevenueUnavailableError(AMC_UNAVAILABLE)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        payload = {
            "organization_id": str(organization_id),
            "kind": kind,
            "quantity": quantity,
            "source": source,
            "source_id": str(source_id),
            "used_on": used_on,
        }
        try:
            response = await self._http.post(
                AMC_USAGE_PATH.format(amc_id=amc_id),
                json=payload,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise RevenueUnavailableError(AMC_UNAVAILABLE) from exc
        if response.status_code >= 400:
            raise RevenueUnavailableError(AMC_UNAVAILABLE)
