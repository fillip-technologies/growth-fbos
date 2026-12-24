"""
What a customer import makes of a customer code, asked by Delivery while it checks (and later runs) the projects of the
same file: "will the file add this customer, is it a customer already (which one), does its row have errors, or is the
code not in the file at all". Codes and external references are compared as the database does (capitals and
surrounding spaces do not matter). Only the import's own rows are read; no other customer is touched or returned.
"""
from dataclasses import dataclass
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.client import Client
from models.client_import import ClientImport, ClientImportRow
from schemas.client_import import ClientImportResolveResponse, ResolvedCustomerCode
from services import client_import

MAX_CODES = 200


def _key(text: Optional[str]) -> Optional[str]:
    key = (text or "").strip().lower()
    return key or None


@dataclass
class _Row:
    row_no: int
    code: Optional[str]
    name: str
    action: str
    outcome: Optional[str]
    client_id: Optional[uuid.UUID]
    errors: list


def _first_error(row: _Row) -> str:
    if row.errors:
        return row.errors[0].get("message") or "It has an error."
    return "It has an error."


async def resolve(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, codes: list[str]
) -> ClientImportResolveResponse:
    job: ClientImport = await client_import.get(session, org_id, import_id)  # 404 for another company's import
    checked = (
        await session.execute(select(func.count()).where(ClientImportRow.import_id == job.id))
    ).scalar_one()
    wanted = {k for k in (_key(c) for c in codes) if k}

    by_key: dict[str, list[_Row]] = {}
    if wanted:
        stored = await session.execute(
            select(
                ClientImportRow.row_no, ClientImportRow.external_ref, ClientImportRow.data, ClientImportRow.action,
                ClientImportRow.outcome, ClientImportRow.client_id, ClientImportRow.errors,
            ).where(ClientImportRow.import_id == job.id).order_by(ClientImportRow.row_no)
        )
        for row_no, external_ref, data, action, outcome, client_id, errors in stored.all():
            data = data or {}
            if data.get("continuation") and action != "error":
                continue  # an extra contact of the customer above it, never a customer of its own
            row = _Row(row_no, data.get("code"), data.get("name") or "", action, outcome, client_id, errors or [])
            for key in {_key(external_ref), _key(row.code)} - {None}:
                if key in wanted:
                    by_key.setdefault(key, []).append(row)

    client_ids = {r.client_id for rows in by_key.values() for r in rows if r.client_id}
    clients: dict[uuid.UUID, Client] = {}
    if client_ids:
        found = await session.execute(select(Client).where(Client.organization_id == org_id, Client.id.in_(client_ids)))
        clients = {c.id: c for c in found.scalars()}

    answers: list[ResolvedCustomerCode] = []
    for code in codes:
        key = _key(code)
        rows = by_key.get(key, []) if key else []
        answers.append(_answer(code, rows, job, clients))
    return ClientImportResolveResponse(
        import_id=job.id, import_status=job.status, total_rows=job.total_rows, checked_rows=checked, data=answers
    )


def _answer(code: str, rows: list[_Row], job: ClientImport, clients: dict[uuid.UUID, Client]) -> ResolvedCustomerCode:
    if not rows:
        return ResolvedCustomerCode(code=code, status="unknown")
    if len(rows) > 1:
        numbers = " and ".join(str(r.row_no) for r in rows)
        return ResolvedCustomerCode(
            code=code, status="has_errors", row_no=rows[0].row_no,
            message=f"Rows {numbers} of the file are different customers, and '{code}' names both.",
        )
    row = rows[0]
    if row.action == "error":
        return ResolvedCustomerCode(
            code=code, status="has_errors", row_no=row.row_no,
            message=f"The customer on row {row.row_no} has an error: {_first_error(row)}",
        )
    if job.status == "failed":
        return ResolvedCustomerCode(
            code=code, status="has_errors", row_no=row.row_no,
            message="The customers of this file could not be imported.",
        )
    if job.status == "imported":
        if row.outcome not in ("created", "updated", "skipped") or row.client_id is None:
            return ResolvedCustomerCode(
                code=code, status="has_errors", row_no=row.row_no,
                message=f"The customer on row {row.row_no} was left out of the import.",
            )
        client = clients.get(row.client_id)
        if client is None:
            return ResolvedCustomerCode(
                code=code, status="unknown", row_no=row.row_no,
                message=f"The customer on row {row.row_no} is no longer there.",
            )
        return _exists(code, row, client)
    if row.action == "create":
        return ResolvedCustomerCode(code=code, status="will_be_added", row_no=row.row_no)
    client = clients.get(row.client_id) if row.client_id else None
    if client is None:
        return ResolvedCustomerCode(
            code=code, status="unknown", row_no=row.row_no,
            message=f"The customer the row {row.row_no} matches is no longer there.",
        )
    return _exists(code, row, client)


def _exists(code: str, row: _Row, client: Client) -> ResolvedCustomerCode:
    other_code = _key(code) != _key(client.code)
    return ResolvedCustomerCode(
        code=code, status="exists", row_no=row.row_no, client_id=client.id, client_code=client.code, client_name=client.name,
        message=f"Already there as {client.code} ({client.name})." if other_code else None,
    )
