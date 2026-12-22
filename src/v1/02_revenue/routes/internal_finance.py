"""
What Money (the finance service) reads from the CRM for billing (Money plan phase 2):
- `GET /internal/clients/{id}/billing`: the customer as Money's copy keeps it;
- `GET /internal/contracts/{id}/billing`: the contract's customer, purchase order and whether it has
  a billing schedule;
- `GET /internal/contracts/matching?q=`: contracts whose opportunity's name contains `q` (invoice search);
- `GET /internal/offerings/billing?id=…`: the tax facts of offerings that invoice lines name;
- `GET /internal/letterhead/images`: the letterhead images Money's proforma PDFs print;
- `GET /internal/clients/{id}/contacts`: the customer's contacts with an email, primary first
  (who invoice and statement emails go to, Money plan step 7.7).
All behind the internal service token.
"""
from dataclasses import asdict
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select

from dependencies import DatabaseSession, verify_internal_caller
from exceptions import ClientNotFoundError, ContractNotFoundError
from models.billing import BillingSchedule
from models.client import Client
from models.contract import Contract
from models.offering import Offering
from schemas.customer_email import EmailContact
from services import customer_email
from services.customer_sync import billing_view
from services.letterhead_service import LetterheadService
from services.list_search import contract_ids_from_opportunities_matching, search_term

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


class ContractBilling(BaseModel):
    id: uuid.UUID
    client_id: uuid.UUID
    customer_po_number: Optional[str] = None
    customer_po_date: Optional[str] = None
    has_schedule: bool


class OfferingBilling(BaseModel):
    id: uuid.UUID
    tax_category_code: Optional[str] = None
    gst_code: Optional[str] = None
    sac_code: Optional[str] = None


class OfferingBillingList(BaseModel):
    data: list[OfferingBilling]


class IdList(BaseModel):
    data: list[uuid.UUID]


class ContactList(BaseModel):
    data: list[EmailContact]


@router.get("/clients/{client_id}/billing", summary="A customer as billing keeps it (internal)")
async def get_client_billing(client_id: uuid.UUID, session: DatabaseSession, organization_id: uuid.UUID = Query(...)) -> dict:
    client = await session.get(Client, client_id)
    if client is None or client.organization_id != organization_id:
        raise ClientNotFoundError(str(client_id))
    return billing_view(client)


@router.get("/clients/{client_id}/contacts", response_model=ContactList, summary="A customer's email contacts (internal)")
async def get_client_contacts(
    client_id: uuid.UUID, session: DatabaseSession, organization_id: uuid.UUID = Query(...)
) -> ContactList:
    client = await session.get(Client, client_id)
    if client is None or client.organization_id != organization_id:
        raise ClientNotFoundError(str(client_id))
    return ContactList(data=await customer_email.contacts(session, client.id, None))


@router.get("/contracts/matching", response_model=IdList, summary="Contracts whose opportunity matches a search (internal)")
async def list_contracts_matching(session: DatabaseSession, organization_id: uuid.UUID = Query(...), q: str = Query(...)) -> IdList:
    term = search_term(q)
    if term is None:
        return IdList(data=[])
    rows = await session.execute(
        select(Contract.id).where(Contract.organization_id == organization_id, Contract.id.in_(contract_ids_from_opportunities_matching(term)))
    )
    return IdList(data=list(rows.scalars()))


@router.get("/contracts/{contract_id}/billing", response_model=ContractBilling, summary="What billing needs of a contract (internal)")
async def get_contract_billing(contract_id: uuid.UUID, session: DatabaseSession, organization_id: uuid.UUID = Query(...)) -> ContractBilling:
    contract = await session.get(Contract, contract_id)
    if contract is None or contract.organization_id != organization_id:
        raise ContractNotFoundError(str(contract_id))
    schedule = await session.scalar(select(BillingSchedule.id).where(BillingSchedule.context_id == contract.id).limit(1))
    return ContractBilling(
        id=contract.id, client_id=contract.client_id, customer_po_number=contract.customer_po_number,
        customer_po_date=contract.customer_po_date.isoformat() if contract.customer_po_date else None,
        has_schedule=schedule is not None,
    )


@router.get("/offerings/billing", response_model=OfferingBillingList, summary="Offerings' tax facts (internal)")
async def list_offerings_billing(
    session: DatabaseSession, organization_id: uuid.UUID = Query(...), id: list[uuid.UUID] = Query(..., max_length=500),
) -> OfferingBillingList:
    rows = await session.execute(select(Offering).where(Offering.organization_id == organization_id, Offering.id.in_(id)))
    return OfferingBillingList(data=[
        OfferingBilling(id=row.id, tax_category_code=row.tax_category_code, gst_code=row.gst_code, sac_code=row.sac_code)
        for row in rows.scalars()
    ])


@router.get("/letterhead/images", summary="The letterhead images PDFs print (internal)")
async def get_letterhead_images(session: DatabaseSession, organization_id: uuid.UUID = Query(...)) -> Optional[dict]:
    images = await LetterheadService.images(session, organization_id)
    return asdict(images) if images is not None else None
