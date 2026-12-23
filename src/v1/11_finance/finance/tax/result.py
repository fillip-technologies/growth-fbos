"""What the engine answers. Documents store these values as their frozen tax snapshot."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

# Behaviours that count toward what the customer is charged.
CHARGED_BEHAVIOURS = ("added", "collected")


@dataclass(frozen=True)
class TaxLine:
    component_code: str
    label: str
    behaviour: str  # added | collected | reverse_charge
    rate_code: Optional[str]
    percent: Decimal
    base: Decimal
    amount: Decimal
    rule_code: str
    # Reporting bucket from the component (e.g. "cgst"): returns, and the legacy cgst/sgst/igst fields.
    return_box: Optional[str] = None


@dataclass(frozen=True)
class LineResult:
    line_no: int
    category_code: str
    classification_code: Optional[str]
    gross: Decimal
    discount: Decimal
    taxable_value: Decimal
    taxes: tuple[TaxLine, ...]

    @property
    def charged_tax(self) -> Decimal:
        return sum((tax.amount for tax in self.taxes if tax.behaviour in CHARGED_BEHAVIOURS), Decimal(0))

    @property
    def effective_percent(self) -> Decimal:
        return sum((tax.percent for tax in self.taxes if tax.behaviour in CHARGED_BEHAVIOURS), Decimal(0))

    @property
    def line_total(self) -> Decimal:
        return self.taxable_value + self.charged_tax


@dataclass(frozen=True)
class ComponentTotal:
    component_code: str
    label: str
    behaviour: str
    percent: Decimal
    amount: Decimal
    return_box: Optional[str] = None


@dataclass(frozen=True)
class Withholding:
    section_code: str
    statute_ref: str
    payment_code: Optional[str]
    percent: Decimal
    base: Decimal
    amount: Decimal
    certificate_no: Optional[str] = None


@dataclass(frozen=True)
class TaxResult:
    regime_code: str
    config_revision: int
    supply_type: str
    place_of_supply: Optional[str]
    reverse_charge: bool
    lines: tuple[LineResult, ...]
    subtotal: Decimal
    discount_total: Decimal
    taxable_total: Decimal
    taxes: tuple[ComponentTotal, ...]
    tax_total: Decimal
    round_off: Decimal
    grand_total: Decimal
    withholding: tuple[Withholding, ...]
    net_receivable: Decimal
    notes: tuple[str, ...]

    @property
    def withheld_total(self) -> Decimal:
        return sum((item.amount for item in self.withholding), Decimal(0))


# ---------------------------------------------------------------- over the wire
# The CRM asks Money to work out a quotation's tax (`POST /internal/tax/calculations`) and stores
# the answer as the quotation's frozen snapshot, so a TaxResult travels as JSON. Amounts are
# decimal strings; `result_from_json(result_to_json(r)) == r`. The CRM keeps a byte-identical copy
# of this file (its tests check that).


def _dec(value) -> Decimal:
    return Decimal(str(value))


def _opt(value) -> Optional[str]:
    return None if value is None else str(value)


def result_to_json(result: TaxResult) -> dict:
    def tax_line(tax: TaxLine) -> dict:
        return {
            "component_code": tax.component_code, "label": tax.label, "behaviour": tax.behaviour,
            "rate_code": tax.rate_code, "percent": str(tax.percent), "base": str(tax.base),
            "amount": str(tax.amount), "rule_code": tax.rule_code, "return_box": tax.return_box,
        }

    return {
        "regime_code": result.regime_code,
        "config_revision": result.config_revision,
        "supply_type": result.supply_type,
        "place_of_supply": result.place_of_supply,
        "reverse_charge": result.reverse_charge,
        "lines": [
            {
                "line_no": line.line_no, "category_code": line.category_code,
                "classification_code": line.classification_code, "gross": str(line.gross),
                "discount": str(line.discount), "taxable_value": str(line.taxable_value),
                "taxes": [tax_line(tax) for tax in line.taxes],
            }
            for line in result.lines
        ],
        "subtotal": str(result.subtotal),
        "discount_total": str(result.discount_total),
        "taxable_total": str(result.taxable_total),
        "taxes": [
            {
                "component_code": total.component_code, "label": total.label, "behaviour": total.behaviour,
                "percent": str(total.percent), "amount": str(total.amount), "return_box": total.return_box,
            }
            for total in result.taxes
        ],
        "tax_total": str(result.tax_total),
        "round_off": str(result.round_off),
        "grand_total": str(result.grand_total),
        "withholding": [
            {
                "section_code": item.section_code, "statute_ref": item.statute_ref, "payment_code": item.payment_code,
                "percent": str(item.percent), "base": str(item.base), "amount": str(item.amount),
                "certificate_no": item.certificate_no,
            }
            for item in result.withholding
        ],
        "net_receivable": str(result.net_receivable),
        "notes": list(result.notes),
    }


def result_from_json(body: dict) -> TaxResult:
    def tax_line(tax: dict) -> TaxLine:
        return TaxLine(
            component_code=tax["component_code"], label=tax["label"], behaviour=tax["behaviour"],
            rate_code=_opt(tax.get("rate_code")), percent=_dec(tax["percent"]), base=_dec(tax["base"]),
            amount=_dec(tax["amount"]), rule_code=tax["rule_code"], return_box=_opt(tax.get("return_box")),
        )

    return TaxResult(
        regime_code=body["regime_code"],
        config_revision=int(body["config_revision"]),
        supply_type=body["supply_type"],
        place_of_supply=_opt(body.get("place_of_supply")),
        reverse_charge=bool(body["reverse_charge"]),
        lines=tuple(
            LineResult(
                line_no=int(line["line_no"]), category_code=line["category_code"],
                classification_code=_opt(line.get("classification_code")), gross=_dec(line["gross"]),
                discount=_dec(line["discount"]), taxable_value=_dec(line["taxable_value"]),
                taxes=tuple(tax_line(tax) for tax in line["taxes"]),
            )
            for line in body["lines"]
        ),
        subtotal=_dec(body["subtotal"]),
        discount_total=_dec(body["discount_total"]),
        taxable_total=_dec(body["taxable_total"]),
        taxes=tuple(
            ComponentTotal(
                component_code=total["component_code"], label=total["label"], behaviour=total["behaviour"],
                percent=_dec(total["percent"]), amount=_dec(total["amount"]), return_box=_opt(total.get("return_box")),
            )
            for total in body["taxes"]
        ),
        tax_total=_dec(body["tax_total"]),
        round_off=_dec(body["round_off"]),
        grand_total=_dec(body["grand_total"]),
        withholding=tuple(
            Withholding(
                section_code=item["section_code"], statute_ref=item["statute_ref"],
                payment_code=_opt(item.get("payment_code")), percent=_dec(item["percent"]), base=_dec(item["base"]),
                amount=_dec(item["amount"]), certificate_no=_opt(item.get("certificate_no")),
            )
            for item in body["withholding"]
        ),
        net_receivable=_dec(body["net_receivable"]),
        notes=tuple(body["notes"]),
    )
