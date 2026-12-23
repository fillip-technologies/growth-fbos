"""Tax returns prepared from the books and documents."""
from decimal import Decimal

from pydantic import BaseModel


class Gstr1Section(BaseModel):
    key: str
    label: str
    count: int
    taxable_value: Decimal
    igst: Decimal
    cgst: Decimal
    sgst: Decimal
    cess: Decimal


class Gstr1Summary(BaseModel):
    gstin: str
    period: str
    sections: list[Gstr1Section]
    # What to check before filing (missing HSN codes, missing exchange rates, gaps in numbering).
    warnings: list[str]
