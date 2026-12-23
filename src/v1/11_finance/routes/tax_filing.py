"""Tax returns: the figures and files an organization files, one GSTIN and month at a time."""
import json

from fastapi import APIRouter, Depends, Query, Response

from dependencies import DatabaseSession, OrgId, require_permission
import permissions
from schemas.tax_filing import Gstr1Summary
from services import gst_returns, return_workbook

router = APIRouter(prefix="/tax-filing", tags=["tax filing"])

CAN_READ = Depends(require_permission(permissions.TAX_READ))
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
