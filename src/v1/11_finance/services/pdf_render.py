"""
Proforma invoice PDFs: an HTML page per document, drawn into a PDF by WeasyPrint. (Proposal and
quotation PDFs stay with the CRM, which keeps its own copy of this layout.)

The organization's default tax registration gives its legal name, address and GSTIN. When the
organization has uploaded letterhead images (kept by the CRM, read through `services/revenue_client.py`),
the top one is drawn at the head of every page and the bottom one at the foot, with the page number
under it; without them the heading is text only. A preview is marked "Draft" and never
stored; the copy the customer gets is rendered once, when the document is first sent.
"""

from dataclasses import dataclass
from datetime import date
from html import escape
from typing import Optional
import uuid

from anyio import to_thread
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.customer import Client
from models.tax_registration import OrgTaxRegistration
from schemas.invoice import InvoiceResponse
from services.tax_service import parse_address


@dataclass(frozen=True)
class LetterheadImage:
    """One image as a data URI, ready for an <img src>, and its shape (height ÷ width) for the page layout."""

    uri: str
    ratio: float


@dataclass(frozen=True)
class LetterheadImages:
    """The organization's top and bottom letterhead images (kept by the CRM); either may be missing."""

    header: Optional[LetterheadImage] = None
    footer: Optional[LetterheadImage] = None

    @classmethod
    def from_json(cls, body: Optional[dict]) -> Optional["LetterheadImages"]:
        if not body:
            return None

        def one(part: Optional[dict]) -> Optional[LetterheadImage]:
            if not part or not part.get("uri"):
                return None
            return LetterheadImage(uri=str(part["uri"]), ratio=float(part.get("ratio") or 0.0))

        images = cls(header=one(body.get("header")), footer=one(body.get("footer")))
        return images if images.header or images.footer else None


@dataclass(frozen=True)
class Party:
    """Who a document is from, or to: a name, address lines and a GSTIN."""

    name: str
    lines: tuple[str, ...] = ()
    gstin: Optional[str] = None


def _address_lines(raw: object) -> tuple[str, ...]:
    address = parse_address(raw)
    if not address:
        # Free text, as some customers' addresses are kept.
        text = raw.strip() if isinstance(raw, str) else ""
        return tuple(line.strip() for line in text.splitlines() if line.strip())
    place = " ".join(p for p in (address.get("city"), address.get("postal_code")) if p)
    region = ", ".join(p for p in (place, address.get("state")) if p)
    return tuple(p for p in (address.get("line1"), address.get("line2"), region) if p)


async def letterhead(session: AsyncSession, org_id: uuid.UUID, registration_id: Optional[uuid.UUID] = None) -> Optional[Party]:
    """The document's registration (a quotation's), else the default one active today; None if there is none."""
    chosen = await session.get(OrgTaxRegistration, registration_id) if registration_id else None
    if chosen is None or chosen.organization_id != org_id:
        rows = await session.execute(select(OrgTaxRegistration).where(OrgTaxRegistration.organization_id == org_id))
        active = [r for r in rows.scalars() if r.active_on(date.today())]
        chosen = next((r for r in active if r.is_default), active[0] if len(active) == 1 else None)
    if chosen is None:
        return None
    return Party(name=chosen.legal_name, lines=_address_lines(chosen.address), gstin=chosen.registration_no)


def customer(client: Client) -> Party:
    return Party(name=client.legal_name or client.name, lines=_address_lines(client.billing_address), gstin=client.gstin)


def _party_from_snapshot(snapshot: Optional[dict], fallback: Optional[Party]) -> Optional[Party]:
    """Use a frozen issue-time snapshot when available so reprinted tax documents stay immutable."""
    if not isinstance(snapshot, dict):
        return fallback
    name = snapshot.get("legal_name") or snapshot.get("name")
    if not name:
        return fallback
    raw_address = snapshot.get("address") if "address" in snapshot else snapshot.get("billing_address")
    lines = _address_lines(raw_address) if raw_address else (fallback.lines if fallback else ())
    gstin = snapshot.get("registration_no") or snapshot.get("gstin") or (fallback.gstin if fallback else None)
    return Party(name=str(name), lines=lines, gstin=str(gstin) if gstin else None)


