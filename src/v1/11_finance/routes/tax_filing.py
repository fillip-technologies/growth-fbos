"""Tax returns: the figures and files an organization files, one GSTIN and month at a time."""
import json
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from models.gst_setoff import GstSetoff
from schemas.tax_filing import GstSetoffCreate, GstSetoffResponse, Gstr1Summary, Gstr3bSummary
from services import gst_returns, gst_setoff, gstr3b, return_workbook, tds_return

router = APIRouter(prefix="/tax-filing", tags=["tax filing"])

CAN_READ = Depends(require_permission(permissions.TAX_READ))
CAN_SET_OFF = Depends(require_permission(permissions.STATUTORY_WRITE))
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _download(content: bytes, media_type: str, filename: str) -> Response:
    return Response(content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/gstr1", response_model=Gstr1Summary, dependencies=[CAN_READ], summary="GSTR-1 figures for a month")
async def get_gstr1(
    session: DatabaseSession, org_id: OrgId, gstin: str = Query(...), period: str = Query(..., description="YYYY-MM"),
) -> Gstr1Summary:
    payload, warnings = await gst_returns.gstr1(session, org_id, gstin, period)
    return gst_returns.summarise(payload, period, warnings)


@router.get("/gstr1.json", dependencies=[CAN_READ], summary="GSTR-1 file for the GST portal")
async def get_gstr1_json(
    session: DatabaseSession, org_id: OrgId, gstin: str = Query(...), period: str = Query(..., description="YYYY-MM"),
) -> Response:
    payload, _warnings = await gst_returns.gstr1(session, org_id, gstin, period)
    content = json.dumps(payload, separators=(",", ":")).encode()
    return _download(content, "application/json", f"GSTR1_{payload['gstin']}_{payload['fp']}.json")


@router.get("/gstr1.xlsx", dependencies=[CAN_READ], summary="GSTR-1 workbook for checking")
async def get_gstr1_xlsx(
    session: DatabaseSession, org_id: OrgId, gstin: str = Query(...), period: str = Query(..., description="YYYY-MM"),
) -> Response:
    payload, warnings = await gst_returns.gstr1(session, org_id, gstin, period)
    rows = gst_returns.section_rows(payload)
    sheets = [(key, rows.get(key, [])) for key, _label in gst_returns.SECTIONS]
    sheets.append(("to check", [{"warning": text} for text in warnings]))
    return _download(return_workbook.build(sheets), XLSX, f"GSTR1_{payload['gstin']}_{payload['fp']}.xlsx")


_HEADS = {"iamt": "igst", "camt": "cgst", "samt": "sgst", "csamt": "cess"}


def _setoff(row: GstSetoff) -> GstSetoffResponse:
    detail = row.detail

    def amounts(key: str) -> dict:
        return {name: detail[key][head] for head, name in _HEADS.items()}

    warnings = [
        f"{_HEADS[head].upper()} for the month is {value}: credit notes are more than invoices. "
        "It was not set off or carried forward, so adjust it in a later month by hand."
        for head, value in detail.get("negative_liability", {}).items()
    ]
    return GstSetoffResponse(
        warnings=warnings,
        id=row.id, gstin=row.gstin, period=row.period, cash_payable=row.cash_payable, created_at=row.created_at,
        used=[{"paid_from": _HEADS[u["from"]], "towards": _HEADS[u["to"]], "amount": u["amount"]} for u in detail["used"]],
        **{key: amounts(key) for key in ("liability", "reverse_charge", "opening_credit", "month_credit", "cash", "carried_forward")},
    )


@router.get("/gstr3b", response_model=Gstr3bSummary, dependencies=[CAN_READ], summary="GSTR-3B figures for a month")
async def get_gstr3b(
    session: DatabaseSession, org_id: OrgId, gstin: str = Query(...), period: str = Query(..., description="YYYY-MM"),
) -> Gstr3bSummary:
    body, warnings = await gstr3b.gstr3b(session, org_id, gstin, period)
    setoff = await gst_setoff.find(session, org_id, body["gstin"], period)
    return Gstr3bSummary(
        gstin=body["gstin"], period=period, rows=gstr3b.summary_rows(body), warnings=warnings,
        setoff=_setoff(setoff) if setoff else None,
    )


@router.get("/gstr3b.json", dependencies=[CAN_READ], summary="GSTR-3B file")
async def get_gstr3b_json(
    session: DatabaseSession, org_id: OrgId, gstin: str = Query(...), period: str = Query(..., description="YYYY-MM"),
) -> Response:
    body, _warnings = await gstr3b.gstr3b(session, org_id, gstin, period)
    content = json.dumps(body, separators=(",", ":")).encode()
    return _download(content, "application/json", f"GSTR3B_{body['gstin']}_{body['ret_period']}.json")


@router.post(
    "/gst-setoff", response_model=GstSetoffResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_SET_OFF],
    summary="Set a month's input tax credit off against its GST and post the journal",
)
async def create_gst_setoff(
    payload: GstSetoffCreate, response: Response, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> GstSetoffResponse:
    opening = payload.opening_credit
    row, created = await gst_setoff.create(
        session, org_id, user_id, payload.gstin, payload.period,
        {"iamt": opening.igst, "camt": opening.cgst, "samt": opening.sgst, "csamt": opening.cess} if opening else None,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return _setoff(row)


@router.delete("/gst-setoff/{setoff_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_SET_OFF])
async def delete_gst_setoff(setoff_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId) -> Response:
    await gst_setoff.delete(session, org_id, user_id, setoff_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/26q", dependencies=[CAN_READ], summary="Quarterly TDS worksheet (Form 140; Form 26Q before FY 2026-27)")
async def get_tds_return(
    session: DatabaseSession, org_id: OrgId, quarter: str = Query(..., description="FY-Qn, such as 2026-27-Q1"),
) -> Response:
    form, sheets = await tds_return.build(session, org_id, quarter)
    return _download(return_workbook.build(sheets), XLSX, f"Form{form}_{quarter}.xlsx")
