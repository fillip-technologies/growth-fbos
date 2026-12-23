"""
GSTR-1: the month's outward supplies for one GSTIN, as the file the GST portal takes.

Format: GSTN "GSTR1 - Save GSTR1 data" request payload, version v4.1 (published 04-02-2025),
https://developer.gst.gov.in/apiportal/taxpayer/returns -> View API List -> GSTR1 - Save GSTR1 data -> v4.1.
Its JSON schema is `tests/fixtures/gstr1_save_v4.1.schema.json`; the tests check our file against it.
v5.0 (23-02-2026) is listed there without a published request schema (checked 2026-12-23).
Document natures are table 1.1.2 A of the same page's attribute sheet.

B2C large is an inter-state invoice to an unregistered buyer above Rs 1 lakh from the August 2024
return (Returns Offline Tool manual, tutorial.gst.gov.in/downloads/invoiceuploadofflineutility.pdf).
Table 12 is split into hsn_b2b and hsn_b2c from February 2025.

Not covered: e-commerce operators, advances (tables 11A/11B) and amendments of earlier returns.
"""
from collections import defaultdict
from decimal import Decimal
import re
from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from schemas.tax_filing import Gstr1Section, Gstr1Summary
from services import gst_documents
from services.gst_documents import AMOUNTS, ReturnDocument, add_amounts

B2C_LARGE_ABOVE = Decimal("100000")
NATURE = {"tax_invoice": 1, "debit_note": 4, "credit_note": 5}
SECTIONS = (
    ("b2b", "B2B invoices (4)"), ("b2cl", "B2C large invoices (5)"), ("b2cs", "B2C others (7)"),
    ("cdnr", "Notes to registered buyers (9B)"), ("cdnur", "Notes to unregistered buyers (9B)"),
    ("exp", "Exports (6A)"), ("nil", "Nil-rated, exempt and non-GST (8)"),
    ("hsn_b2b", "HSN summary, B2B (12)"), ("hsn_b2c", "HSN summary, B2C (12)"), ("doc_issue", "Documents issued (13)"),
)


def _n(value: Decimal) -> float:
    return float(value)


def _date(day) -> str:
    return day.strftime("%d-%m-%Y")


def _detail(amounts: dict, rate: Decimal, *keys: str) -> dict:
    return {"rt": _n(rate), **{key: _n(amounts.get(key, Decimal(0))) for key in keys}}


def _items(document: ReturnDocument, inter: bool) -> list[dict]:
    keys = ("txval", "iamt", "csamt") if inter else ("txval", "camt", "samt", "csamt")
    return [
        {"num": number, "itm_det": _detail(amounts, rate, *keys)}
        for number, (rate, amounts) in enumerate(sorted(document.rates.items()), start=1)
    ]


def _is_large(inter_state: bool, value: Decimal) -> bool:
    return inter_state and value > B2C_LARGE_ABOVE


def _unregistered_note_type(document: ReturnDocument) -> Optional[str]:
    """CDNUR's type, or None when the note is netted into B2C others instead."""
    if document.export:
        return "EXPWP" if any(a["iamt"] for a in document.rates.values()) else "EXPWOP"
    original = document.original
    if original is not None and _is_large(original.supply_type == "inter_state", Decimal(str(original.grand_total)) * Decimal(str(original.exchange_rate or 1))):
        return "B2CL"
    return None


def _doc_issue(documents: list[ReturnDocument], warnings: list[str]) -> list[dict]:
    series: dict[tuple[int, str], list[tuple[int, str]]] = defaultdict(list)
    for document in documents:
        prefix, digits = re.fullmatch(r"(.*?)(\d*)", document.number).groups()
        series[(NATURE[document.doc_type], prefix)].append((int(digits or 0), document.number))
    natures: dict[int, list[dict]] = defaultdict(list)
    for (nature, _prefix), numbers in sorted(series.items()):
        numbers.sort()
        if numbers[-1][0] - numbers[0][0] + 1 != len(numbers):
            warnings.append(f"Numbers are missing between {numbers[0][1]} and {numbers[-1][1]}: check table 13.")
        rows = natures[nature]
        rows.append({
            "num": len(rows) + 1, "from": numbers[0][1], "to": numbers[-1][1],
            "totnum": len(numbers), "cancel": 0, "net_issue": len(numbers),
        })
    return [{"doc_num": nature, "docs": rows} for nature, rows in sorted(natures.items())]


