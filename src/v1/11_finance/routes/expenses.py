from datetime import date
from typing import Annotated, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import (
    CurrentActor, DatabaseSession, OrgId, UserId, get_control_client, require_any_permission, require_permission,
)
from services.control_client import ControlClient
from services.expense_service import ExpenseApprovals
from exceptions import ValidationFailedError
import permissions
from schemas.common import PageResponse
from schemas.finance import ExpenseCreate, ExpenseDecision, ExpenseResponse, ExpenseUpdate
from services import expense_service

router = APIRouter(prefix="/expenses", tags=["expenses"])

CAN_READ = Depends(require_permission(permissions.EXPENSE_READ))
CAN_WRITE = Depends(require_permission(permissions.EXPENSE_WRITE))
# Deciding: the finance approvers, and anyone who can see expenses (a unit head), reach the route;
# control decides whether they are this expense's approver (the unit head up to its limit,
# finance.expense.approve holders above, a delegate). C4.2.
CAN_DECIDE = Depends(require_any_permission(permissions.EXPENSE_APPROVE, permissions.EXPENSE_READ))


def get_expense_approvals(actor: CurrentActor, control: ControlClient = Depends(get_control_client)) -> ExpenseApprovals:
    return ExpenseApprovals(control=control, actor=actor)


Approvals = Annotated[ExpenseApprovals, Depends(get_expense_approvals)]


@router.get("", response_model=PageResponse[ExpenseResponse], dependencies=[CAN_READ])
async def list_expenses(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    category_id: Optional[uuid.UUID] = None,
    approval_status: Optional[Literal["pending_approval", "approved", "rejected"]] = None,
    payment_status: Optional[Literal["unpaid", "paid"]] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    project_id: Optional[uuid.UUID] = None,
    org_unit_id: Optional[uuid.UUID] = None,
    q: Optional[str] = Query(None, max_length=100, description="Matches description or vendor"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = None,
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[ExpenseResponse]:
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    if project_id is not None and work_unit_id is not None and project_id != work_unit_id:
        raise ValidationFailedError("project_id", "project_id and work_unit_id must match when both are provided")
    rows, meta = await expense_service.list_expenses(
        session,
        org_id,
        limit=limit,
        cursor=cursor,
        page=page,
        visibility=expense_service.expense_visibility_condition(actor),
        from_date=from_date,
        to_date=to_date,
        category_id=category_id,
        approval_status=approval_status,
        payment_status=payment_status,
        work_unit_id=project_id if project_id is not None else work_unit_id,
        org_unit_id=org_unit_id,
        search=q,
    )
    return PageResponse(data=rows, page=meta)


@router.post("", response_model=ExpenseResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_expense(body: ExpenseCreate, session: DatabaseSession, approvals: Approvals) -> ExpenseResponse:
    """
    Hardware purchase orders, asset costs, salaries and project costs are recorded elsewhere, never here.
    Over the approval threshold it waits in control (503 APPROVALS_UNAVAILABLE, nothing saved, when control is down).
    """
    return await expense_service.create_expense(session, approvals, body)


@router.get("/{expense_id}", response_model=ExpenseResponse, dependencies=[CAN_READ])
async def get_expense(expense_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> ExpenseResponse:
    return await expense_service.read_expense(session, org_id, expense_id)


@router.patch("/{expense_id}", response_model=ExpenseResponse, dependencies=[CAN_WRITE])
async def update_expense(
    expense_id: uuid.UUID, body: ExpenseUpdate, session: DatabaseSession, approvals: Approvals
) -> ExpenseResponse:
    return await expense_service.update_expense(session, approvals, expense_id, body)


@router.delete("/{expense_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def delete_expense(expense_id: uuid.UUID, session: DatabaseSession, approvals: Approvals) -> Response:
    await expense_service.delete_expense(session, approvals, expense_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{expense_id}/decisions", response_model=ExpenseResponse, dependencies=[CAN_DECIDE])
async def decide_expense(
    expense_id: uuid.UUID, body: ExpenseDecision, session: DatabaseSession, approvals: Approvals
) -> ExpenseResponse:
    """
    Approve or reject an expense waiting for approval. Nobody decides an expense they recorded (a
    superuser may). 403 NOT_ALLOWED_TO_DECIDE for someone who isn't its approver; still
    `pending_approval` while another step of the policy waits.
    """
    return await expense_service.decide_expense(session, approvals, expense_id, body)