def safe_pdf_filename(label: str, number: Optional[str]) -> str:
    """Keep Content-Disposition filenames safe when invoice numbers contain slashes (e.g. INV/2026-27/000001)."""
    cleaned = (
        (number or "draft")
        .replace("/", "-")
        .replace("\\", "-")
        .replace('"', "")
        .replace("\r", "")
        .replace("\n", "")
        .strip()
    )
    return f"{label} {cleaned or 'draft'}.pdf"


async def fetch_letterhead_images(org_id: uuid.UUID) -> Optional[LetterheadImages]:
    """The organization's letterhead images (kept by the CRM); none when unset or unreachable."""
    from services import revenue_client

    revenue = revenue_client.current()
    if revenue is None:
        return None
    return LetterheadImages.from_json(await revenue.letterhead_images(org_id))


_CURRENCY_SYMBOLS = {
    "INR": "₹",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
}


def _money(amount: float, currency: str) -> str:
    code = (currency or "").strip().upper()
    formatted = f"{abs(amount):,.2f}"
    sign = "-" if amount < 0 and formatted != "0.00" else ""
    symbol = _CURRENCY_SYMBOLS.get(code)
    if symbol:
        return f"{sign}{symbol}{formatted}"
    return f"{sign}{escape(code)} {formatted}".strip()


def _quantity(value: float) -> str:
    return f"{value:g}"


def _text(value: Optional[str]) -> str:
    """Paragraphs and line breaks kept, everything escaped."""
    blocks = [b.strip() for b in (value or "").split("\n\n") if b.strip()]
    return "".join(f"<p>{escape(b).replace(chr(10), '<br>')}</p>" for b in blocks)


def _party(label: str, party: Optional[Party]) -> str:
    if party is None:
        return ""
    lines = "".join(f"<div>{escape(line)}</div>" for line in party.lines)
    gstin = f'<div class="muted">GSTIN {escape(party.gstin)}</div>' if party.gstin else ""
    return f'<div class="party"><div class="label">{label}</div><strong>{escape(party.name)}</strong>{lines}{gstin}</div>'


STYLE = """
@page { size: A4; margin: 18mm 16mm 20mm; @bottom-right { content: "Page " counter(page) " of " counter(pages); font-size: 8pt; color: #64748b; } }
body { font-family: "DejaVu Sans", sans-serif; font-size: 9.5pt; color: #0f172a; line-height: 1.45; }
.head { display: flex; justify-content: space-between; border-bottom: 2px solid #0f172a; padding-bottom: 8px; margin-bottom: 14px; }
.head .org { font-size: 13pt; font-weight: bold; }
.head .doc { text-align: right; }
.head .doc .kind { font-size: 15pt; font-weight: bold; letter-spacing: 1px; }
.muted { color: #64748b; }
.parties { display: flex; gap: 24px; margin-bottom: 14px; }
.party { flex: 1; }
.label { font-size: 7.5pt; text-transform: uppercase; letter-spacing: .6px; color: #64748b; margin-bottom: 2px; }
h1 { font-size: 13pt; margin: 6px 0 10px; }
h2 { font-size: 10.5pt; margin: 16px 0 6px; border-bottom: 1px solid #cbd5e1; padding-bottom: 2px; }
p { margin: 0 0 6px; }
table { width: 100%; border-collapse: collapse; margin-top: 4px; }
th { text-align: left; font-size: 8pt; text-transform: uppercase; color: #475569; border-bottom: 1px solid #94a3b8; padding: 4px 6px; }
td { border-bottom: 1px solid #e2e8f0; padding: 5px 6px; vertical-align: top; }
td.num, th.num { text-align: right; white-space: nowrap; }
tr.total td { font-weight: bold; border-bottom: none; border-top: 1.5px solid #0f172a; }
.draft { position: fixed; top: 40%; left: 0; right: 0; text-align: center; font-size: 80pt; color: rgba(220, 38, 38, .12); transform: rotate(-30deg); font-weight: bold; }
.note { font-size: 8pt; color: #64748b; margin-top: 8px; }
.upi-box { display: inline-flex; align-items: center; gap: 12px; margin-top: 14px; padding: 8px 12px; border: 1px solid #cbd5e1; border-radius: 4px; page-break-inside: avoid; }
.upi-box img { width: 28mm; height: 28mm; display: block; }
.upi-box .upi-title { font-size: 8.5pt; font-weight: bold; color: #0f172a; margin-bottom: 2px; }
.upi-box .upi-id { font-size: 8.5pt; color: #334155; }
.upi-box .upi-amt { font-size: 9pt; font-weight: bold; color: #0f172a; margin-top: 2px; }
"""


