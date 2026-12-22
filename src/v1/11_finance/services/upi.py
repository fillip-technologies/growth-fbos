"""UPI deep-link URI and QR code helpers (Money plan phase 7, step 7.3)."""
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Optional
from urllib.parse import quote, urlencode

from finance.money import ZERO, round_money

_UPI_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,}@[A-Za-z0-9.-]{2,}$")


@dataclass(frozen=True)
class UpiQr:
    upi_id: str
    uri: str
    qr_data_uri: str
    amount: Decimal


def normalize_upi_id(value: Optional[str]) -> Optional[str]:
    """Strip a UPI ID; empty clears it to None. Raise ValueError when malformed."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _UPI_ID_RE.match(cleaned):
        raise ValueError("Enter a valid UPI ID (for example, name@bank).")
    return cleaned


def build_upi_uri(
    upi_id: Optional[str],
    payee_name: Optional[str],
    amount: Optional[Decimal],
    currency: str,
    *,
    note: Optional[str] = None,
    reference: Optional[str] = None,
) -> Optional[str]:
    """Build an NPCI `upi://pay` URI for a positive INR amount; return None otherwise."""
    pa = (upi_id or "").strip()
    if not pa:
        return None
    if (currency or "").strip().upper() != "INR":
        return None
    if amount is None:
        return None
    rounded = round_money(amount, "INR")
    if rounded <= ZERO:
        return None

    params: dict[str, str] = {"pa": pa}
    pn = (payee_name or "").strip()
    if pn:
        params["pn"] = pn[:80]
    params["am"] = f"{rounded:.2f}"
    params["cu"] = "INR"
    tn = (note or "").strip()
    if tn:
        params["tn"] = tn[:50]
    tr = (reference or "").strip()
    if tr:
        params["tr"] = tr[:35]

    return f"upi://pay?{urlencode(params, quote_via=quote)}"


def make_upi_qr(
    upi_id: Optional[str],
    payee_name: Optional[str],
    amount: Optional[Decimal],
    currency: str,
    *,
    note: Optional[str] = None,
    reference: Optional[str] = None,
    scale: int = 3,
) -> Optional[UpiQr]:
    """Build a scannable SVG data-URI QR for a positive INR balance due."""
    import segno

    uri = build_upi_uri(upi_id, payee_name, amount, currency, note=note, reference=reference)
    if uri is None or not upi_id or amount is None:
        return None
    qr_svg = segno.make(uri, error="M").svg_data_uri(scale=scale, border=2)
    return UpiQr(
        upi_id=upi_id.strip(),
        uri=uri,
        qr_data_uri=qr_svg,
        amount=round_money(amount, "INR"),
    )
