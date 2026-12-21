"""
Billing routes only the CRM (revenue) calls (Money plan phase 2), guarded by the internal token.

- `POST /internal/customers`, `DELETE /internal/customers/{id}`: the CRM's customers, copied.
- `POST /internal/tax/calculations`: a quotation's tax by the one engine (P2-b).
- `GET /internal/tax/snapshot`: the tax setup's entries (quotation numbers, offering checks).
- `GET /internal/tax-registrations`: what the CRM's PDFs print of the organization.
- `POST /internal/invoices`: the draft invoice of a billing schedule line (P2-a), once per line.
- `GET /internal/invoices`: what contracts have been invoiced.
- `GET /internal/revenue-actuals`: revenue earned in a window (management's budgets).
- `GET /internal/revenue-lines`, `GET /internal/receivables`: what the CRM's business summary
  (the CEO Command Center) breaks down by its own customers, contracts and offerings.
"""
from datetime import date
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.exc import IntegrityError

from dependencies import DatabaseSession, verify_internal_caller
from schemas.internal_billing import (
    ContractTermSync,
    ContractTermSyncResponse,
    CustomerSync,
    CustomerSyncResponse,
    CustomerVersionsResponse,
    InvoiceFactsList,
    JourneyBilling,
    SearchHitList,
    ReceivablesResponse,
    RevenueLinesResponse,
    RevenueActualListResponse,
    PlanInvoiceCreate,
    TaxCalculationCreate,
    TaxCalculationResult,
    TaxRegistrationRef,
    TaxSnapshotResponse,
)
from exceptions import InvalidDateRangeError
from schemas.invoice import InvoiceResponse
from services import billing_internal, customers

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.post("/customers", response_model=CustomerSyncResponse, summary="Copy a CRM customer (internal)")
async def sync_customer(body: CustomerSync, session: DatabaseSession) -> CustomerSyncResponse:
    """Saves the CRM's billing view of a customer; an older `version` than the copy's changes nothing."""
    customer = await billing_internal.sync_customer(session, body)
    await session.commit()
    return CustomerSyncResponse(id=customer.id, source_version=customer.source_version)


@router.get("/customers/versions", response_model=CustomerVersionsResponse, summary="Copied customer versions for an org (internal)")
async def get_customer_versions(session: DatabaseSession, organization_id: uuid.UUID = Query(...)) -> CustomerVersionsResponse:
    """Used by the CRM's sync_customers.py to skip copies that are already at the current version."""
    return CustomerVersionsResponse(versions=await customers.versions(session, organization_id))


