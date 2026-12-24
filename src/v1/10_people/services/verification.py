"""
Employee background verification service (V1).

Handles versioned consent (in-app and paper, append-only history), the five verification check
types (with per-entry education checks tied to WorkerEducation.version), proof uploads stored
under subject `people.verification`, sensitive/audit logging, and the pure overall result.
"""

from datetime import datetime, timezone
import hashlib
from typing import Any, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ConflictError,
    PeopleServiceError,
    ValidationFailedError,
    VerificationFileNotFoundError,
    WorkerNotFoundError,
)
from models.credentials import WorkerEducation
from models.verification import CHECK_TYPES, FINISHED_STATUSES, VerificationCheck, VerificationConsent
from models.worker import SensitiveAccessLog, Worker, WorkerDocument
import permissions
from schemas.verification import (
    EducationEvidenceItem,
    EmployeeConsentRequest,
    HrVerificationResponse,
    IdentityEvidenceItem,
    MyConsentStateResponse,
    MyVerificationCheckResponse,
    MyVerificationResponse,
    PaperConsentRequest,
    VerificationCheckItemResponse,
    VerificationCheckUpdate,
    VerificationConsentResponse,
    VerificationProofInfo,
)
from services import crypto, local_time, worker_documents
from services.access_scope import is_own_record, worker_scope
from services.audit_client import stage as audit_stage
from services.document_catalog import DOCUMENT_TYPES
from services.documents_client import DocumentsClient, FileLink
from services.identity_client import Actor, IdentityClient
from services.outbox_tasks import close_onboarding_if_complete
from services.scan_files import decode_scan
from services.verification_rules import (
    CHECK_LABELS,
    CONSENT_WORDING,
    CONSENT_WORDING_VERSION,
    NO_EDUCATION_ENTRY_STATUSES,
    NOTE_REQUIRED_STATUSES,
    compute_overall_result,
    effective_education_type_status,
    employee_check_stage,
    validate_check_type,
    validate_details,
)

IDENTITY_EVIDENCE_TYPES = ("pan", "aadhaar")
NON_EDUCATION_CHECK_TYPES = tuple(ct for ct in CHECK_TYPES if ct != "education")


def _log_access(
    session: AsyncSession,
    actor: Actor,
    worker_id: uuid.UUID,
    action: str,
    target: str,
    *,
    changes: list[tuple[str, Any, Any]] = (),
) -> None:
    session.add(
        SensitiveAccessLog(
            organization_id=actor.organization_id,
            worker_id=worker_id,
            actor_user_id=actor.user_id,
            action=action,
            target=target,
        )
    )
    audit_stage(
        session,
        actor.organization_id,
        category="sensitive_access",
        event_type=f"verification.{action}",
        action=action,
        subject_type="people.worker",
        subject_id=worker_id,
        subject_label=target,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=changes,
        severity="info",
    )


