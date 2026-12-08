"""
The approval policies every organization starts with (gap plan C4 point 4, decisions A1-A9, E4-E6).

Control doesn't know which organizations exist, so an organization's default policy for a kind is
made the first time a request of that kind arrives and the organization has no active one (E5). After that
it is an ordinary policy: it can be changed from the policy screen, and the limits below live in its
conditions (E6).

The services raise these kinds with this context:

    people.leave_request / leave          manager_user_id, unit_id, no_approve_user_ids
    finance.expense / expense             amount, unit_id, no_approve_user_ids
    revenue.quotation / discount          discount_pct, unit_id (the opportunity owner's), no_approve_user_ids
    management.budget / budget            unit_id (none for an org-wide budget)
    management.kpi_target / kpi_target    unit_id
"""

from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.policy import ApprovalPolicy, ApprovalPolicyStep

EXPENSE_UNIT_HEAD_LIMIT = 25000  # A1: up to this the unit head approves alone; above it the finance pool
DISCOUNT_UNIT_HEAD_LIMIT = 20  # A2: up to this % the unit head; above it the sales pool


def _pool(permission: str, **extra: Any) -> dict:
    return {"kind": "permission_pool", "permission": permission, **extra}


def _up_to(var: str, limit: float) -> dict:
    return {"<=": [{"var": var}, limit]}


def _above(var: str, limit: float) -> dict:
    return {">": [{"var": var}, limit]}


# (subject_type, request_type) -> (name, [(step name, approver rule, skip condition)])
DEFAULTS: dict[tuple[str, str], tuple[str, list[tuple[str, dict, dict | None]]]] = {
    ("people.leave_request", "leave"): (
        "Leave",
        # A5, A6: the manager, else the unit head (moving up), else the leave approvers; one step.
        [("Manager", {"kind": "manager", "fallback": {"kind": "unit_head", "fallback": _pool("people.leave.approve")}}, None)],
    ),
    ("finance.expense", "expense"): (
        "Expense",
        [
            # A1. The Finance superuser may approve their own expense: allow_self_approval (decided).
            ("Unit head", {"kind": "unit_head", "fallback": _pool("finance.expense.approve"), "allow_self_approval": True},
             _above("amount", EXPENSE_UNIT_HEAD_LIMIT)),
            ("Finance", _pool("finance.expense.approve", allow_self_approval=True), _up_to("amount", EXPENSE_UNIT_HEAD_LIMIT)),
        ],
    ),
    ("revenue.quotation", "discount"): (
        "Quotation discount",
        [
            # A2-A4: the head of the opportunity owner's unit, above the limit the sales pool.
            ("Unit head", {"kind": "unit_head", "fallback": _pool("revenue.quotation.approve")},
             _above("discount_pct", DISCOUNT_UNIT_HEAD_LIMIT)),
            ("Sales", _pool("revenue.quotation.approve"), _up_to("discount_pct", DISCOUNT_UNIT_HEAD_LIMIT)),
        ],
    ),
    ("management.budget", "budget"): (
        "Budget",
        [
            # A9, E4: the unit head, then the budget approvers; an org-wide budget goes straight to them.
            ("Unit head", {"kind": "unit_head", "fallback": _pool("management.budget.approve")}, {"!": {"var": "unit_id"}}),
            ("Budget approvers", _pool("management.budget.approve"), None),
        ],
    ),
    ("management.kpi_target", "kpi_target"): (
        "KPI target",
        # A9, E4: the unit head; with no unit (or no head) the KPI target approvers.
        [("Unit head", {"kind": "unit_head", "fallback": _pool("management.kpi_target.approve")}, None)],
    ),
}


async def ensure_default_policy(session: AsyncSession, org_id: uuid.UUID, subject_type: str, request_type: str) -> bool:
    """Make the organization's default policy for the kind when it has no active policy for it. True when made."""
    default = DEFAULTS.get((subject_type, request_type))
    if default is None:
        return False
    has_any = await session.execute(
        select(ApprovalPolicy.id).where(
            ApprovalPolicy.organization_id == org_id,
            ApprovalPolicy.subject_type == subject_type,
            ApprovalPolicy.request_type == request_type,
            ApprovalPolicy.status == "active",
        ).limit(1)
    )
    if has_any.first() is not None:
        return False

    name, steps = default
    try:
        # Two first requests at once: the second one's insert hits the unique code and uses the first's policy.
        async with session.begin_nested():
            policy = ApprovalPolicy(
                organization_id=org_id, code=f"default.{subject_type}.{request_type}", name=f"{name} (default)",
                subject_type=subject_type, request_type=request_type, condition=None, priority=0, version_no=1,
                status="active",
            )
            session.add(policy)
            await session.flush()
            for seq, (step_name, rule, skip) in enumerate(steps, start=1):
                session.add(
                    ApprovalPolicyStep(
                        policy_id=policy.id, seq=seq, name=step_name, mode="sequential", approver_selector=rule,
                        quorum="any", min_approvals=1, skip_condition=skip, allow_delegation=True,
                    )
                )
            await session.flush()
    except IntegrityError:
        return False
    return True
