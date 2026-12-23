"""Exporting the books: a Tally XML zip or a Zoho Books CSV, and the list of past exports."""
from datetime import datetime, timezone
import uuid

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select

from dependencies import DatabaseSession, OrgId, UserId, require_permission
from models.accounting import AccountingExport
import permissions
from schemas.exports import ExportCreate, ExportRun
from services import accounting_export

router = APIRouter(prefix="/exports", tags=["exports"])

CAN_READ = Depends(require_permission(permissions.LEDGER_READ))
TARGETS = {
    "tally": (accounting_export.tally_zip, "application/zip", "zip"),
    "zoho": (accounting_export.zoho_csv, "text/csv; charset=utf-8", "csv"),
}


@router.get("", response_model=list[ExportRun], dependencies=[CAN_READ], summary="The latest 100 exports")
async def list_exports(session: DatabaseSession, org_id: OrgId) -> list[ExportRun]:
    rows = (await session.execute(select(AccountingExport).where(
        AccountingExport.organization_id == org_id, AccountingExport.entity_type == "journal_range",
    ).order_by(AccountingExport.exported_at.desc()).limit(100))).scalars()
    return [ExportRun.model_validate(row) for row in rows]


@router.post("", dependencies=[CAN_READ], summary="Export a period's books; the answer is the file")
async def create_export(payload: ExportCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId) -> Response:
    build, media_type, extension = TARGETS[payload.target]
    accounts, entries, lines = await accounting_export.load(session, org_id, payload.from_date, payload.to_date)
    content = build(accounts, entries, lines)
    session.add(AccountingExport(
        id=uuid.uuid4(), organization_id=org_id, entity_type="journal_range", target_system=payload.target,
        status="exported", exported_at=datetime.now(timezone.utc), period_from=payload.from_date,
        period_to=payload.to_date, entry_count=len(entries), created_by=user_id,
    ))
    await session.commit()
    filename = f"{payload.target}_{payload.from_date}_{payload.to_date}.{extension}"
    return Response(content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'})