@router.delete("/customers/{customer_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Drop a CRM customer's copy (internal)")
async def delete_customer(customer_id: uuid.UUID, session: DatabaseSession, organization_id: uuid.UUID = Query(...)) -> Response:
    await customers.remove(session, organization_id, customer_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/customers/{customer_id}/record-counts", summary="A customer's billing records, kept for tax (internal)")
async def get_customer_record_counts(
    customer_id: uuid.UUID, session: DatabaseSession, organization_id: uuid.UUID = Query(...),
) -> dict[str, int]:
    """Counts of the customer's invoices, payments, collection cases and TDS receivables: the CRM
    refuses to delete a customer that has any."""
    return await customers.record_counts(session, organization_id, customer_id)


@router.post("/tax/calculations", response_model=TaxCalculationResult, summary="Work out a document's tax (internal)")
async def calculate_tax(body: TaxCalculationCreate, session: DatabaseSession) -> TaxCalculationResult:
    """Nothing is stored but the customer's copy; tax errors answer as the billing routes do (TAX_*)."""
    result = await billing_internal.calculate(session, body)
    await session.commit()
    return result


@router.get("/tax/snapshot", response_model=TaxSnapshotResponse, summary="The organization's tax setup (internal)")
async def tax_snapshot(
    session: DatabaseSession, organization_id: uuid.UUID = Query(...), on: Optional[date] = Query(None),
) -> TaxSnapshotResponse:
    """Every entry, with the revision; a setup not yet started is started from the default packs."""
    snapshot = await billing_internal.snapshot(session, organization_id, on or date.today())
    await session.commit()
    return snapshot


@router.get("/tax-registrations", response_model=list[TaxRegistrationRef], summary="The organization's registrations (internal)")
async def tax_registrations(session: DatabaseSession, organization_id: uuid.UUID = Query(...)) -> list[TaxRegistrationRef]:
    return await billing_internal.registrations(session, organization_id)


@router.post(
    "/invoices",
    response_model=InvoiceResponse,
    summary="Draft the invoice of a billing schedule line (internal)",
    responses={201: {"description": "Drafted now"}, 200: {"description": "Drafted before for this line"}},
)
async def create_plan_invoice(body: PlanInvoiceCreate, session: DatabaseSession, response: Response) -> InvoiceResponse:
    try:
        invoice, created = await billing_internal.draft_from_plan(session, body)
        await session.commit()
    except IntegrityError:
        # The same line drafted at the same moment by another call: answer with that draft.
        await session.rollback()
        invoice = await billing_internal.plan_invoice(session, body.organization_id, body.schedule_line_id)
        if invoice is None:
            raise
        created = False
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return invoice


@router.get("/invoices", response_model=InvoiceFactsList, summary="What contracts were invoiced (internal)")
async def contract_invoices(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    contract_id: list[uuid.UUID] = Query(..., description="One or more contracts"),
) -> InvoiceFactsList:
    """Every invoice on the contracts, and every credit or debit note of them (notes may lack the contract)."""
    return InvoiceFactsList(data=await billing_internal.contract_invoices(session, organization_id, contract_id))


@router.get(
    "/revenue-actuals",
    response_model=RevenueActualListResponse,
    summary="Revenue earned in a window: issued documents net of tax (internal)",
    description=(
        "Read by the management service to mirror revenue against its budgets. One row per issued tax "
        "invoice or debit note (positive) and credit note (negative), dated by its issue date, at its "
        "taxable value: GST collected is owed to the government, not earned. Issued documents never "
        "change, and the document id is stable, so the same window can be asked for again."
    ),
)
async def list_revenue_actuals(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
) -> RevenueActualListResponse:
    if to_date < from_date:
        raise InvalidDateRangeError("'to' must be on or after 'from'")
    return await billing_internal.revenue_actuals(session, organization_id, from_date, to_date)


@router.get("/revenue-lines", response_model=RevenueLinesResponse, summary="Earned documents and their lines in a window (internal)")
async def list_revenue_lines(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
) -> RevenueLinesResponse:
    if to_date < from_date:
        raise InvalidDateRangeError("'to' must be on or after 'from'")
    return await billing_internal.revenue_lines(session, organization_id, from_date, to_date)


@router.get("/receivables", response_model=ReceivablesResponse, summary="What customers owe, and how much is overdue (internal)")
async def get_receivables(
    session: DatabaseSession, organization_id: uuid.UUID = Query(...), on: Optional[date] = Query(None),
) -> ReceivablesResponse:
    return await billing_internal.receivables(session, organization_id, on or date.today())


@router.get("/journey-billing", response_model=JourneyBilling, summary="A sale's invoices and payments (internal)")
async def get_journey_billing(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    contract_id: list[uuid.UUID] = Query(default_factory=list, max_length=200),
    invoice_id: Optional[uuid.UUID] = Query(None),
) -> JourneyBilling:
    """For the CRM's journey view: the invoices made on these contracts (plus `invoice_id`) and the payments
    allocated to them."""
    return await billing_internal.journey_billing(session, organization_id, contract_id, invoice_id)


@router.get("/search-hits", response_model=SearchHitList, summary="Invoices and payments matching a search (internal)")
async def list_search_hits(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    q: str = Query(..., min_length=2, max_length=200),
    kind: list[Literal["invoice", "payment"]] = Query(...),
    limit: int = Query(5, ge=1, le=50),
) -> SearchHitList:
    return await billing_internal.search_hits(session, organization_id, q, kind, limit)


@router.post(
    "/subscriptions/contract-terms",
    response_model=ContractTermSyncResponse,
    summary="Mirror a Revenue recurring contract payment term (internal)",
)
async def sync_contract_term(
    body: ContractTermSync,
    session: DatabaseSession,
) -> ContractTermSyncResponse:
    """Idempotent version-ordered upsert of a recurring ContractPaymentTerm as a read-only subscription."""
    sub, updated = await billing_internal.sync_contract_term(session, body)
    await session.commit()
    return ContractTermSyncResponse(id=sub.id, version=sub.version, updated=updated)


@router.delete(
    "/subscriptions/contract-terms/{term_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a mirrored contract-term subscription (internal)",
)
async def delete_contract_term(
    term_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await billing_internal.delete_contract_term(session, organization_id, term_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