# A4 with 15 mm side margins: each image spans the 180 mm text width (as on a Word letterhead) and keeps
# its shape, up to a height limit; the page margins grow to fit it. Values in mm.
TEXT_WIDTH = 180.0
MAX_HEADER = 45.0
MAX_FOOTER = 40.0
HEADER_TOP = 9.0  # from the page's top edge to the image
FOOTER_BOTTOM = 5.0  # from the page number to the page's bottom edge
PAGE_NO = 6.0  # the "Page 1 of 3" line under the footer image
GAP = 6.0  # between an image and the text


def _height(ratio: float, limit: float) -> float:
    return round(min(TEXT_WIDTH * ratio, limit), 1) or limit


def _letterhead(images: Optional[LetterheadImages]) -> tuple[str, str]:
    """The extra style and the running header/footer elements; empty without images."""
    if images is None:
        return "", ""
    style, parts = "", ""
    if images.header:
        height = _height(images.header.ratio, MAX_HEADER)
        style += (
            f"@page {{ margin-top: {HEADER_TOP + height + GAP}mm; margin-left: 15mm; margin-right: 15mm;"
            f" @top-center {{ content: element(lh-header); vertical-align: top; padding-top: {HEADER_TOP}mm; }} }}"
            ".lh-header { position: running(lh-header); }"
            f".lh-header img {{ display: block; width: {TEXT_WIDTH}mm; height: {height}mm; object-fit: contain; }}"
        )
        parts += f'<div class="lh-header"><img src="{escape(images.header.uri)}" alt=""></div>'
    if images.footer:
        height = _height(images.footer.ratio, MAX_FOOTER)
        style += (
            f"@page {{ margin-bottom: {FOOTER_BOTTOM + PAGE_NO + height + GAP}mm; margin-left: 15mm; margin-right: 15mm;"
            " @bottom-right { content: none; }"
            f" @bottom-center {{ content: element(lh-footer); vertical-align: bottom; padding-bottom: {FOOTER_BOTTOM}mm; }} }}"
            ".lh-footer { position: running(lh-footer); }"
            f".lh-footer img {{ display: block; width: {TEXT_WIDTH}mm; height: {height}mm; object-fit: contain; }}"
            f".lh-footer .page-no {{ height: {PAGE_NO}mm; padding-top: 1.5mm; text-align: center; font-size: 8pt; color: #64748b; }}"
            '.lh-footer .page-no::after { content: "Page " counter(page) " of " counter(pages); }'
        )
        parts += (
            f'<div class="lh-footer"><img src="{escape(images.footer.uri)}" alt=""><div class="page-no"></div></div>'
        )
    return style, parts


def _page(title: str, body: str, draft: bool, images: Optional[LetterheadImages] = None, watermark: Optional[str] = None) -> str:
    label = watermark or ("DRAFT" if draft else None)
    mark = f'<div class="draft">{escape(label)}</div>' if label else ""
    style, parts = _letterhead(images)
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{escape(title)}</title>'
        f"<style>{STYLE}{style}</style></head><body>{parts}{mark}{body}</body></html>"
    )


def _head(org: Optional[Party], kind: str, number: str, dated: Optional[date], show_org: bool = True) -> str:
    # With a letterhead image on top, the image names the company; the "From" block still gives the legal name.
    org_name = escape(org.name) if org and show_org else ""
    when = f"<div>Date: {dated:%d %b %Y}</div>" if dated else ""
    return (
        f'<div class="head"><div class="org">{org_name}</div>'
        f'<div class="doc"><div class="kind">{kind}</div><div>{escape(number)}</div>{when}</div></div>'
    )


def customer_po_line(number: Optional[str], dated: Optional[date]) -> str:
    """ "PO No. 4500012 dated 02 Dec 2026": the customer's order the document bills against (B4)."""
    if not number:
        return ""
    when = f" dated {dated:%d %b %Y}" if dated else ""
    return f"<p>PO No. {escape(number)}{when}</p>"


