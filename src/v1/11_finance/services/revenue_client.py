"""
The CRM's (revenue's) internal routes billing reads (Money plan phase 2).

Billing moved here from the CRM, but customers, contracts, offerings and the letterhead stay there:
- a customer missing from Money's copy, or about to be billed (`customer`),
- a contract an invoice is drafted on: its PO and whether it bills from a schedule (`contract`),
- the offerings named on invoice lines: tax category, old GST rate, SAC (`offerings`),
- contracts whose opportunity matches a list search (`contracts_matching`, best effort),
- the letterhead images of proforma PDFs (`letterhead_images`, best effort),
- a customer's email contacts for invoice and statement emails (`contacts`, best effort).

`customer`, `contract` and `offerings` raise CrmUnavailableError when the CRM cannot be reached,
since a document drafted without them would be wrong; the best-effort ones answer empty instead.

The app's client is kept here (`start` in main.py's lifespan, `current()` where billing needs it),
the way `services/org_fiscal.py` keeps identity's. Tests `start` a fake.
"""
import logging
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Optional

import httpx

from exceptions import CrmUnavailableError

logger = logging.getLogger("finance.revenue_client")

API = "/api/revenue/v1/internal"
CUSTOMER_PATH = API + "/clients/{client_id}/billing"
CONTRACT_PATH = API + "/contracts/{contract_id}/billing"
CONTRACTS_MATCHING_PATH = API + "/contracts/matching"
OFFERINGS_PATH = API + "/offerings/billing"
LETTERHEAD_PATH = API + "/letterhead/images"
CONTACTS_PATH = API + "/clients/{client_id}/contacts"


@dataclass(frozen=True)
class ContractFacts:
    """What billing needs of a contract."""

    id: uuid.UUID
    client_id: uuid.UUID
    customer_po_number: Optional[str] = None
    customer_po_date: Optional[date] = None
    # Whether the contract has a billing schedule (its invoices then come from schedule lines).
    has_schedule: bool = False


@dataclass(frozen=True)
class OfferingFacts:
    """What an invoice line takes from the offering it names."""

    id: uuid.UUID
    tax_category_code: Optional[str] = None
    gst_code: Optional[str] = None
    sac_code: Optional[str] = None


def _uuid(value: Any) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def _date(value: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


class RevenueClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def _get(self, path: str, params: Any) -> Optional[httpx.Response]:
        """The response, or None when the CRM cannot be reached or fails (5xx)."""
        try:
            response = await self._http.get(path, params=params, headers=self._headers())
        except httpx.HTTPError as error:
            logger.warning("CRM unreachable for %s: %s", path, error)
            return None
        if response.status_code >= 500:
            logger.warning("CRM answered %s for %s", response.status_code, path)
            return None
        return response

    async def customer(self, organization_id: uuid.UUID, client_id: uuid.UUID) -> Optional[dict]:
        """The CRM's billing view of a customer; None when it has no such customer in the organization."""
        response = await self._get(CUSTOMER_PATH.format(client_id=client_id), {"organization_id": str(organization_id)})
        if response is None:
            raise CrmUnavailableError()
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise CrmUnavailableError()
        return response.json()

    async def contract(self, organization_id: uuid.UUID, contract_id: uuid.UUID) -> Optional[ContractFacts]:
        response = await self._get(CONTRACT_PATH.format(contract_id=contract_id), {"organization_id": str(organization_id)})
        if response is None:
            raise CrmUnavailableError()
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise CrmUnavailableError()
        body = response.json()
        return ContractFacts(
            id=uuid.UUID(body["id"]),
            client_id=uuid.UUID(body["client_id"]),
            customer_po_number=body.get("customer_po_number"),
            customer_po_date=_date(body.get("customer_po_date")),
            has_schedule=bool(body.get("has_schedule")),
        )

    async def offerings(self, organization_id: uuid.UUID, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, OfferingFacts]:
        """The organization's offerings among `ids` (missing ones are left out)."""
        wanted = list(dict.fromkeys(ids))
        if not wanted:
            return {}
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("id", str(item)) for item in wanted)
        response = await self._get(OFFERINGS_PATH, params)
        if response is None or response.status_code >= 400:
            raise CrmUnavailableError()
        found: dict[uuid.UUID, OfferingFacts] = {}
        for item in response.json().get("data", []):
            offering_id = _uuid(item.get("id"))
            if offering_id is not None:
                found[offering_id] = OfferingFacts(
                    id=offering_id,
                    tax_category_code=item.get("tax_category_code"),
                    gst_code=item.get("gst_code"),
                    sac_code=item.get("sac_code"),
                )
        return found

    async def contracts_matching(self, organization_id: uuid.UUID, term: str) -> list[uuid.UUID]:
        """Contracts whose opportunity's name contains `term`; empty when the CRM cannot be reached."""
        response = await self._get(CONTRACTS_MATCHING_PATH, {"organization_id": str(organization_id), "q": term})
        if response is None or response.status_code >= 400:
            return []
        return [found for found in (_uuid(item) for item in response.json().get("data", [])) if found is not None]

    async def letterhead_images(self, organization_id: uuid.UUID) -> Optional[dict]:
        """`{header: {uri, ratio}|null, footer: …}`; None when there are none or the CRM cannot be reached."""
        response = await self._get(LETTERHEAD_PATH, {"organization_id": str(organization_id)})
        if response is None or response.status_code >= 400:
            return None
        return response.json() or None

    async def contacts(self, organization_id: uuid.UUID, client_id: uuid.UUID) -> Optional[list[dict]]:
        """`[{name, email, designation, is_primary}]`, primary first; None when the CRM cannot be reached."""
        response = await self._get(CONTACTS_PATH.format(client_id=client_id), {"organization_id": str(organization_id)})
        if response is None:
            return None
        if response.status_code >= 400:
            return [] if response.status_code == 404 else None
        return [item for item in response.json().get("data", []) if isinstance(item, dict) and item.get("email")]


_current: Optional[RevenueClient] = None


def start(client: Optional[RevenueClient]) -> None:
    global _current
    _current = client


def stop() -> None:
    start(None)


def current() -> Optional[RevenueClient]:
    """The CRM client, or None when none is set up (billing then uses only Money's own records)."""
    return _current
