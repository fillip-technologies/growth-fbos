"""
Calls to Money (the finance service), which keeps billing since phase 2 of the Money plan:
- customer copies (`sync_customer`, `delete_customer`; sent by the outbox, see services/customer_sync.py);
- tax for quotations (`calculate_tax`), the tax setup (`snapshot`) and registrations (`registrations`);
- the invoice of a billing schedule line (`draft_plan_invoice`, one per line) and a contract's
  invoices (`contract_invoices`);
- what the business summary breaks down (`revenue_lines`, `receivables`).

Money's own rejections (no tax registration, an unknown tax category...) are passed on with their
status and code; when Money cannot be reached, FinanceServiceUnavailableError (503).

The app's client is kept here (`start` in main.py's lifespan, `current()` where it is needed), the
way services/org_fiscal.py keeps identity's. Tests `start` a fake.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import logging
from typing import Any, Iterable, Optional
import uuid

import httpx

from exceptions import FinanceServiceUnavailableError
from finance.tax.result import TaxResult, result_from_json
from finance.tax.snapshot import ConfigSnapshot
from services.identity_client import relayed_error
from services.import_status import ImportFacts, facts_from

logger = logging.getLogger("revenue.finance_client")

# A read only: parts of the file may already be saved, so it never says "nothing was saved".
IMPORT_STATUS_UNAVAILABLE = "The payments and costs of this file could not be checked just now. Try again in a moment."

API = "/api/finance/v1/internal"
CUSTOMERS_PATH = API + "/customers"
TAX_CALCULATIONS_PATH = API + "/tax/calculations"
TAX_SNAPSHOT_PATH = API + "/tax/snapshot"
TAX_REGISTRATIONS_PATH = API + "/tax-registrations"
INVOICES_PATH = API + "/invoices"
REVENUE_LINES_PATH = API + "/revenue-lines"
JOURNEY_BILLING_PATH = API + "/journey-billing"
SEARCH_HITS_PATH = API + "/search-hits"
RECEIVABLES_PATH = API + "/receivables"
IMPORT_STATUS_PATHS = {"payments": API + "/payment-imports/status", "costs": API + "/expense-imports/status"}


@dataclass(frozen=True)
class TaxAnswer:
    registration_id: uuid.UUID
    result: TaxResult


@dataclass(frozen=True)
class InvoiceFacts:
    """What the CRM reads of a contract's invoices (contract months, "is it billed")."""

    id: uuid.UUID
    invoice_no: Optional[str]
    doc_type: str
    status: str
    client_id: uuid.UUID
    contract_id: Optional[uuid.UUID]
    original_invoice_id: Optional[uuid.UUID]
    schedule_line_id: Optional[uuid.UUID]
    service_period_start: Optional[date]
    issue_date: Optional[date]
    created_on: Optional[date]
    currency: str
    taxable_total: Decimal
    grand_total: Decimal
    amount_settled: Decimal
    balance_due: Decimal


@dataclass(frozen=True)
class JourneyPayment:
    """A payment as far as it went to a sale's invoices (cash plus TDS withheld)."""

    id: uuid.UUID
    receipt_no: str
    method: str
    status: str
    currency: str
    received_on: Optional[date]
    applied: Decimal


@dataclass(frozen=True)
class JourneyBilling:
    invoices: list[InvoiceFacts]
    payments: list[JourneyPayment]


@dataclass(frozen=True)
class SearchHit:
    type: str
    id: uuid.UUID
    title: Optional[str]
    subtitle: Optional[str]
    status: str
    amount: Optional[Decimal]
    currency: str


def _uuid(value: Any) -> Optional[uuid.UUID]:
    return uuid.UUID(str(value)) if value else None


def _date(value: Any) -> Optional[date]:
    return date.fromisoformat(str(value)) if value else None