def proforma_html(
    org: Optional[Party],
    to: Party,
    invoice: InvoiceResponse,
    dated: Optional[date],
    draft: bool,
    images: Optional[LetterheadImages] = None,
) -> str:
    """A proforma invoice: what the customer will be billed, with its taxes shown, and plainly not a tax invoice."""
    number = invoice.invoice_no or ""
    currency = invoice.currency
    rows = "".join(
        f"<tr><td>{escape(line.description or '')}</td>"
        f'<td class="num">{_quantity(line.quantity)}</td>'
        f'<td class="num">{_money(line.unit_price.amount, currency)}</td>'
        f'<td class="num">{_money(line.taxable_value.amount, currency)}</td>'
        f'<td class="num">{line.gst_rate:g}%</td>'
        f'<td class="num">{_money(line.line_total.amount, currency)}</td></tr>'
        for line in invoice.lines
    )
    totals = invoice.totals
    tax_rows = "".join(
        f'<tr><td colspan="5">{escape(t.label)} ({t.rate:g}%)</td><td class="num">{_money(t.amount.amount, currency)}</td></tr>'
        for t in totals.taxes
    )
    round_off = (
        f'<tr><td colspan="5">Round off</td><td class="num">{_money(totals.round_off.amount, currency)}</td></tr>'
        if totals.round_off and totals.round_off.amount
        else ""
    )
    due = f"<p>Payment requested by {invoice.due_date:%d %b %Y}.</p>" if invoice.due_date else ""
    body = (
        _head(org, "PROFORMA INVOICE", number, dated, show_org=not (images and images.header))
        + f'<div class="parties">{_party("From", org)}{_party("Bill to", to)}</div>'
        + customer_po_line(invoice.customer_po_number, invoice.customer_po_date)
        + '<table><thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Rate</th>'
        '<th class="num">Taxable</th><th class="num">Tax</th><th class="num">Amount</th></tr></thead>'
        f"<tbody>{rows}"
        f'<tr><td colspan="5">Taxable value</td><td class="num">{_money(totals.taxable_total.amount, currency)}</td></tr>'
        f"{tax_rows}{round_off}"
        f'<tr class="total"><td colspan="5">Total</td><td class="num">{_money(totals.grand_total.amount, currency)}</td></tr>'
        "</tbody></table>"
        + due
        + '<p class="note">This is a proforma invoice, not a tax invoice. A tax invoice will follow.</p>'
    )
    return _page(f"Proforma invoice {number}", body, draft, images)


_INVOICE_HEADINGS = {
    "tax_invoice": ("TAX INVOICE", "Tax invoice", "This is a computer-generated tax invoice."),
    "credit_note": ("CREDIT NOTE", "Credit note", "This is a computer-generated credit note."),
    "debit_note": ("DEBIT NOTE", "Debit note", "This is a computer-generated debit note."),
}


def _upi_block(upi_qr) -> str:
    """Compact UPI scan-to-pay block for open INR invoices and statements."""
    if upi_qr is None:
        return ""
    return (
        '<div class="upi-box">'
        f'<img src="{escape(upi_qr.qr_data_uri)}" alt="UPI QR">'
        '<div>'
        '<div class="upi-title">Scan to pay via UPI</div>'
        f'<div class="upi-id">{escape(upi_qr.upi_id)}</div>'
        f'<div class="upi-amt">{_money(float(upi_qr.amount), "INR")}</div>'
        '</div></div>'
    )