async def _load_hr_worker(
    session: AsyncSession,
    actor: Actor,
    worker_id: uuid.UUID,
    permission: str,
    *,
    for_update: bool = False,
) -> Worker:
    """Load a worker inside HR scope, returning 404 for own record even for superusers."""
    stmt = select(Worker).where(Worker.organization_id == actor.organization_id, Worker.id == worker_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    worker = (await session.execute(stmt)).scalar_one_or_none()
    if worker is None or is_own_record(actor, worker):
        raise WorkerNotFoundError()
    if not worker_scope(actor, permission).covers(worker):
        raise WorkerNotFoundError()
    return worker


async def _load_own_worker(
    session: AsyncSession, actor: Actor, *, for_update: bool = False
) -> Worker:
    stmt = select(Worker).where(
        Worker.organization_id == actor.organization_id,
        Worker.user_id == actor.user_id,
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    worker = (await session.execute(stmt)).scalar_one_or_none()
    if worker is None:
        raise WorkerNotFoundError()
    return worker


async def _load_consents(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> list[VerificationConsent]:
    return list(
        (
            await session.execute(
                select(VerificationConsent)
                .where(
                    VerificationConsent.organization_id == organization_id,
                    VerificationConsent.worker_id == worker_id,
                )
                .order_by(
                    VerificationConsent.given_at.desc(),
                    VerificationConsent.created_at.desc(),
                    VerificationConsent.id.desc(),
                )
            )
        ).scalars().all()
    )


async def _active_consent(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> Optional[VerificationConsent]:
    return (
        await session.execute(
            select(VerificationConsent)
            .where(
                VerificationConsent.organization_id == organization_id,
                VerificationConsent.worker_id == worker_id,
                VerificationConsent.withdrawn_at.is_(None),
            )
            .order_by(
                VerificationConsent.given_at.desc(),
                VerificationConsent.created_at.desc(),
                VerificationConsent.id.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


async def _require_active_consent(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> VerificationConsent:
    consent = await _active_consent(session, organization_id, worker_id)
    if consent is None:
        raise ConflictError(
            "Active employee consent is required before recording verification checks or proof.",
            code="VERIFICATION_CONSENT_REQUIRED",
        )
    return consent


async def _load_live_education(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> list[WorkerEducation]:
    return list(
        (
            await session.execute(
                select(WorkerEducation)
                .where(
                    WorkerEducation.organization_id == organization_id,
                    WorkerEducation.worker_id == worker_id,
                    WorkerEducation.removed_at.is_(None),
                )
                .order_by(WorkerEducation.created_at.asc(), WorkerEducation.id.asc())
            )
        ).scalars().all()
    )


async def _load_checks(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> list[VerificationCheck]:
    return list(
        (
            await session.execute(
                select(VerificationCheck).where(
                    VerificationCheck.organization_id == organization_id,
                    VerificationCheck.worker_id == worker_id,
                )
            )
        ).scalars().all()
    )


async def _load_identity_evidence(
    session: AsyncSession, actor: Actor, worker_id: uuid.UUID
) -> list[IdentityEvidenceItem]:
    can_see = worker_documents.can_see_numbers(actor)
    rows = {
        row.document_type: row
        for row in (
            await session.execute(
                select(WorkerDocument).where(
                    WorkerDocument.organization_id == actor.organization_id,
                    WorkerDocument.worker_id == worker_id,
                    WorkerDocument.document_type.in_(IDENTITY_EVIDENCE_TYPES),
                )
            )
        ).scalars().all()
    }
    items: list[IdentityEvidenceItem] = []
    for code in IDENTITY_EVIDENCE_TYPES:
        doc = rows.get(code)
        if doc is None:
            continue
        items.append(
            IdentityEvidenceItem(
                document_type=code,
                label=DOCUMENT_TYPES[code].label,
                status=doc.status,
                verified_at=doc.verified_at,
                number_masked=crypto.mask(doc.number_last4) if (can_see and doc.number_last4) else None,
            )
        )
    return items


def _education_evidence_item(entry: WorkerEducation) -> EducationEvidenceItem:
    return EducationEvidenceItem(
        id=entry.id,
        level=entry.level,
        institution=entry.institution,
        board=entry.board,
        stream=entry.stream,
        degree=entry.degree,
        specialisation=entry.specialisation,
        start_year=entry.start_year,
        end_year=entry.end_year,
        still_studying=entry.still_studying,
        status=entry.status,
        version=entry.version,
        checked_at=entry.checked_at,
    )


def _consent_response(consent: VerificationConsent) -> VerificationConsentResponse:
    return VerificationConsentResponse(
        id=consent.id,
        wording_version=consent.wording_version,
        method=consent.method,
        given_at=consent.given_at,
        recorded_by=consent.recorded_by,
        note=consent.note,
        has_scan=consent.scan_document_id is not None,
        scan_file_name=consent.scan_file_name,
        withdrawn_at=consent.withdrawn_at,
        withdrawn_by=consent.withdrawn_by,
    )


def _proof_info(check: Optional[VerificationCheck]) -> Optional[VerificationProofInfo]:
    if check is None or check.proof_document_id is None:
        return None
    return VerificationProofInfo(
        file_name=check.proof_file_name or "proof",
        mime_type=check.proof_mime_type or "application/octet-stream",
    )


def _build_check_item(
    check_type: str,
    check: Optional[VerificationCheck],
    *,
    item_key: str = "",
    education_entry: Optional[WorkerEducation] = None,
    effective_status: Optional[str] = None,
    stale: bool = False,
) -> VerificationCheckItemResponse:
    status = effective_status if effective_status is not None else (check.status if check else "open")
    proof = _proof_info(check)
    return VerificationCheckItemResponse(
        id=check.id if check else None,
        check_type=check_type,
        label=CHECK_LABELS[check_type],
        item_key=item_key,
        education_entry_id=education_entry.id if education_entry else None,
        education_entry=_education_evidence_item(education_entry) if education_entry else None,
        item_version=check.item_version if check else None,
        stale=stale,
        status=status,
        details=check.details if check else None,
        result_note=check.result_note if check else None,
        has_proof=proof is not None,
        proof=proof,
        checked_by=check.checked_by if check else None,
        checked_at=check.checked_at if check else None,
        provider=check.provider if check else None,
    )


def _resolve_education_state(
    live_entries: list[WorkerEducation],
    checks_by_key: dict[tuple[str, str], VerificationCheck],
) -> tuple[str, list[VerificationCheckItemResponse], Optional[VerificationCheck]]:
    """Return (effective_education_status, per_entry_items, general_row_if_applicable)."""
    if live_entries:
        items: list[VerificationCheckItemResponse] = []
        statuses: list[str] = []
        for entry in live_entries:
            key = str(entry.id)
            row = checks_by_key.get(("education", key))
            stale = row is not None and row.item_version != entry.version and row.status != "open"
            effective_status = "open" if (row is None or row.item_version != entry.version) else row.status
            statuses.append(effective_status)
            items.append(
                _build_check_item(
                    "education",
                    row,
                    item_key=key,
                    education_entry=entry,
                    effective_status=effective_status,
                    stale=stale,
                )
            )
        return effective_education_type_status(statuses, None), items, None

    general_row = checks_by_key.get(("education", ""))
    general_status = general_row.status if general_row is not None else None
    return effective_education_type_status([], general_status), [], general_row


async def compute_worker_verification_state(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> tuple[dict[str, str], bool]:
    """Compute effective per-type statuses and whether consent is active (used by onboarding)."""
    active = await _active_consent(session, organization_id, worker_id)
    checks = await _load_checks(session, organization_id, worker_id)
    live_entries = await _load_live_education(session, organization_id, worker_id)
    checks_by_key = {(c.check_type, c.item_key): c for c in checks}

    type_statuses: dict[str, str] = {}
    for check_type in NON_EDUCATION_CHECK_TYPES:
        row = checks_by_key.get((check_type, ""))
        type_statuses[check_type] = row.status if row else "open"
    edu_status, _, _ = _resolve_education_state(live_entries, checks_by_key)
    type_statuses["education"] = edu_status
    return type_statuses, active is not None


async def _build_hr_response(
    session: AsyncSession, actor: Actor, worker: Worker
) -> HrVerificationResponse:
    consents = await _load_consents(session, actor.organization_id, worker.id)
    active = next((c for c in consents if c.withdrawn_at is None), None)
    checks = await _load_checks(session, actor.organization_id, worker.id)
    live_entries = await _load_live_education(session, actor.organization_id, worker.id)
    identity_evidence = await _load_identity_evidence(session, actor, worker.id)
    checks_by_key = {(c.check_type, c.item_key): c for c in checks}

    edu_status, edu_items, general_edu_row = _resolve_education_state(live_entries, checks_by_key)
    type_statuses: dict[str, str] = {"education": edu_status}
    check_items: list[VerificationCheckItemResponse] = []
    for check_type in CHECK_TYPES:
        if check_type == "education":
            check_items.append(
                _build_check_item(
                    "education",
                    general_edu_row,
                    item_key="",
                    effective_status=edu_status,
                )
            )
            continue
        row = checks_by_key.get((check_type, ""))
        effective_status = row.status if row else "open"
        type_statuses[check_type] = effective_status
        check_items.append(_build_check_item(check_type, row, item_key=""))

    return HrVerificationResponse(
        worker_id=worker.id,
        has_login=worker.user_id is not None,
        overall_result=compute_overall_result(type_statuses, active is not None),  # type: ignore[arg-type]
        wording_version=CONSENT_WORDING_VERSION,
        wording=CONSENT_WORDING,
        active_consent=_consent_response(active) if active else None,
        consent_history=[_consent_response(c) for c in consents],
        checks=check_items,
        education_checks=edu_items,
        identity_evidence=identity_evidence,
        education_evidence=[_education_evidence_item(e) for e in live_entries],
        can_manage=worker_scope(actor, permissions.VERIFICATION_MANAGE).covers(worker),
    )


async def _build_my_response(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> MyVerificationResponse:
    consents = await _load_consents(session, organization_id, worker_id)
    active = next((c for c in consents if c.withdrawn_at is None), None)
    latest = consents[0] if consents else None
    type_statuses, has_active = await compute_worker_verification_state(session, organization_id, worker_id)

    consent_state = MyConsentStateResponse(
        active=has_active,
        wording_version=CONSENT_WORDING_VERSION,
        wording=CONSENT_WORDING,
        method=active.method if active else (latest.method if latest else None),
        given_at=active.given_at if active else (latest.given_at if latest else None),
        withdrawn_at=None if active else (latest.withdrawn_at if latest else None),
    )
    checks = [
        MyVerificationCheckResponse(
            check_type=check_type,
            label=CHECK_LABELS[check_type],
            status=employee_check_stage(type_statuses.get(check_type, "open"), has_active),  # type: ignore[arg-type]
        )
        for check_type in CHECK_TYPES
    ]
    finished = all(type_statuses.get(check_type, "open") in FINISHED_STATUSES for check_type in CHECK_TYPES)
    return MyVerificationResponse(consent=consent_state, checks=checks, finished=finished)


async def _resolve_education_target(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    check_type: str,
    education_entry_id: Optional[uuid.UUID],
    *,
    require_entry_when_present: bool = True,
) -> tuple[str, Optional[WorkerEducation]]:
    """Validate `education_entry_id` rules and return (item_key, live_entry_or_none)."""
    if check_type != "education":
        if education_entry_id is not None:
            raise ValidationFailedError(
                "education_entry_id",
                f"education_entry_id is only allowed for education checks, not '{check_type}'",
            )
        return "", None

    if education_entry_id is not None:
        entry = (
            await session.execute(
                select(WorkerEducation).where(
                    WorkerEducation.organization_id == organization_id,
                    WorkerEducation.worker_id == worker_id,
                    WorkerEducation.id == education_entry_id,
                    WorkerEducation.removed_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if entry is None:
            raise WorkerNotFoundError("Education entry not found")
        return str(entry.id), entry

    live_entries = await _load_live_education(session, organization_id, worker_id)
    if require_entry_when_present and live_entries:
        raise ValidationFailedError(
            "education_entry_id",
            "Select an education entry for this check",
        )
    return "", None


async def _find_check_row(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    check_type: str,
    item_key: str,
    *,
    for_update: bool = False,
) -> Optional[VerificationCheck]:
    stmt = select(VerificationCheck).where(
        VerificationCheck.organization_id == organization_id,
        VerificationCheck.worker_id == worker_id,
        VerificationCheck.check_type == check_type,
        VerificationCheck.item_key == item_key,
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one_or_none()


# --- HR operations ----------------------------------------------------------------------------


async def get_hr_verification(
    session: AsyncSession, actor: Actor, worker_id: uuid.UUID
) -> HrVerificationResponse:
    worker = await _load_hr_worker(session, actor, worker_id, permissions.VERIFICATION_READ)
    return await _build_hr_response(session, actor, worker)


async def record_check(
    session: AsyncSession,
    actor: Actor,
    worker_id: uuid.UUID,
    check_type: str,
    payload: VerificationCheckUpdate,
) -> HrVerificationResponse:
    validate_check_type(check_type)
    worker = await _load_hr_worker(
        session, actor, worker_id, permissions.VERIFICATION_MANAGE, for_update=True
    )
    await _require_active_consent(session, actor.organization_id, worker.id)

    item_key, entry = await _resolve_education_target(
        session, actor.organization_id, worker.id, check_type, payload.education_entry_id
    )
    if check_type == "education" and entry is None and payload.status not in NO_EDUCATION_ENTRY_STATUSES:
        raise ValidationFailedError(
            "status",
            "Without education entries, education can only be set to 'not_needed' or 'could_not_verify'",
        )

    details = validate_details(check_type, payload.details)
    note = payload.note.strip() if payload.note else None
    note = note or None
    if payload.status in NOTE_REQUIRED_STATUSES and not note:
        raise ValidationFailedError("note", f"A note is required when status is '{payload.status}'")

    row = await _find_check_row(
        session, actor.organization_id, worker.id, check_type, item_key, for_update=True
    )
    old_status = row.status if row is not None else None
    now = datetime.now(timezone.utc)
    if row is None:
        row = VerificationCheck(
            organization_id=actor.organization_id,
            worker_id=worker.id,
            check_type=check_type,
            item_key=item_key,
            item_version=entry.version if entry is not None else None,
            status=payload.status,
            details=details,
            result_note=note,
            checked_by=actor.user_id,
            checked_at=now,
            provider=None,
        )
        session.add(row)
    else:
        row.item_version = entry.version if entry is not None else None
        row.status = payload.status
        row.details = details
        row.result_note = note
        row.checked_by = actor.user_id
        row.checked_at = now
        row.provider = None

    await session.flush()
    target = f"verification_check:{check_type}:{item_key}" if item_key else f"verification_check:{check_type}"
    _log_access(
        session,
        actor,
        worker.id,
        "update",
        target,
        changes=[("status", old_status, payload.status)],
    )
    if payload.status in FINISHED_STATUSES:
        await close_onboarding_if_complete(
            session, actor.organization_id, worker.id, actor_user_id=actor.user_id
        )
    return await _build_hr_response(session, actor, worker)


async def upload_check_proof(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    worker_id: uuid.UUID,
    check_type: str,
    file_name: str,
    content_base64: str,
    *,
    education_entry_id: Optional[uuid.UUID] = None,
) -> HrVerificationResponse:
    validate_check_type(check_type)
    worker = await _load_hr_worker(
        session, actor, worker_id, permissions.VERIFICATION_MANAGE, for_update=True
    )
    await _require_active_consent(session, actor.organization_id, worker.id)
    item_key, entry = await _resolve_education_target(
        session, actor.organization_id, worker.id, check_type, education_entry_id
    )
    content, mime_type, safe_name = decode_scan(
        file_name, content_base64, "file", default_stem=f"{check_type}_proof"
    )
    file_sha256 = hashlib.sha256(content).hexdigest()

    row = await _find_check_row(
        session, actor.organization_id, worker.id, check_type, item_key, for_update=True
    )
    if row is None:
        row = VerificationCheck(
            organization_id=actor.organization_id,
            worker_id=worker.id,
            check_type=check_type,
            item_key=item_key,
            item_version=entry.version if entry is not None else None,
            status="open",
        )
        session.add(row)
        await session.flush()

    old_doc_id = row.proof_document_id
    try:
        new_doc_id = await documents.store_verification_file(
            actor.organization_id,
            row.id,
            file_name=safe_name,
            mime_type=mime_type,
            content=content,
            title=f"Verification proof {CHECK_LABELS[check_type]}",
        )
    except (PeopleServiceError, SQLAlchemyError, OSError):
        await session.rollback()
        raise

    row.proof_document_id = new_doc_id
    row.proof_sha256 = file_sha256
    row.proof_file_name = safe_name
    row.proof_mime_type = mime_type
    await session.flush()

    _log_access(
        session,
        actor,
        worker.id,
        "upload_proof",
        f"verification_check:{row.id}",
        changes=[("proof_document_id", old_doc_id, new_doc_id)],
    )
    return await _build_hr_response(session, actor, worker)


async def get_check_proof_link(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    worker_id: uuid.UUID,
    check_type: str,
    *,
    education_entry_id: Optional[uuid.UUID] = None,
) -> FileLink:
    validate_check_type(check_type)
    worker = await _load_hr_worker(session, actor, worker_id, permissions.VERIFICATION_READ)
    item_key, _ = await _resolve_education_target(
        session,
        actor.organization_id,
        worker.id,
        check_type,
        education_entry_id,
        require_entry_when_present=False,
    )
    row = await _find_check_row(session, actor.organization_id, worker.id, check_type, item_key)
    if row is None or row.proof_document_id is None:
        raise VerificationFileNotFoundError("Proof file not found")
    link = await documents.verification_file_link(
        actor.organization_id, row.id, row.proof_document_id, actor.user_id
    )
    if link is None:
        raise VerificationFileNotFoundError("Proof file not found")
    _log_access(session, actor, worker.id, "open", f"verification_check:{row.id}")
    await session.commit()
    return link


async def record_paper_consent(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    documents: DocumentsClient,
    worker_id: uuid.UUID,
    payload: PaperConsentRequest,
) -> HrVerificationResponse:
    worker = await _load_hr_worker(
        session, actor, worker_id, permissions.VERIFICATION_MANAGE, for_update=True
    )
    wording_version = payload.wording_version or CONSENT_WORDING_VERSION
    if wording_version != CONSENT_WORDING_VERSION:
        raise ConflictError(
            "The consent wording has changed. Use the latest version.",
            code="STALE_CONSENT_WORDING",
        )

    existing = await _active_consent(session, actor.organization_id, worker.id)
    if existing is not None:
        return await _build_hr_response(session, actor, worker)

    zone = await local_time.organization_zone(identity, actor.organization_id)
    today = datetime.now(zone).date()
    given_on = payload.given_on or today
    if given_on > today:
        raise ValidationFailedError("given_on", "Consent date cannot be in the future")
    latest_withdrawn = (
        await session.execute(
            select(VerificationConsent.withdrawn_at)
            .where(
                VerificationConsent.organization_id == actor.organization_id,
                VerificationConsent.worker_id == worker.id,
                VerificationConsent.withdrawn_at.is_not(None),
            )
            .order_by(VerificationConsent.withdrawn_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest_withdrawn is not None:
        withdrawn_utc = (
            latest_withdrawn.replace(tzinfo=timezone.utc)
            if latest_withdrawn.tzinfo is None
            else latest_withdrawn
        )
        withdrawn_on = withdrawn_utc.astimezone(zone).date()
        if given_on < withdrawn_on:
            raise ValidationFailedError(
                "given_on",
                "Consent date cannot be before the latest withdrawal date",
            )
    given_at = (
        datetime.now(timezone.utc)
        if payload.given_on is None
        else datetime(given_on.year, given_on.month, given_on.day, tzinfo=zone).astimezone(timezone.utc)
    )
    note = payload.note.strip() if payload.note else None
    note = note or None

    consent_id = uuid.uuid4()
    scan_doc_id: Optional[uuid.UUID] = None
    scan_sha256: Optional[str] = None
    scan_file_name: Optional[str] = None
    scan_mime_type: Optional[str] = None
    if payload.scan is not None:
        content, mime_type, safe_name = decode_scan(
            payload.scan.file_name, payload.scan.content_base64, "scan", default_stem="consent"
        )
        scan_sha256 = hashlib.sha256(content).hexdigest()
        scan_file_name = safe_name
        scan_mime_type = mime_type
        scan_doc_id = await documents.store_verification_file(
            actor.organization_id,
            consent_id,
            file_name=safe_name,
            mime_type=mime_type,
            content=content,
            title="Verification consent scan",
        )

    session.add(
        VerificationConsent(
            id=consent_id,
            organization_id=actor.organization_id,
            worker_id=worker.id,
            wording_version=wording_version,
            method="paper",
            given_at=given_at,
            recorded_by=actor.user_id,
            note=note,
            scan_document_id=scan_doc_id,
            scan_sha256=scan_sha256,
            scan_file_name=scan_file_name,
            scan_mime_type=scan_mime_type,
        )
    )
    await session.flush()
    _log_access(
        session,
        actor,
        worker.id,
        "consent_given",
        f"verification_consent:{consent_id}",
        changes=[("method", None, "paper"), ("wording_version", None, wording_version)],
    )
    return await _build_hr_response(session, actor, worker)


async def get_consent_scan_link(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    worker_id: uuid.UUID,
    *,
    consent_id: Optional[uuid.UUID] = None,
) -> FileLink:
    worker = await _load_hr_worker(session, actor, worker_id, permissions.VERIFICATION_READ)
    if consent_id is not None:
        consent = (
            await session.execute(
                select(VerificationConsent).where(
                    VerificationConsent.id == consent_id,
                    VerificationConsent.organization_id == actor.organization_id,
                    VerificationConsent.worker_id == worker.id,
                )
            )
        ).scalar_one_or_none()
    else:
        consents = await _load_consents(session, actor.organization_id, worker.id)
        consent = next((c for c in consents if c.scan_document_id is not None), None)
    if consent is None or consent.scan_document_id is None:
        raise VerificationFileNotFoundError("Consent scan not found")

    link = await documents.verification_file_link(
        actor.organization_id, consent.id, consent.scan_document_id, actor.user_id
    )
    if link is None:
        raise VerificationFileNotFoundError("Consent scan not found")
    _log_access(session, actor, worker.id, "open", f"verification_consent:{consent.id}")
    await session.commit()
    return link


async def request_consent(
    session: AsyncSession, actor: Actor, worker_id: uuid.UUID
) -> tuple[Actor, Worker]:
    worker = await _load_hr_worker(session, actor, worker_id, permissions.VERIFICATION_MANAGE)
    if worker.user_id is None:
        raise ConflictError(
            "This employee does not have a login. Record paper consent instead.",
            code="NO_LOGIN",
        )
    active = await _active_consent(session, actor.organization_id, worker.id)
    if active is not None:
        raise ConflictError(
            "This employee already has an active verification consent.",
            code="CONSENT_ALREADY_ACTIVE",
        )
    _log_access(session, actor, worker.id, "consent_requested", f"verification:{worker.id}")
    await session.flush()
    return actor, worker


# --- Employee self-service --------------------------------------------------------------------


async def get_my_verification(session: AsyncSession, actor: Actor) -> MyVerificationResponse:
    worker = await _load_own_worker(session, actor)
    return await _build_my_response(session, actor.organization_id, worker.id)


async def give_my_consent(
    session: AsyncSession, actor: Actor, payload: EmployeeConsentRequest
) -> MyVerificationResponse:
    worker = await _load_own_worker(session, actor, for_update=True)
    if payload.wording_version != CONSENT_WORDING_VERSION:
        raise ConflictError(
            "The consent wording has changed. Please review the latest text before consenting.",
            code="STALE_CONSENT_WORDING",
        )
    existing = await _active_consent(session, actor.organization_id, worker.id)
    if existing is not None:
        return await _build_my_response(session, actor.organization_id, worker.id)

    consent_id = uuid.uuid4()
    session.add(
        VerificationConsent(
            id=consent_id,
            organization_id=actor.organization_id,
            worker_id=worker.id,
            wording_version=CONSENT_WORDING_VERSION,
            method="in_app",
            given_at=datetime.now(timezone.utc),
            recorded_by=actor.user_id,
        )
    )
    await session.flush()
    _log_access(
        session,
        actor,
        worker.id,
        "consent_given",
        f"verification_consent:{consent_id}",
        changes=[("method", None, "in_app"), ("wording_version", None, CONSENT_WORDING_VERSION)],
    )
    return await _build_my_response(session, actor.organization_id, worker.id)


async def withdraw_my_consent(session: AsyncSession, actor: Actor) -> MyVerificationResponse:
    worker = await _load_own_worker(session, actor, for_update=True)
    active = await _active_consent(session, actor.organization_id, worker.id)
    if active is not None:
        active.withdrawn_at = datetime.now(timezone.utc)
        active.withdrawn_by = actor.user_id
        await session.flush()
        _log_access(
            session,
            actor,
            worker.id,
            "consent_withdrawn",
            f"verification_consent:{active.id}",
        )
    return await _build_my_response(session, actor.organization_id, worker.id)