def build(documents: list[ReturnDocument], gstin: str, period_mmyyyy: str, warnings: list[str]) -> dict:
    """The portal's payload; sections with nothing in them are left out."""
    b2b: dict[str, list] = defaultdict(list)
    cdnr: dict[str, list] = defaultdict(list)
    b2cl: dict[str, list] = defaultdict(list)
    exp: dict[str, list] = defaultdict(list)
    cdnur: list[dict] = []
    b2cs: dict[tuple, dict] = {}
    nil: dict[str, dict] = {}
    hsn: dict[str, dict] = {"hsn_b2b": {}, "hsn_b2c": {}}

    for document in documents:
        sign = document.sign
        for row in document.hsn:
            table = hsn["hsn_b2b" if document.ctin else "hsn_b2c"]
            total = table.setdefault((row.hsn, row.uqc, row.rate), {"qty": Decimal(0)})
            total["qty"] += sign * row.qty
            add_amounts(total, row.amounts, sign)
        for treatment, value in document.untaxed.items():
            supply = ("INTR" if document.inter_state else "INTRA") + ("B2B" if document.ctin else "B2C")
            bucket = nil.setdefault(supply, dict.fromkeys(("nil_rated", "exempt", "non_taxable"), Decimal(0)))
            bucket[treatment] += sign * value
        if not document.rates:
            continue

        flag = "Y" if document.reverse_charge else "N"
        note_type = "C" if document.doc_type == "credit_note" else "D"
        is_note = document.doc_type != "tax_invoice"
        if document.ctin:
            body = {
                "val": _n(document.value), "pos": document.pos, "rchrg": flag, "inv_typ": document.inv_typ,
                "itms": _items(document, document.inter_state),
            }
            if is_note:
                cdnr[document.ctin].append({"ntty": note_type, "nt_num": document.number, "nt_dt": _date(document.day), **body})
            else:
                b2b[document.ctin].append({"inum": document.number, "idt": _date(document.day), **body})
            continue

        unregistered = _unregistered_note_type(document) if is_note else None
        if unregistered:
            note = {
                "typ": unregistered, "ntty": note_type, "nt_num": document.number, "nt_dt": _date(document.day),
                "val": _n(document.value), "itms": _items(document, True),
            }
            if unregistered == "B2CL":
                note["pos"] = document.pos
            cdnur.append(note)
        elif document.export:
            paid = any(a["iamt"] for a in document.rates.values())
            exp["WPAY" if paid else "WOPAY"].append({
                "inum": document.number, "idt": _date(document.day), "val": _n(document.value),
                "itms": [_detail(a, rate, "txval", "iamt", "csamt") for rate, a in sorted(document.rates.items())],
            })
        elif not is_note and _is_large(document.inter_state, document.value):
            b2cl[document.pos].append({
                "inum": document.number, "idt": _date(document.day), "val": _n(document.value),
                "itms": _items(document, True),
            })
        else:
            for rate, amounts in document.rates.items():
                add_amounts(b2cs.setdefault((document.inter_state, document.pos, rate), {}), amounts, sign)

    payload: dict = {"gstin": gstin, "fp": period_mmyyyy}
    if b2b:
        payload["b2b"] = [{"ctin": ctin, "inv": rows} for ctin, rows in sorted(b2b.items())]
    if b2cl:
        payload["b2cl"] = [{"pos": pos, "inv": rows} for pos, rows in sorted(b2cl.items())]
    if b2cs:
        payload["b2cs"] = [
            {
                "sply_ty": "INTER" if inter else "INTRA", "typ": "OE", "pos": pos,
                **_detail(amounts, rate, "txval", *(("iamt",) if inter else ("camt", "samt")), "csamt"),
            }
            for (inter, pos, rate), amounts in sorted(b2cs.items())
        ]
    if cdnr:
        payload["cdnr"] = [{"ctin": ctin, "nt": rows} for ctin, rows in sorted(cdnr.items())]
    if cdnur:
        payload["cdnur"] = cdnur
    if exp:
        payload["exp"] = [{"exp_typ": kind, "inv": rows} for kind, rows in sorted(exp.items())]
    if nil:
        payload["nil"] = {"inv": [
            {"sply_ty": supply, "nil_amt": _n(v["nil_rated"]), "expt_amt": _n(v["exempt"]), "ngsup_amt": _n(v["non_taxable"])}
            for supply, v in sorted(nil.items())
        ]}
    if any(hsn.values()):
        payload["hsn"] = {
            table: [
                {
                    "num": number, "hsn_sc": code, "uqc": uqc, "qty": _n(total["qty"]), "rt": _n(rate),
                    **{key: _n(total.get(key, Decimal(0))) for key in AMOUNTS},
                }
                for number, ((code, uqc, rate), total) in enumerate(sorted(rows.items()), start=1)
            ]
            for table, rows in hsn.items() if rows
        }
    if documents:
        payload["doc_issue"] = {"doc_det": _doc_issue(documents, warnings)}
    return payload