def invoice_html(
    org: Optional[Party],
    to: Party,
    invoice: InvoiceResponse,
    images: Optional[LetterheadImages] = None,
    original_invoice_no: Optional[str] = None,
    upi_qr=None,
) -> str:
    """Render a tax invoice, credit note, or debit note with the organization's letterhead."""
    heading, title_label, footer_note = _INVOICE_HEADINGS.get(
        invoice.doc_type,
        ("TAX INVOICE", "Tax invoice", "This is a computer-generated tax invoice."),
    )
    from_party = _party_from_snapshot(invoice.supplier_snapshot, org)
    to_party = _party_from_snapshot(invoice.client_snapshot, to) or to
    number = invoice.invoice_no or "DRAFT"
    currency = invoice.currency
    dated = invoice.issue_date or invoice.tax_point_date

    has_discount = any((line.discount and line.discount.amount) for line in invoice.lines)
    colspan = 6 if has_discount else 5
    rows_parts = []
    for line in invoice.lines:
        sac = f'<div class="muted" style="font-size:8pt;">HSN/SAC {escape(line.sac_code)}</div>' if line.sac_code else ""
        disc_cell = (
            f'<td class="num">{_money(float(line.discount.amount), currency)}</td>'
            if has_discount
            else ""
        )
        rows_parts.append(
            f"<tr><td>{escape(line.description or '')}{sac}</td>"
            f'<td class="num">{_quantity(line.quantity)}</td>'
            f'<td class="num">{_money(float(line.unit_price.amount), currency)}</td>'
            f"{disc_cell}"
            f'<td class="num">{_money(float(line.taxable_value.amount), currency)}</td>'
            f'<td class="num">{line.gst_rate:g}%</td>'
            f'<td class="num">{_money(float(line.line_total.amount), currency)}</td></tr>'
        )
    rows = "".join(rows_parts)

    totals = invoice.totals
    tax_rows = "".join(
        f'<tr><td colspan="{colspan}">{escape(t.label)} ({t.rate:g}%)</td><td class="num">{_money(float(t.amount.amount), currency)}</td></tr>'
        for t in totals.taxes
    )
    round_off = (
        f'<tr><td colspan="{colspan}">Round off</td><td class="num">{_money(float(totals.round_off.amount), currency)}</td></tr>'
        if totals.round_off and totals.round_off.amount
        else ""
    )

    is_payable = invoice.doc_type in ("tax_invoice", "debit_note")
    is_issued = invoice.status not in ("draft", "pending_approval")
    settlement_rows = ""
    if is_payable and is_issued:
        settled = float(invoice.amount_settled.amount) if invoice.amount_settled else 0.0
        balance = float(invoice.balance_due.amount) if invoice.balance_due else 0.0
        if settled > 0:
            settlement_rows += (
                f'<tr><td colspan="{colspan}">Amount settled</td>'
                f'<td class="num">{_money(settled, currency)}</td></tr>'
            )
        settlement_rows += (
            f'<tr><td colspan="{colspan}"><strong>Balance due</strong></td>'
            f'<td class="num"><strong>{_money(balance, currency)}</strong></td></tr>'
        )

    meta_parts = []
    if invoice.place_of_supply:
        meta_parts.append(f"<span>Place of supply: {escape(invoice.place_of_supply)}</span>")
    if is_payable and invoice.due_date:
        meta_parts.append(f"<span>Due date: {invoice.due_date:%d %b %Y}</span>")
    if invoice.service_period_start and invoice.service_period_end:
        meta_parts.append(
            f"<span>Service period: {invoice.service_period_start:%d %b %Y} – {invoice.service_period_end:%d %b %Y}</span>"
        )
    if original_invoice_no:
        meta_parts.append(f"<span>Original invoice: {escape(original_invoice_no)}</span>")
    if invoice.note_reason:
        meta_parts.append(f"<span>Reason: {escape(invoice.note_reason.replace('_', ' ').title())}</span>")
    meta_html = (
        f'<p class="muted" style="font-size:8.5pt;">{" &nbsp;|&nbsp; ".join(meta_parts)}</p>'
        if meta_parts
        else ""
    )

    discount_header = '<th class="num">Discount</th>' if has_discount else ""
    notes_html = "".join(f'<p class="note">{escape(n)}</p>' for n in invoice.tax_notes if n)

    watermark = None
    if invoice.status in ("draft", "pending_approval"):
        watermark = "DRAFT"
    elif invoice.status == "cancelled":
        watermark = "CANCELLED"

    body = (
        _head(from_party, heading, number, dated, show_org=not (images and images.header))
        + f'<div class="parties">{_party("From", from_party)}{_party("Bill to", to_party)}</div>'
        + meta_html
        + customer_po_line(invoice.customer_po_number, invoice.customer_po_date)
        + '<table><thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Rate</th>'
        f"{discount_header}"
        '<th class="num">Taxable</th><th class="num">Tax</th><th class="num">Amount</th></tr></thead>'
        f"<tbody>{rows}"
        f'<tr><td colspan="{colspan}">Taxable value</td><td class="num">{_money(float(totals.taxable_total.amount), currency)}</td></tr>'
        f"{tax_rows}{round_off}"
        f'<tr class="total"><td colspan="{colspan}">Total</td><td class="num">{_money(float(totals.grand_total.amount), currency)}</td></tr>'
        f"{settlement_rows}"
        "</tbody></table>"
        + notes_html
        + _upi_block(upi_qr)
        + f'<p class="note">{escape(footer_note)}</p>'
    )
    return _page(f"{title_label} {number}", body, draft=False, images=images, watermark=watermark)


