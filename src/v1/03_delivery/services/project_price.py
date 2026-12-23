"""
A project's agreed price (before GST, in the project's currency) and GST %.

Both are money the customer agreed to pay: only people holding `insight.project_profit.read` see or change
them. Everyone else gets null in every project response, and a request that tries to set them is a 403.
A request that does not mention them (saving the project form) leaves them untouched.
"""
from exceptions import PermissionDeniedError
from permissions import PROJECT_PROFIT_READ
from services.identity_client import Actor

PRICE_FIELDS = ("agreed_price", "agreed_gst_pct")


def require_rights(actor: Actor, payload, *, nulls_count: bool) -> None:
    """403 when `payload` sets the price or GST % and the caller may not. On create a null is no change."""
    for field in PRICE_FIELDS:
        if field not in payload.model_fields_set:
            continue
        if getattr(payload, field) is None and not nulls_count:
            continue
        if not actor.has(PROJECT_PROFIT_READ):
            raise PermissionDeniedError(PROJECT_PROFIT_READ)


def apply_price(unit, payload) -> None:
    """Copy the price fields the request mentions (an explicit null clears) onto the project."""
    for field in PRICE_FIELDS:
        if field in payload.model_fields_set:
            setattr(unit, field, getattr(payload, field))