def invoice_facts(body: dict) -> InvoiceFacts:
    return InvoiceFacts(
        id=uuid.UUID(body["id"]), invoice_no=body.get("invoice_no"), doc_type=body["doc_type"], status=body["status"],
        client_id=uuid.UUID(body["client_id"]), contract_id=_uuid(body.get("contract_id")), original_invoice_id=_uuid(body.get("original_invoice_id")),
        schedule_line_id=_uuid(body.get("schedule_line_id")), service_period_start=_date(body.get("service_period_start")),
        issue_date=_date(body.get("issue_date")), created_on=_date(body.get("created_on")), currency=body["currency"],
        taxable_total=Decimal(str(body["taxable_total"])), grand_total=Decimal(str(body.get("grand_total") or 0)),
        amount_settled=Decimal(str(body.get("amount_settled") or 0)), balance_due=Decimal(str(body.get("balance_due") or 0)),
    )


class FinanceClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    async def _send(self, method: str, path: str, *, params: Any = None, json: Any = None) -> httpx.Response:
        try:
            response = await self._http.request(method, path, params=params, json=json, headers=self._headers())
        except httpx.HTTPError as error:
            logger.warning("Money unreachable for %s %s: %s", method, path, error)
            raise FinanceServiceUnavailableError() from error
        if response.status_code >= 500:
            logger.warning("Money answered %s for %s %s", response.status_code, method, path)
            raise FinanceServiceUnavailableError()
        if response.status_code >= 400:
            relayed = relayed_error(response)
            if relayed is not None:
                raise relayed
            logger.warning("Money refused %s %s with %s", method, path, response.status_code)
            raise FinanceServiceUnavailableError()
        return response

    async def sync_customer(self, body: dict) -> None:
        await self._send("POST", CUSTOMERS_PATH, json=body)

    async def sync_contract_term(self, body: dict) -> dict:
        return (await self._send("POST", "/api/finance/v1/internal/subscriptions/contract-terms", json=body)).json()

    async def delete_contract_term(self, organization_id: uuid.UUID, term_id: uuid.UUID) -> None:
        await self._send(
            "DELETE",
            f"/api/finance/v1/internal/subscriptions/contract-terms/{term_id}",
            params={"organization_id": str(organization_id)},
        )

    async def customer_versions(self, organization_id: uuid.UUID) -> dict[str, int]:
        """Money's copied customer id -> source_version for this organization."""
        body = (await self._send("GET", f"{CUSTOMERS_PATH}/versions", params={"organization_id": str(organization_id)})).json()
        return {str(k): int(v) for k, v in (body.get("versions") or {}).items()}

    async def delete_customer(self, organization_id: uuid.UUID, customer_id: uuid.UUID) -> None:
        await self._send("DELETE", f"{CUSTOMERS_PATH}/{customer_id}", params={"organization_id": str(organization_id)})

    async def customer_record_counts(self, organization_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
        """The customer's invoices, payments, collection cases and TDS receivables, by kind."""
        return (await self._send(
            "GET", f"{CUSTOMERS_PATH}/{customer_id}/record-counts", params={"organization_id": str(organization_id)}
        )).json()

    async def calculate_tax(self, body: dict) -> TaxAnswer:
        answer = (await self._send("POST", TAX_CALCULATIONS_PATH, json=body)).json()
        return TaxAnswer(uuid.UUID(answer["registration_id"]), result_from_json(answer["result"]))

    async def snapshot(self, organization_id: uuid.UUID, on: date) -> ConfigSnapshot:
        body = (await self._send(
            "GET", TAX_SNAPSHOT_PATH, params={"organization_id": str(organization_id), "on": on.isoformat()}
        )).json()
        rows = (
            (entry["kind"], entry["code"], date.fromisoformat(entry["effective_from"]), _date(entry.get("effective_to")), entry["data"])
            for entry in body["entries"]
        )
        return ConfigSnapshot.from_raw(on, int(body["revision"]), rows)

    async def registrations(self, organization_id: uuid.UUID) -> list[dict]:
        return (await self._send("GET", TAX_REGISTRATIONS_PATH, params={"organization_id": str(organization_id)})).json()

    async def draft_plan_invoice(self, body: dict) -> dict:
        """The schedule line's draft invoice (Money's invoice body); the same line again answers the same draft."""
        return (await self._send("POST", INVOICES_PATH, json=body)).json()

    async def contract_invoices(self, organization_id: uuid.UUID, contract_ids: Iterable[uuid.UUID]) -> list[InvoiceFacts]:
        """Every invoice made on the contracts, and every credit or debit note of them."""
        wanted = list(dict.fromkeys(contract_ids))
        if not wanted:
            return []
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("contract_id", str(item)) for item in wanted)
        return [invoice_facts(row) for row in (await self._send("GET", INVOICES_PATH, params=params)).json()["data"]]

    async def journey_billing(
        self, organization_id: uuid.UUID, contract_ids: Iterable[uuid.UUID], invoice_id: Optional[uuid.UUID],
    ) -> JourneyBilling:
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("contract_id", str(item)) for item in dict.fromkeys(contract_ids))
        if invoice_id is not None:
            params.append(("invoice_id", str(invoice_id)))
        body = (await self._send("GET", JOURNEY_BILLING_PATH, params=params)).json()
        return JourneyBilling(
            invoices=[invoice_facts(row) for row in body["invoices"]],
            payments=[
                JourneyPayment(
                    id=uuid.UUID(row["id"]), receipt_no=row["receipt_no"], method=row["method"], status=row["status"],
                    currency=row["currency"], received_on=_date(row.get("received_on")), applied=Decimal(str(row["applied"])),
                )
                for row in body["payments"]
            ],
        )

    async def search_hits(self, organization_id: uuid.UUID, q: str, kinds: Iterable[str], limit: int) -> list[SearchHit]:
        params: list[tuple[str, str]] = [("organization_id", str(organization_id)), ("q", q), ("limit", str(limit))]
        params.extend(("kind", kind) for kind in kinds)
        return [
            SearchHit(
                type=row["type"], id=uuid.UUID(row["id"]), title=row.get("title"), subtitle=row.get("subtitle"),
                status=row["status"], amount=Decimal(str(row["amount"])) if row.get("amount") is not None else None,
                currency=row["currency"],
            )
            for row in (await self._send("GET", SEARCH_HITS_PATH, params=params)).json()["data"]
        ]

    async def import_statuses(self, kind: str, organization_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, ImportFacts]:
        """State and counts of payment (kind "payments") or other cost ("costs") imports; unknown ids are left out."""
        found: dict[uuid.UUID, ImportFacts] = {}
        unique = list(dict.fromkeys(ids))
        for start in range(0, len(unique), 200):
            params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
            params.extend(("id", str(item)) for item in unique[start : start + 200])
            try:
                response = await self._send("GET", IMPORT_STATUS_PATHS[kind], params=params)
            except FinanceServiceUnavailableError as exc:
                raise FinanceServiceUnavailableError(IMPORT_STATUS_UNAVAILABLE) from exc
            try:
                for item in response.json()["data"]:
                    facts = facts_from(item)
                    found[facts.id] = facts
            except (ValueError, KeyError, TypeError) as exc:
                raise FinanceServiceUnavailableError(IMPORT_STATUS_UNAVAILABLE) from exc
        return found

    async def revenue_lines(self, organization_id: uuid.UUID, from_date: date, to_date: date) -> dict:
        params = {"organization_id": str(organization_id), "from": from_date.isoformat(), "to": to_date.isoformat()}
        return (await self._send("GET", REVENUE_LINES_PATH, params=params)).json()

    async def receivables(self, organization_id: uuid.UUID, on: date) -> dict:
        params = {"organization_id": str(organization_id), "on": on.isoformat()}
        return (await self._send("GET", RECEIVABLES_PATH, params=params)).json()


_current: Optional[FinanceClient] = None


def start(client: Optional[FinanceClient]) -> None:
    global _current
    _current = client


def stop() -> None:
    start(None)


def current() -> FinanceClient:
    """The app's client; FinanceServiceUnavailableError when Money is not set up."""
    if _current is None:
        raise FinanceServiceUnavailableError()
    return _current


async def billed_invoice_id(
    organization_id: uuid.UUID, contract_id: uuid.UUID, doc_types: Iterable[str]
) -> Optional[uuid.UUID]:
    """An invoice made against the contract, of these types and not cancelled; None when there is none."""
    wanted = set(doc_types)
    for invoice in await current().contract_invoices(organization_id, [contract_id]):
        if invoice.contract_id == contract_id and invoice.doc_type in wanted and invoice.status != "cancelled":
            return invoice.id
    return None