def statement_html(
    org: Optional[Party],
    to: Party,
    statement,
    images: Optional[LetterheadImages] = None,
    upi_qr=None,
) -> str:
    """A customer statement of account: opening balance, dated transactions, closing balance and ageing."""
    currency = statement.currency
    period_label = f"{statement.from_date:%d %b %Y} to {statement.to_date:%d %b %Y}"
    rows = [
        f'<tr><td>{statement.from_date:%d %b %Y}</td><td>Opening balance</td><td></td>'
        f'<td class="num"></td><td class="num"></td>'
        f'<td class="num">{_money(float(statement.opening_balance), currency)}</td></tr>'
    ]
    for line in statement.lines:
        rows.append(
            f'<tr><td>{line.date:%d %b %Y}</td>'
            f'<td>{escape(line.description)}</td>'
            f'<td>{escape(line.reference or "")}</td>'
            f'<td class="num">{_money(float(line.debit), currency) if line.debit else ""}</td>'
            f'<td class="num">{_money(float(line.credit), currency) if line.credit else ""}</td>'
            f'<td class="num">{_money(float(line.balance), currency)}</td></tr>'
        )
    rows.append(
        f'<tr class="total"><td colspan="3">Closing balance ({period_label})</td>'
        f'<td class="num">{_money(float(statement.total_debits), currency)}</td>'
        f'<td class="num">{_money(float(statement.total_credits), currency)}</td>'
        f'<td class="num">{_money(float(statement.closing_balance), currency)}</td></tr>'
    )
    ageing_headers = "".join(f'<th class="num">{escape(b.label)}</th>' for b in statement.aging)
    ageing_cells = "".join(f'<td class="num">{_money(float(b.amount), currency)}</td>' for b in statement.aging)
    reconcile_rows = (
        f'<tr><td>Open invoices (ageing total)</td><td class="num">{_money(float(statement.aging_total), currency)}</td></tr>'
        f'<tr><td>Unapplied credits</td><td class="num">{_money(-float(statement.unapplied_credits), currency) if statement.unapplied_credits else _money(0.0, currency)}</td></tr>'
        f'<tr class="total"><td>Closing balance</td><td class="num">{_money(float(statement.closing_balance), currency)}</td></tr>'
    )
    body = (
        _head(org, "STATEMENT OF ACCOUNT", period_label, statement.to_date, show_org=not (images and images.header))
        + f'<div class="parties">{_party("From", org)}{_party("To", to)}</div>'
        + f'<p class="muted">Currency: {escape(currency)}</p>'
        + '<table><thead><tr><th>Date</th><th>Description</th><th>Reference</th>'
        '<th class="num">Charges</th><th class="num">Payments / Credits</th><th class="num">Balance</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        + '<h2>Ageing as of ' + f'{statement.to_date:%d %b %Y}' + '</h2>'
        + f'<table><thead><tr>{ageing_headers}</tr></thead><tbody><tr>{ageing_cells}</tr></tbody></table>'
        + f'<table><tbody>{reconcile_rows}</tbody></table>'
        + _upi_block(upi_qr)
        + '<p class="note">Proformas, drafts and cancelled invoices are excluded. Amounts in other currencies are not converted.</p>'
    )
    return _page(f"Statement of account - {to.name}", body, draft=False, images=images)


def _write_pdf(html: str) -> bytes:
    # Imported here: WeasyPrint loads Pango when imported, which only the PDF routes need.
    from weasyprint import HTML

    return HTML(string=html).write_pdf()


async def to_pdf(html: str) -> bytes:
    """Drawing a PDF takes a moment of CPU: off the event loop."""
    return await to_thread.run_sync(_write_pdf, html)
