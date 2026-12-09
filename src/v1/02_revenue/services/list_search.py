"""
`q` on the sales and billing lists (leads, opportunities, contracts, invoices, payments): a case-blind
"contains" over the record's number or name, its customer's names and the opportunity it came
from. Under MIN_QUERY characters it narrows nothing. `%` and `_` are matched as themselves.
"""
from typing import Optional

from sqlalchemy import ColumnElement, func, or_, select

from models.client import Client
from models.contract import Contract
from models.opportunity import Opportunity

MIN_QUERY = 2


def search_term(q: Optional[str]) -> Optional[str]:
    term = (q or "").strip().lower()
    return term if len(term) >= MIN_QUERY else None


def contains(term: str, *columns) -> ColumnElement[bool]:
    return or_(*(func.lower(column).contains(term, autoescape=True) for column in columns))


def customer_matches(term: str) -> ColumnElement[bool]:
    """The customer joined in as `Client`, by trade or legal name."""
    return contains(term, Client.name, Client.legal_name)


def opportunity_ids_matching(term: str):
    return select(Opportunity.id).where(contains(term, Opportunity.name))


def contract_ids_from_opportunities_matching(term: str):
    return select(Contract.id).where(Contract.opportunity_id.in_(opportunity_ids_matching(term)))