async def gstr1(session: AsyncSession, org_id: uuid.UUID, gstin: str, period: str) -> tuple[dict, list[str]]:
    start, end = gst_documents.period_bounds(period)
    registration = await gst_documents.registration(session, org_id, gstin)
    documents, warnings = await gst_documents.load_documents(session, org_id, registration.registration_no, start, end)
    return build(documents, registration.registration_no, start.strftime("%m%Y"), warnings), warnings


def section_rows(payload: dict) -> dict[str, list[dict]]:
    """Each section as flat rows, one per document and rate: what the workbook and the summary list."""
    rows: dict[str, list[dict]] = defaultdict(list)
    for key, party, inner in (("b2b", "ctin", "inv"), ("b2cl", "pos", "inv"), ("cdnr", "ctin", "nt"), ("exp", "exp_typ", "inv")):
        for group in payload.get(key, []):
            for document in group[inner]:
                head = {party: group[party], **{k: v for k, v in document.items() if k != "itms"}}
                rows[key] += [{**head, **item.get("itm_det", item)} for item in document["itms"]]
    for note in payload.get("cdnur", []):
        head = {k: v for k, v in note.items() if k != "itms"}
        rows["cdnur"] += [{**head, **item["itm_det"]} for item in note["itms"]]
    rows["b2cs"] = payload.get("b2cs", [])
    rows["nil"] = payload.get("nil", {}).get("inv", [])
    for table in ("hsn_b2b", "hsn_b2c"):
        rows[table] = payload.get("hsn", {}).get(table, [])
    rows["doc_issue"] = [
        {"doc_num": nature["doc_num"], **row} for nature in payload.get("doc_issue", {}).get("doc_det", []) for row in nature["docs"]
    ]
    return rows


def summarise(payload: dict, period: str, warnings: list[str]) -> Gstr1Summary:
    rows = section_rows(payload)
    sections = []
    for key, label in SECTIONS:
        entries = rows.get(key, [])
        if key in ("b2b", "b2cl", "exp", "cdnr", "cdnur"):
            count = len({row.get("inum") or row.get("nt_num") for row in entries})
        elif key == "doc_issue":
            count = sum(row["net_issue"] for row in entries)
        else:
            count = len(entries)

        def total(*names: str) -> Decimal:
            return sum((Decimal(str(row.get(name, 0))) for row in entries for name in names), Decimal("0.00"))

        sections.append(Gstr1Section(
            key=key, label=label, count=count,
            taxable_value=total("txval", "nil_amt", "expt_amt", "ngsup_amt"),
            igst=total("iamt"), cgst=total("camt"), sgst=total("samt"), cess=total("csamt"),
        ))
    return Gstr1Summary(gstin=payload["gstin"], period=period, sections=sections, warnings=warnings)
