"""
The CRM's side of tax, since the engine and the tax setup moved to Money (Money plan phase 2, P2-b).

A quotation describes its lines; Money works out the supplier registration, the customer's tax
facts, each line's category and the tax (`calculate_document`). The CRM stores a quotation's
frozen tax lines itself (`replace_tax_lines`, `load_tax_lines`), and reads the tax setup from
Money for quotation numbers and offering categories (`tax_snapshot`).
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import json
from typing import Any, Iterable, Optional
import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import ZERO, to_decimal
from finance.tax.result import TaxResult
from finance.tax.snapshot import ConfigSnapshot
from models.client import Client
from models.document_tax import DocumentTaxLine
from services import finance_client
from services.customer_sync import billing_view

@dataclass(frozen=True)
class DocumentLineSpec:
    """A line as a document describes it, before its tax category is settled."""

    line_no: int
    quantity: Decimal
    unit_price: Decimal
    discount_amount: Decimal = ZERO
    discount_percent: Decimal = ZERO
    category_code: Optional[str] = None
    # A bare GST percentage from an older client or offering: mapped to a category with that rate.
    legacy_rate: Optional[Decimal] = None
    classification_code: Optional[str] = None
    price_includes_tax: bool = False


@dataclass(frozen=True)
class TaxCalculation:
    result: TaxResult
    # The registration the document is issued under (the given one, else the organization's default).
    registration_id: uuid.UUID


def parse_address(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def legacy_rate(text: Optional[str]) -> Optional[Decimal]:
    """'18', '18.0' or 'GST18' as a percentage; None when it isn't one."""
    if not text:
        return None
    cleaned = text.strip().upper().removeprefix("GST").strip()
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


async def calculate_document(
    session: AsyncSession,
    org_id: uuid.UUID,
    client: Client,
    lines: list[DocumentLineSpec],
    tax_point_date: date,
    document_type: str,
    currency: str = "INR",
    registration_id: Optional[uuid.UUID] = None,
    place_of_supply: Optional[str] = None,
) -> TaxCalculation:
    """The document's tax, worked out by Money's engine on the organization's tax setup there."""
    answer = await finance_client.current().calculate_tax({
        "organization_id": str(org_id),
        "customer": billing_view(client),
        "tax_point_date": tax_point_date.isoformat(),
        "document_type": document_type,
        "currency": currency,
        "registration_id": str(registration_id) if registration_id else None,
        "place_of_supply": place_of_supply,
        "lines": [
            {
                "line_no": line.line_no, "quantity": str(line.quantity), "unit_price": str(line.unit_price),
                "discount_amount": str(line.discount_amount), "discount_percent": str(line.discount_percent),
                "category_code": line.category_code,
                "legacy_rate": str(line.legacy_rate) if line.legacy_rate is not None else None,
                "classification_code": line.classification_code, "price_includes_tax": line.price_includes_tax,
            }
            for line in lines
        ],
    })
    return TaxCalculation(result=answer.result, registration_id=answer.registration_id)


async def tax_snapshot(org_id: uuid.UUID, on: date) -> ConfigSnapshot:
    """The organization's tax setup in effect on `on` (kept by Money): number series, categories."""
    return await finance_client.current().snapshot(org_id, on)


def withholding_json(result: TaxResult) -> list[dict[str, Any]]:
    return [
        {
            "section_code": item.section_code,
            "statute_ref": item.statute_ref,
            "payment_code": item.payment_code,
            "percent": str(item.percent),
            "base": str(item.base),
            "amount": str(item.amount),
            "certificate_no": item.certificate_no,
        }
        for item in result.withholding
    ]


# ---------------------------------------------------------------- stored tax lines


async def replace_tax_lines(
    session: AsyncSession, org_id: uuid.UUID, document_type: str, document_id: uuid.UUID, result: TaxResult
) -> None:
    await session.execute(
        delete(DocumentTaxLine).where(
            DocumentTaxLine.document_type == document_type, DocumentTaxLine.document_id == document_id
        )
    )
    for line in result.lines:
        for tax in line.taxes:
            session.add(DocumentTaxLine(
                organization_id=org_id, document_type=document_type, document_id=document_id, line_no=line.line_no,
                component_code=tax.component_code, label=tax.label, behaviour=tax.behaviour, rate_code=tax.rate_code,
                rate_percent=tax.percent, base_amount=tax.base, tax_amount=tax.amount, rule_code=tax.rule_code,
                return_box=tax.return_box,
            ))
    await session.flush()


async def copy_tax_lines(
    session: AsyncSession, org_id: uuid.UUID, document_type: str, source_id: uuid.UUID, target_id: uuid.UUID
) -> list[DocumentTaxLine]:
    copies = [
        DocumentTaxLine(
            organization_id=org_id, document_type=document_type, document_id=target_id, line_no=line.line_no,
            component_code=line.component_code, label=line.label, behaviour=line.behaviour, rate_code=line.rate_code,
            rate_percent=line.rate_percent, base_amount=line.base_amount, tax_amount=line.tax_amount,
            rule_code=line.rule_code, return_box=line.return_box,
        )
        for line in await load_tax_lines(session, document_type, [source_id])
    ]
    session.add_all(copies)
    await session.flush()
    return copies


async def load_tax_lines(
    session: AsyncSession, document_type: str, document_ids: list[uuid.UUID]
) -> list[DocumentTaxLine]:
    if not document_ids:
        return []
    rows = await session.execute(
        select(DocumentTaxLine)
        .where(DocumentTaxLine.document_type == document_type, DocumentTaxLine.document_id.in_(document_ids))
        .order_by(DocumentTaxLine.line_no, DocumentTaxLine.component_code)
    )
    return list(rows.scalars().all())


def group_by_document(lines: list[DocumentTaxLine]) -> dict[uuid.UUID, list[DocumentTaxLine]]:
    grouped: dict[uuid.UUID, list[DocumentTaxLine]] = defaultdict(list)
    for line in lines:
        grouped[line.document_id].append(line)
    return grouped


@dataclass(frozen=True)
class StoredTaxTotal:
    component_code: str
    label: str
    behaviour: str
    percent: Decimal
    amount: Decimal
    return_box: Optional[str]


def totals_of(lines: list[DocumentTaxLine]) -> list[StoredTaxTotal]:
    grouped: dict[tuple[str, str, str, Decimal, Optional[str]], Decimal] = {}
    for line in lines:
        key = (line.component_code, line.label, line.behaviour, to_decimal(line.rate_percent), line.return_box)
        grouped[key] = grouped.get(key, ZERO) + to_decimal(line.tax_amount)
    return [
        StoredTaxTotal(component_code=code, label=label, behaviour=behaviour, percent=percent, amount=amount, return_box=box)
        for (code, label, behaviour, percent, box), amount in grouped.items()
    ]


def legacy_split(totals: Iterable[StoredTaxTotal]) -> dict[str, Decimal]:
    """The older cgst/sgst/igst fields, filled from each component's reporting bucket."""
    split = {"cgst": ZERO, "sgst": ZERO, "igst": ZERO}
    for total in totals:
        if total.behaviour in ("added", "collected") and total.return_box in split:
            split[total.return_box] += total.amount
    return split
