"""Customer statement routes (screen JSON and PDF)."""
from datetime import date
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response

from dependencies import DatabaseSession, OrgId, require_permission
import permissions
from schemas.statement import CustomerStatement
from services import customer_statements

router = APIRouter(prefix="/customers", tags=["statements"])

CAN_READ = Depends(require_permission(permissions.INVOICE_READ))


@router.get(
    "/{customer_id}/statement",
    response_model=CustomerStatement,
    dependencies=[CAN_READ],
    summary="Statement of account for a customer over a date range",
)
async def get_customer_statement(
    customer_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    currency: Optional[str] = Query(None, min_length=3, max_length=3),
) -> CustomerStatement:
    return await customer_statements.build_statement(
        session, org_id, customer_id, from_date, to_date, currency
    )


@router.get(
    "/{customer_id}/statement.pdf",
    response_model=None,
    dependencies=[CAN_READ],
    responses={200: {"content": {"application/pdf": {}}, "description": "Statement of account as PDF"}},
    summary="Customer statement of account rendered as PDF",
)
async def get_customer_statement_pdf(
    customer_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    currency: Optional[str] = Query(None, min_length=3, max_length=3),
) -> Response:
    content, filename = await customer_statements.statement_pdf(
        session, org_id, customer_id, from_date, to_date, currency
    )
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )
