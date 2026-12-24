"""
HR letters service: drafting, editing, previewing, issuing, replacing, filing, acknowledging,
and managing company letter templates.
"""

import base64
import binascii
from datetime import datetime, timezone
import hashlib
from pathlib import PurePosixPath
import re
from typing import Optional
import uuid

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ConflictError,
    LetterNotFoundError,
    PeopleServiceError,
    ValidationFailedError,
)
from models.disciplinary_case import DisciplinaryCase
from models.hr_letter import HrLetter, LetterAcknowledgement, LetterTemplate
from models.progression import CompensationRevision
from models.worker import Worker
import permissions
from schemas.common import PageResponse
from schemas.letters import (
    FiledLetterCreate,
    IssueManyItem,
    LetterAckResponse,
    LetterDetailResponse,
    LetterListItem,
    LetterTemplateResponse,
    LetterTemplateUpdate,
    LetterUpdate,
    MyLetterAckResponse,
    MyLetterDetailResponse,
    MyLetterListItem,
    RecordAcknowledgementRequest,
    ScanUpload,
    TemplateFieldItem,
)
from services import codes, letter_access, letter_pdf, local_time, worker_documents
from services.access_scope import is_own_record, require_organization_wide
from services.discipline_rules import CASE_SOURCE, add_calendar_months
from services.documents_client import DocumentsClient, FileLink
from services.identity_client import Actor, IdentityClient
from services.letter_drafts import (
    REVISION_SOURCE,
    draft_increment_letter,
    find_template,
    is_raise,
    revision_key,
)
from services.letter_pdf import LetterPage
from services.letter_types import (
    COMPANY_NAME,
    LETTER_TYPES,
    SAMPLE_VALUES,
    LetterType,
    check_template,
    fill,
    get_letter_type,
    missing_fields,
    written_type,
)
from services.pagination import paginate
from services.payroll_service import pay_currency
from services.revenue_client import RevenueClient

MAX_SCAN_BYTES = 10 * 1024 * 1024
ALREADY_ISSUED_STATUSES = ("issued", "acknowledged", "refused")
REPLACEABLE_STATUSES = ("issued", "acknowledged", "refused")
CANCELLABLE_STATUSES = ("draft", "filed")
PDF_MEDIA_TYPE = "application/pdf"


def _worker_name(worker: Worker) -> str:
    return f"{worker.first_name or ''} {worker.last_name or ''}".strip()


def _to_lines(fields: Optional[dict]) -> tuple[str, ...]:
    source = fields or {}
    return tuple(str(source[k]).strip() for k in ("employee_name", "designation") if source.get(k))


def _replace_key(letter_id: uuid.UUID) -> str:
    return f"replaces:{letter_id}"


def _detect_scan_type(content: bytes, field: str) -> tuple[str, str]:
    if content.startswith(b"%PDF-"):
        return PDF_MEDIA_TYPE, ".pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    raise ValidationFailedError(field, "File must be a PDF, PNG or JPEG")


def _safe_filename(raw_name: str, ext: str) -> str:
    stem = PurePosixPath(raw_name.replace("\\", "/")).stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "letter"
    return f"{cleaned[:120]}{ext}"


