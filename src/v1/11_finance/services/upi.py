"""UPI deep-link URI and QR code helpers (Money plan phase 7, step 7.3)."""
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Optional
from urllib.parse import quote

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
) -> Optional[str]:
    """Build a plain NPCI `upi://pay` URI for a positive INR amount; return None otherwise."""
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

    # Keep `@` literal in the UPI ID (`pa=fillip@okicici`); use `%20` for spaces elsewhere.
    parts = [f"pa={quote(pa, safe='@')}"]
    pn = (payee_name or "").strip()
    if pn:
        parts.append(f"pn={quote(pn[:80], safe='')}")
    parts.append(f"am={rounded:.2f}")
    parts.append("cu=INR")
    tn = (note or "").strip()
    if tn:
        parts.append(f"tn={quote(tn[:50], safe='')}")

    return f"upi://pay?{'&'.join(parts)}"


def make_upi_qr(
    upi_id: Optional[str],
    payee_name: Optional[str],
    amount: Optional[Decimal],
    currency: str,
    *,
    note: Optional[str] = None,
    scale: int = 3,
) -> Optional[UpiQr]:
    """Build a scannable SVG data-URI QR for a positive INR amount payable."""
    import segno

    uri = build_upi_uri(upi_id, payee_name, amount, currency, note=note)
    if uri is None or not upi_id or amount is None:
        return None
    qr_svg = segno.make(uri, error="M").svg_data_uri(scale=scale, border=2)
    return UpiQr(
        upi_id=upi_id.strip(),
        uri=uri,
        qr_data_uri=qr_svg,
        amount=round_money(amount, "INR"),
    )
