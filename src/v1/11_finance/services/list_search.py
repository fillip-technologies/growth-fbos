"""
`q` on the billing lists (invoices, payments): a case-blind "contains" over the record's number,
its customer's names and (invoices) the opportunity its contract came from. Under MIN_QUERY
characters it narrows nothing. `%` and `_` are matched as themselves.

Customers are Money's copy (`models/customer.py`); contracts and opportunities are the CRM's, so the
contracts whose opportunity matches come from `services/revenue_client.py` as a list of ids.
"""
from typing import Optional

from sqlalchemy import ColumnElement, func, or_

from models.customer import Customer

MIN_QUERY = 2


def search_term(q: Optional[str]) -> Optional[str]:
    term = (q or "").strip().lower()
    return term if len(term) >= MIN_QUERY else None


def contains(term: str, *columns) -> ColumnElement[bool]:
    return or_(*(func.lower(column).contains(term, autoescape=True) for column in columns))


def customer_matches(term: str) -> ColumnElement[bool]:
    """The customer joined in as `Client` (Money's copy), by trade or legal name."""
    return contains(term, Customer.name, Customer.legal_name)