def _decode_scan(scan: ScanUpload, field: str) -> tuple[bytes, str, str]:
    try:
        content = base64.b64decode(scan.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValidationFailedError(field, "Invalid base64 file content") from exc
    if not content:
        raise ValidationFailedError(field, "File must not be empty")
    if len(content) > MAX_SCAN_BYTES:
        raise ValidationFailedError(field, "File must be 10 MB or smaller")
    mime_type, ext = _detect_scan_type(content, field)
    return content, mime_type, _safe_filename(scan.file_name, ext)


def _list_item(letter: HrLetter, worker: Worker) -> LetterListItem:
    lt = LETTER_TYPES.get(letter.letter_type)
    return LetterListItem(
        id=letter.id,
        worker_id=letter.worker_id,
        worker_name=_worker_name(worker),
        worker_code=worker.worker_code,
        letter_type=letter.letter_type,
        type_label=lt.label if lt else letter.letter_type,
        number=letter.number,
        status=letter.status,
        subject=letter.subject,
        letter_date=letter.letter_date,
        issued_at=letter.issued_at,
        created_at=letter.created_at,
    )


async def _replaced_by_id(
    session: AsyncSession,
    organization_id: uuid.UUID,
    letter_id: uuid.UUID,
    *,
    statuses: Optional[tuple[str, ...]] = None,
) -> Optional[uuid.UUID]:
    query = select(HrLetter.id).where(
        HrLetter.organization_id == organization_id,
        HrLetter.replaces_id == letter_id,
        HrLetter.status != "cancelled",
    )
    if statuses is not None:
        query = query.where(HrLetter.status.in_(statuses))
    return (
        await session.execute(query.order_by(HrLetter.created_at.desc()).limit(1))
    ).scalar_one_or_none()


async def _load_acks(session: AsyncSession, organization_id: uuid.UUID, letter_id: uuid.UUID) -> list[LetterAcknowledgement]:
    return list(
        (
            await session.execute(
                select(LetterAcknowledgement)
                .where(
                    LetterAcknowledgement.organization_id == organization_id,
                    LetterAcknowledgement.letter_id == letter_id,
                )
                .order_by(LetterAcknowledgement.acknowledged_at.asc())
            )
        ).scalars().all()
    )


async def _detail(
    session: AsyncSession,
    actor: Actor,
    letter: HrLetter,
    worker: Worker,
    *,
    case: Optional[DisciplinaryCase] = None,
) -> LetterDetailResponse:
    base = _list_item(letter, worker)
    acks = await _load_acks(session, actor.organization_id, letter.id)
    visible_statuses = letter_access.EMPLOYEE_STATUSES if is_own_record(actor, worker) else None
    replaced_by = await _replaced_by_id(session, actor.organization_id, letter.id, statuses=visible_statuses)
    can_manage = letter_access.can_manage_worker_letter(actor, letter.letter_type, worker)
    if can_manage and letter.letter_type == "warning" and letter.source_type == CASE_SOURCE and letter.source_id is not None:
        reported_by = case.reported_by if case is not None else (
            await session.execute(
                select(DisciplinaryCase.reported_by).where(
                    DisciplinaryCase.id == letter.source_id,
                    DisciplinaryCase.organization_id == actor.organization_id,
                )
            )
        ).scalar_one_or_none()
        if reported_by == actor.user_id:
            can_manage = False
    return LetterDetailResponse(
        **base.model_dump(),
        body=letter.body,
        missing_fields=missing_fields(letter.subject, letter.body) if letter.status == "draft" else [],
        template_version=letter.template_version,
        file_sha256=letter.file_sha256,
        replaces_id=letter.replaces_id,
        replaced_by_id=replaced_by,
        issued_by=letter.issued_by,
        has_file=letter.document_id is not None,
        acknowledgements=[
            LetterAckResponse(
                id=ack.id,
                method=ack.method,
                recorded_by=ack.recorded_by,
                acknowledged_at=ack.acknowledged_at,
                note=ack.note,
                witness_name=ack.witness_name,
                has_scan=ack.scan_document_id is not None,
                file_sha256=ack.file_sha256,
            )
            for ack in acks
        ],
        can_manage=can_manage,
    )


def _my_list_item(letter: HrLetter) -> MyLetterListItem:
    lt = LETTER_TYPES.get(letter.letter_type)
    return MyLetterListItem(
        id=letter.id,
        letter_type=letter.letter_type,
        type_label=lt.label if lt else letter.letter_type,
        number=letter.number,
        status=letter.status,
        subject=letter.subject,
        letter_date=letter.letter_date,
        issued_at=letter.issued_at,
        has_file=letter.document_id is not None,
    )


async def _my_detail(session: AsyncSession, organization_id: uuid.UUID, letter: HrLetter) -> MyLetterDetailResponse:
    acks = await _load_acks(session, organization_id, letter.id)
    replaced_by = await _replaced_by_id(
        session, organization_id, letter.id, statuses=letter_access.EMPLOYEE_STATUSES
    )
    return MyLetterDetailResponse(
        **_my_list_item(letter).model_dump(),
        body=letter.body,
        replaces_id=letter.replaces_id,
        replaced_by_id=replaced_by,
        acknowledgements=[
            MyLetterAckResponse(
                id=ack.id,
                method=ack.method,
                acknowledged_at=ack.acknowledged_at,
                has_scan=ack.scan_document_id is not None,
                file_sha256=ack.file_sha256,
            )
            for ack in acks
        ],
    )


# --- HR side: list, read, draft, edit, preview -------------------------------------------------


async def list_letters(
    session: AsyncSession,
    actor: Actor,
    *,
    letter_type: Optional[str] = None,
    status: Optional[str] = None,
    worker_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[LetterListItem]:
    query = select(HrLetter).where(*letter_access.list_filters(actor))
    if letter_type:
        query = query.where(HrLetter.letter_type == letter_type)
    if status:
        query = query.where(HrLetter.status == status)
    if worker_id:
        query = query.where(HrLetter.worker_id == worker_id)
    rows, page = await paginate(
        session, query, HrLetter, limit, cursor, order_by=HrLetter.created_at, descending=True
    )
    worker_ids = {row.worker_id for row in rows}
    workers: dict[uuid.UUID, Worker] = {}
    if worker_ids:
        found = (
            await session.execute(
                select(Worker).where(Worker.organization_id == actor.organization_id, Worker.id.in_(worker_ids))
            )
        ).scalars().all()
        workers = {w.id: w for w in found}
    items = [_list_item(row, workers[row.worker_id]) for row in rows if row.worker_id in workers]
    return PageResponse(data=items, page=page)


async def get_letter(session: AsyncSession, actor: Actor, letter_id: uuid.UUID) -> LetterDetailResponse:
    letter, worker = await letter_access.load_for_read(session, actor, letter_id)
    return await _detail(session, actor, letter, worker)


async def create_draft_for_revision(
    session: AsyncSession, actor: Actor, revision_id: uuid.UUID
) -> LetterDetailResponse:
    revision = (
        await session.execute(
            select(CompensationRevision).where(
                CompensationRevision.organization_id == actor.organization_id,
                CompensationRevision.id == revision_id,
            )
        )
    ).scalar_one_or_none()
    if revision is None:
        raise LetterNotFoundError()
    worker = (
        await session.execute(
            select(Worker).where(Worker.organization_id == actor.organization_id, Worker.id == revision.worker_id)
        )
    ).scalar_one_or_none()
    if worker is None:
        raise LetterNotFoundError()
    letter_access.require_worker_for_create(actor, "increment", worker)
    if not is_raise(revision):
        raise ValidationFailedError("revision_id", "Only a salary increase can have an increment letter")

    existing = (
        await session.execute(
            select(HrLetter.id).where(
                HrLetter.organization_id == actor.organization_id,
                HrLetter.live_key == revision_key(revision.id),
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("A live increment letter already exists for this salary revision", code="LETTER_EXISTS")

    currency = await pay_currency(session, actor.organization_id, worker.id)
    try:
        letter = await draft_increment_letter(session, worker, revision, currency, created_by=actor.user_id)
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("A live increment letter already exists for this salary revision", code="LETTER_EXISTS") from exc
    return await _detail(session, actor, letter, worker)


async def update_draft(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, payload: LetterUpdate
) -> LetterDetailResponse:
    letter, worker, case = await letter_access.load_for_write_with_case(
        session, actor, letter_id, for_update=True
    )
    letter_access.require_not_warning_reporter(actor, letter, case, "edit")
    if letter.status != "draft":
        raise ConflictError("Only a draft letter can be edited", code="LETTER_STATE")
    fields = payload.model_dump(exclude_unset=True)
    if "subject" in fields and fields["subject"] is not None:
        letter.subject = fields["subject"]
    if "body" in fields and fields["body"] is not None:
        letter.body = fields["body"]
    await session.flush()
    return await _detail(session, actor, letter, worker, case=case)


async def preview_draft(
    session: AsyncSession,
    actor: Actor,
    letter_id: uuid.UUID,
    identity: IdentityClient,
    revenue: RevenueClient,
) -> bytes:
    letter, _ = await letter_access.load_for_write(session, actor, letter_id)
    if letter.status != "draft":
        raise ConflictError("Only a draft letter can be previewed", code="LETTER_STATE")
    zone = await local_time.organization_zone(identity, actor.organization_id)
    dated = datetime.now(zone).date()
    company_name = await identity.organization_name(actor.organization_id)
    images = await revenue.letterhead_images(actor.organization_id)
    subject = fill(letter.subject, {COMPANY_NAME: company_name}) if company_name else letter.subject
    body = fill(letter.body, {COMPANY_NAME: company_name}) if company_name else letter.body
    page = LetterPage(
        company_name=company_name or "",
        to_lines=_to_lines(letter.fields),
        subject=subject,
        body=body,
        dated=dated,
        number=None,
        images=images,
        draft=True,
    )
    return await letter_pdf.draw(page)


# --- HR side: issue, cancel, replace, acknowledge, file ----------------------------------------


async def issue_letter(
    session: AsyncSession,
    actor: Actor,
    letter_id: uuid.UUID,
    identity: IdentityClient,
    revenue: RevenueClient,
    documents: DocumentsClient,
) -> tuple[LetterDetailResponse, Optional[tuple[Actor, HrLetter, Worker]]]:
    """
    Prepare issuing one draft inside a single transaction; the route commits and then dispatches
    the returned notice args. If drawing or storing the PDF fails, the rollback also undoes the
    number allocation and leaves the draft untouched.
    """
    try:
        letter, worker, case = await letter_access.load_for_write_with_case(
            session, actor, letter_id, for_update=True
        )
        letter_access.require_not_warning_reporter(actor, letter, case, "issue")
        if case is not None and case.status == "withdrawn":
            raise ConflictError("Letters of a withdrawn case cannot be issued", code="CASE_WITHDRAWN")
        if letter.status in ALREADY_ISSUED_STATUSES:
            return await _detail(session, actor, letter, worker, case=case), None
        if letter.status != "draft":
            raise ConflictError(f"A {letter.status} letter cannot be issued", code="LETTER_STATE")

        missing = missing_fields(letter.subject, letter.body)
        if missing:
            raise ConflictError(
                f"Fill in missing fields before issuing: {', '.join(missing)}", code="LETTER_INCOMPLETE"
            )

        zone = await local_time.organization_zone(identity, actor.organization_id)
        letter_date = datetime.now(zone).date()
        if (
            letter.letter_type == "explanation_notice"
            and case is not None
            and letter.replaces_id is None
            and (case.reply_due_date is None or case.reply_due_date <= letter_date)
        ):
            raise ConflictError("The reply due date must be after today", code="DUE_DATE_PASSED")
        company_name = await identity.organization_name(actor.organization_id)
        if not company_name:
            raise ConflictError(
                "Set the company name before issuing a letter", code="COMPANY_NAME_MISSING"
            )
        images = await revenue.letterhead_images(actor.organization_id)

        letter_type = get_letter_type(letter.letter_type)
        subject = fill(letter.subject, {COMPANY_NAME: company_name})[:255]
        body = fill(letter.body, {COMPANY_NAME: company_name})

        # Hold the letter and sequence row locks while drawing and storing the PDF so a failed
        # upload rolls back the allocated number and prevents two callers from taking the same one.
        number = await codes.next_letter_number(session, actor.organization_id, letter_type.prefix, letter_date.year)
        page = LetterPage(
            company_name=company_name,
            to_lines=_to_lines(letter.fields),
            subject=subject,
            body=body,
            dated=letter_date,
            number=number,
            images=images,
            draft=False,
        )
        pdf_bytes = await letter_pdf.draw(page)
        file_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
        doc_id = await documents.store_letter_file(
            actor.organization_id,
            letter.id,
            file_name=f"{number.replace('/', '-')}.pdf",
            mime_type=PDF_MEDIA_TYPE,
            content=pdf_bytes,
            title=f"{letter_type.label} {number}",
        )

        if letter.replaces_id is not None:
            old_letter = (
                await session.execute(
                    select(HrLetter)
                    .where(HrLetter.id == letter.replaces_id, HrLetter.organization_id == actor.organization_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if old_letter is None or old_letter.status not in REPLACEABLE_STATUSES:
                raise ConflictError("The letter being replaced is no longer active", code="LETTER_STATE")
            inherited_live_key = old_letter.live_key
            old_letter.status = "replaced"
            old_letter.live_key = None
            await session.flush()
            letter.live_key = inherited_live_key

        letter.number = number
        letter.subject = subject
        letter.body = body
        letter.letter_date = letter_date
        letter.document_id = doc_id
        letter.file_sha256 = file_sha256
        letter.issued_by = actor.user_id
        letter.issued_at = datetime.now(timezone.utc)
        letter.status = "issued"

        if letter.source_type == REVISION_SOURCE and letter.source_id is not None:
            revision = (
                await session.execute(
                    select(CompensationRevision).where(
                        CompensationRevision.organization_id == actor.organization_id,
                        CompensationRevision.id == letter.source_id,
                    )
                )
            ).scalar_one_or_none()
            if revision is not None:
                revision.increment_letter_doc_id = doc_id

        # Replacements must never move the case's status or dates.
        if case is not None and letter.replaces_id is None:
            if letter.letter_type == "explanation_notice" and case.status == "reported":
                case.status = "awaiting_reply"
                case.notice_issued_by = actor.user_id
                case.notice_issued_at = letter.issued_at
            elif (
                letter.letter_type == "warning"
                and case.status == "decided"
                and case.warning_issued_at is None
            ):
                case.warning_issued_at = letter.issued_at
                case.active_until = add_calendar_months(letter_date, case.active_months or 12)

        await session.flush()
        detail = await _detail(session, actor, letter, worker, case=case)
    except (PeopleServiceError, SQLAlchemyError, OSError):
        await session.rollback()
        raise

    return detail, (actor, letter, worker)


def _error_parts(exc: HTTPException) -> tuple[str, str]:
    if isinstance(exc.detail, dict):
        return str(exc.detail.get("code") or "ERROR"), str(exc.detail.get("message") or "Request failed")
    return "ERROR", str(exc.detail)


async def issue_one_for_batch(
    session: AsyncSession,
    actor: Actor,
    letter_id: uuid.UUID,
    identity: IdentityClient,
    revenue: RevenueClient,
    documents: DocumentsClient,
) -> tuple[IssueManyItem, Optional[tuple[Actor, HrLetter, Worker]]]:
    try:
        detail, notice = await issue_letter(session, actor, letter_id, identity, revenue, documents)
    except HTTPException as exc:
        await session.rollback()
        code, message = _error_parts(exc)
        return IssueManyItem(letter_id=letter_id, ok=False, error_code=code, error=message), None
    except SQLAlchemyError:
        await session.rollback()
        return (
            IssueManyItem(
                letter_id=letter_id,
                ok=False,
                error_code="DATABASE_ERROR",
                error="Could not issue letter due to a database error",
            ),
            None,
        )
    except OSError:
        await session.rollback()
        return (
            IssueManyItem(
                letter_id=letter_id,
                ok=False,
                error_code="PDF_ERROR",
                error="Could not generate the letter PDF",
            ),
            None,
        )
    return IssueManyItem(letter_id=letter_id, ok=True, number=detail.number, status=detail.status), notice


async def cancel_letter(session: AsyncSession, actor: Actor, letter_id: uuid.UUID) -> LetterDetailResponse:
    letter, worker, case = await letter_access.load_for_write_with_case(
        session, actor, letter_id, for_update=True
    )
    if letter.status == "draft" and letter.source_type == CASE_SOURCE and letter.replaces_id is None:
        raise ConflictError("Change it, or withdraw the case", code="LETTER_BELONGS_TO_CASE")
    letter_access.require_not_warning_reporter(actor, letter, case, "cancel")
    if letter.status not in CANCELLABLE_STATUSES:
        raise ConflictError("Only a draft or filed letter can be cancelled", code="LETTER_STATE")
    letter.status = "cancelled"
    letter.live_key = None
    await session.flush()
    return await _detail(session, actor, letter, worker, case=case)


async def replace_letter(session: AsyncSession, actor: Actor, letter_id: uuid.UUID) -> LetterDetailResponse:
    old_letter, worker, case = await letter_access.load_for_write_with_case(
        session, actor, letter_id, for_update=True
    )
    letter_access.require_not_warning_reporter(actor, old_letter, case, "replace")
    if case is not None and case.status == "withdrawn":
        raise ConflictError("Letters of a withdrawn case cannot be replaced", code="CASE_WITHDRAWN")
    if old_letter.status not in REPLACEABLE_STATUSES:
        raise ConflictError(f"A {old_letter.status} letter cannot be replaced", code="LETTER_STATE")
    replace_key = _replace_key(old_letter.id)
    existing = (
        await session.execute(
            select(HrLetter.id).where(
                HrLetter.organization_id == actor.organization_id,
                HrLetter.live_key == replace_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("A replacement draft already exists for this letter", code="REPLACEMENT_EXISTS")

    replacement = HrLetter(
        organization_id=old_letter.organization_id,
        worker_id=old_letter.worker_id,
        letter_type=old_letter.letter_type,
        status="draft",
        subject=old_letter.subject,
        body=old_letter.body,
        fields=dict(old_letter.fields or {}),
        template_version=old_letter.template_version,
        source_type=old_letter.source_type,
        source_id=old_letter.source_id,
        replaces_id=old_letter.id,
        live_key=replace_key,
        created_by=actor.user_id,
    )
    session.add(replacement)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("A replacement draft already exists for this letter", code="REPLACEMENT_EXISTS") from exc
    return await _detail(session, actor, replacement, worker, case=case)


async def record_acknowledgement(
    session: AsyncSession,
    actor: Actor,
    letter_id: uuid.UUID,
    payload: RecordAcknowledgementRequest,
    identity: IdentityClient,
    documents: DocumentsClient,
) -> LetterDetailResponse:
    letter, worker = await letter_access.load_for_write(session, actor, letter_id, for_update=True)
    allowed = (letter.status == "issued") or (letter.status == "refused" and payload.method == "paper")
    if not allowed:
        raise ConflictError(f"Cannot record {payload.method} on a {letter.status} letter", code="LETTER_STATE")

    note = payload.note.strip() if payload.note else None
    witness = payload.witness_name.strip() if payload.witness_name else None
    if payload.method == "refused":
        if not note:
            raise ValidationFailedError("note", "A note is required when recording a refusal")
        if not witness:
            raise ValidationFailedError("witness_name", "A witness name is required when recording a refusal")

    zone = await local_time.organization_zone(identity, actor.organization_id)
    today = datetime.now(zone).date()
    ack_date = payload.acknowledged_on or today
    if ack_date > today:
        raise ValidationFailedError("acknowledged_on", "Date cannot be in the future")
    if letter.letter_date is not None and ack_date < letter.letter_date:
        raise ValidationFailedError("acknowledged_on", "Date cannot be before the letter issue date")
    acknowledged_at = (
        datetime.now(timezone.utc)
        if payload.acknowledged_on is None
        else datetime(ack_date.year, ack_date.month, ack_date.day, tzinfo=zone).astimezone(timezone.utc)
    )

    scan_doc_id: Optional[uuid.UUID] = None
    if payload.scan is not None:
        content, mime_type, safe_name = _decode_scan(payload.scan, "scan")
        scan_doc_id = await documents.store_letter_file(
            actor.organization_id,
            letter.id,
            file_name=safe_name,
            mime_type=mime_type,
            content=content,
            title=f"Acknowledgement scan {letter.number or ''}".strip(),
        )

    session.add(
        LetterAcknowledgement(
            organization_id=actor.organization_id,
            letter_id=letter.id,
            method=payload.method,
            recorded_by=actor.user_id,
            file_sha256=letter.file_sha256,
            note=note,
            witness_name=witness,
            scan_document_id=scan_doc_id,
            acknowledged_at=acknowledged_at,
        )
    )
    letter.status = "acknowledged" if payload.method == "paper" else "refused"
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(f"A {payload.method} acknowledgement is already recorded", code="LETTER_STATE") from exc
    return await _detail(session, actor, letter, worker)


async def file_old_letter(
    session: AsyncSession, actor: Actor, payload: FiledLetterCreate, documents: DocumentsClient
) -> LetterDetailResponse:
    letter_type = get_letter_type(payload.letter_type)
    worker = (
        await session.execute(
            select(Worker).where(Worker.organization_id == actor.organization_id, Worker.id == payload.worker_id)
        )
    ).scalar_one_or_none()
    if worker is None:
        raise LetterNotFoundError()
    letter_access.require_worker_for_create(actor, letter_type.code, worker)

    content, mime_type, safe_name = _decode_scan(payload.file, "file")
    letter_id = uuid.uuid4()
    doc_id = await documents.store_letter_file(
        actor.organization_id,
        letter_id,
        file_name=safe_name,
        mime_type=mime_type,
        content=content,
        title=f"Filed {letter_type.label}",
    )
    letter = HrLetter(
        id=letter_id,
        organization_id=actor.organization_id,
        worker_id=worker.id,
        letter_type=letter_type.code,
        status="filed",
        number=None,
        subject=payload.subject,
        body="",
        fields={},
        template_version=0,
        letter_date=payload.letter_date,
        document_id=doc_id,
        file_sha256=hashlib.sha256(content).hexdigest(),
        created_by=actor.user_id,
    )
    session.add(letter)
    await session.flush()
    return await _detail(session, actor, letter, worker)


async def get_letter_file(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, documents: DocumentsClient
) -> FileLink:
    letter, _ = await letter_access.load_for_read(session, actor, letter_id)
    return await _open_file(session, actor, letter, documents)


async def get_acknowledgement_scan(
    session: AsyncSession,
    actor: Actor,
    letter_id: uuid.UUID,
    acknowledgement_id: uuid.UUID,
    documents: DocumentsClient,
) -> FileLink:
    letter, _ = await letter_access.load_for_read(session, actor, letter_id)
    ack = (
        await session.execute(
            select(LetterAcknowledgement).where(
                LetterAcknowledgement.id == acknowledgement_id,
                LetterAcknowledgement.letter_id == letter.id,
                LetterAcknowledgement.organization_id == actor.organization_id,
            )
        )
    ).scalar_one_or_none()
    if ack is None or ack.scan_document_id is None:
        raise LetterNotFoundError()
    return await _open_file_document(session, actor, letter, ack.scan_document_id, documents)


async def _open_file(
    session: AsyncSession, actor: Actor, letter: HrLetter, documents: DocumentsClient
) -> FileLink:
    if letter.document_id is None:
        raise LetterNotFoundError()
    return await _open_file_document(session, actor, letter, letter.document_id, documents)


async def _open_file_document(
    session: AsyncSession,
    actor: Actor,
    letter: HrLetter,
    document_id: uuid.UUID,
    documents: DocumentsClient,
) -> FileLink:
    link = await documents.letter_file_link(actor.organization_id, letter.id, document_id, actor.user_id)
    if link is None:
        raise LetterNotFoundError()
    worker_documents.log_access(session, actor, letter.worker_id, "open", f"letter:{letter.id}")
    await session.commit()
    return link


# --- Templates ---------------------------------------------------------------------------------


def _template_response(letter_type: LetterType, row: Optional[LetterTemplate]) -> LetterTemplateResponse:
    return LetterTemplateResponse(
        letter_type=letter_type.code,
        label=letter_type.label,
        subject=row.subject if row else (letter_type.subject or ""),
        body=row.body if row else (letter_type.body or ""),
        version=row.version if row else 0,
        is_default=row is None,
        fields=[TemplateFieldItem(name=name, label=label) for name, label in letter_type.fields.items()],
        updated_by=row.updated_by if row else None,
        updated_at=row.updated_at if row else None,
    )


def _require_template_access(actor: Actor, letter_type: LetterType) -> None:
    if letter_type.shows_discipline:
        require_organization_wide(actor, permissions.DISCIPLINE_MANAGE)


async def list_templates(session: AsyncSession, actor: Actor) -> list[LetterTemplateResponse]:
    rows = {
        row.letter_type: row
        for row in (
            await session.execute(
                select(LetterTemplate).where(LetterTemplate.organization_id == actor.organization_id)
            )
        ).scalars().all()
    }
    can_see_discipline = actor.has(permissions.DISCIPLINE_READ)
    return [
        _template_response(lt, rows.get(lt.code))
        for lt in LETTER_TYPES.values()
        if lt.is_written and (not lt.shows_discipline or can_see_discipline)
    ]


async def upsert_template(
    session: AsyncSession, actor: Actor, code: str, payload: LetterTemplateUpdate
) -> LetterTemplateResponse:
    require_organization_wide(actor, permissions.LETTER_MANAGE)
    lt = written_type(code)
    _require_template_access(actor, lt)
    check_template(lt, payload.subject, payload.body)
    row = await find_template(session, actor.organization_id, lt.code)
    if row is None:
        row = LetterTemplate(
            organization_id=actor.organization_id,
            letter_type=lt.code,
            subject=payload.subject,
            body=payload.body,
            version=1,
            updated_by=actor.user_id,
        )
        session.add(row)
    else:
        row.subject = payload.subject
        row.body = payload.body
        row.version += 1
        row.updated_by = actor.user_id
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError(
            "Someone else saved this template at the same time. Reload and try again.",
            code="TEMPLATE_CONFLICT",
        ) from exc
    await session.refresh(row)
    return _template_response(lt, row)


async def delete_template(session: AsyncSession, actor: Actor, code: str) -> None:
    require_organization_wide(actor, permissions.LETTER_MANAGE)
    lt = written_type(code)
    _require_template_access(actor, lt)
    await session.execute(
        delete(LetterTemplate).where(
            LetterTemplate.organization_id == actor.organization_id,
            LetterTemplate.letter_type == lt.code,
        )
    )
    await session.flush()


async def preview_template(
    actor: Actor,
    code: str,
    payload: LetterTemplateUpdate,
    identity: IdentityClient,
    revenue: RevenueClient,
) -> bytes:
    require_organization_wide(actor, permissions.LETTER_MANAGE)
    lt = written_type(code)
    _require_template_access(actor, lt)
    check_template(lt, payload.subject, payload.body)
    company_name = await identity.organization_name(actor.organization_id) or "Your Company"
    zone = await local_time.organization_zone(identity, actor.organization_id)
    today = datetime.now(zone).date()
    values = {**SAMPLE_VALUES, COMPANY_NAME: company_name}
    images = await revenue.letterhead_images(actor.organization_id)
    page = LetterPage(
        company_name=company_name,
        to_lines=(SAMPLE_VALUES["employee_name"], SAMPLE_VALUES["designation"]),
        subject=fill(payload.subject, values),
        body=fill(payload.body, values),
        dated=today,
        number=f"{lt.prefix}/{today.year}/0001" if lt.prefix else None,
        images=images,
        draft=True,
    )
    return await letter_pdf.draw(page)


# --- Employee side (/workers/me/letters) -------------------------------------------------------


async def list_my_letters(
    session: AsyncSession,
    actor: Actor,
    *,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[MyLetterListItem]:
    own_worker_ids = select(Worker.id).where(
        Worker.organization_id == actor.organization_id,
        Worker.user_id == actor.user_id,
    )
    query = select(HrLetter).where(
        HrLetter.organization_id == actor.organization_id,
        HrLetter.worker_id.in_(own_worker_ids),
        HrLetter.status.in_(letter_access.EMPLOYEE_STATUSES),
    )
    rows, page = await paginate(
        session, query, HrLetter, limit, cursor, order_by=HrLetter.created_at, descending=True
    )
    return PageResponse(data=[_my_list_item(row) for row in rows], page=page)


async def get_my_letter(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID
) -> MyLetterDetailResponse:
    letter, _ = await letter_access.load_for_employee(session, actor, letter_id)
    return await _my_detail(session, actor.organization_id, letter)


async def acknowledge_my_letter(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID
) -> MyLetterDetailResponse:
    letter, _ = await letter_access.load_for_employee(session, actor, letter_id, for_update=True)
    if letter.status == "acknowledged":
        return await _my_detail(session, actor.organization_id, letter)
    if letter.status not in ("issued", "refused"):
        raise ConflictError(f"A {letter.status} letter cannot be acknowledged", code="LETTER_STATE")

    existing_in_app = (
        await session.execute(
            select(LetterAcknowledgement.id).where(
                LetterAcknowledgement.letter_id == letter.id,
                LetterAcknowledgement.method == "in_app",
            )
        )
    ).scalar_one_or_none()
    if existing_in_app is None:
        session.add(
            LetterAcknowledgement(
                organization_id=actor.organization_id,
                letter_id=letter.id,
                method="in_app",
                recorded_by=actor.user_id,
                file_sha256=letter.file_sha256,
                acknowledged_at=datetime.now(timezone.utc),
            )
        )
    letter.status = "acknowledged"
    await session.flush()
    return await _my_detail(session, actor.organization_id, letter)


async def get_my_letter_file(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, documents: DocumentsClient
) -> FileLink:
    letter, _ = await letter_access.load_for_employee(session, actor, letter_id)
    return await _open_file(session, actor, letter, documents)
