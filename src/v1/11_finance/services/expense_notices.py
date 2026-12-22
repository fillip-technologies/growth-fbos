"""
What finance tells people about expenses, after the change is committed (best effort).

Approval goes through control, which tells the approver (`approval.waiting`), so nothing is sent to
approvers here (no `finance.expense.submitted`): they would hear twice. The person who recorded the
expense hears the outcome.
"""
from decimal import Decimal

from models.finance import Expense, ExpenseCategory
from services.identity_client import Actor
from services.notification_client import notification_client

SUBJECT_TYPE = "finance.expense"
URL = "/finance/expenses"


def expense_decided(actor: Actor, expense: Expense, category: ExpenseCategory | None, comment: str | None) -> None:
    if expense.approval_status not in ("approved", "rejected"):
        return  # a second step still waits
    approved = expense.approval_status == "approved"
    total = Decimal(expense.amount) + Decimal(expense.tax_amount or 0)
    notification_client.notify(
        expense.organization_id,
        [],
        roles={"requester": [expense.created_by]},
        event_type=f"finance.expense.{'approved' if approved else 'rejected'}.v1",
        title=f"Your expense was {expense.approval_status}",
        body=(f"{expense.description} · {total:,.2f} {expense.currency}" + (f" · {comment}" if comment and not approved else "")),
        action_url=f"{URL}/{expense.id}",
        subject_type=SUBJECT_TYPE,
        subject_id=expense.id,
        skip_user_id=actor.user_id,
        data={
            "amount": f"{total:,.2f} {expense.currency}", "category": category.name if category else "",
            "reason": comment or "", "link": f"{URL}/{expense.id}",
        },
    )
