"""
Service for employee education, certificates, and additional documents (E1-E2).

One generic implementation handles the three entry kinds (`education`, `certificate`, `document`)
through a small `KindSpec` table so validation, access control, soft deletion, file history,
optimistic locking, and verification stay consistent across all three.
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
from typing import Any, Callable, Optional, Type
from urllib.parse import urlsplit
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ConflictError,
    CredentialNotFoundError,
    PeopleServiceError,
    PermissionDeniedError,
    SelfApprovalError,
    ValidationFailedError,
    WorkerNotFoundError,
)
from models.credentials import (
    EDUCATION_FILE_LABELS,
    OTHER_FILE_LABELS,
    WorkerCertificate,
    WorkerCredentialFile,
    WorkerEducation,
    WorkerExtraDocument,
)
from models.training import TrainingCourse, TrainingEnrollment, TrainingSession
from models.worker import Worker, WorkerDocument
import permissions
from schemas.credentials import (
    CertificateHistoryResponse,
    CredentialFileResponse,
    CredentialFileUpload,
    CredentialHistoryFileResponse,
    EarlierUploadResponse,
    EducationHistoryResponse,
    ExtraDocumentHistoryResponse,
    HrCertificateResponse,
    HrCredentialsResponse,
    HrEducationResponse,
    HrExtraDocumentResponse,
    MyCertificateResponse,
    MyCredentialsResponse,
    MyEducationResponse,
    MyExtraDocumentResponse,
    TrainingCertificateResponse,
)
from services import local_time, worker_documents
from services.access_scope import is_own_record, worker_in_scope, worker_scope
from services.documents_client import DocumentsClient, FileLink
from services.identity_client import Actor, IdentityClient
from services.outbox_tasks import close_onboarding_if_complete
from services.scan_files import decode_scan

TO_VERIFY, VERIFIED, REJECTED = "to_verify", "verified", "rejected"
MAX_ENTRIES_PER_KIND = 50
MAX_FILES_PER_ENTRY = 10
MIN_YEAR = 1950
MAX_YEAR_OFFSET = 10
DEFAULT_CGPA_OUT_OF = Decimal("10")

SCHOOL_LEVELS = frozenset(("class_10", "class_12"))
HIGHER_LEVELS = frozenset(("iti", "diploma", "graduation", "post_graduation", "phd", "other"))
LEVEL_RANK: dict[str, int] = {
    "phd": 0,
    "post_graduation": 1,
    "graduation": 2,
    "diploma": 3,
    "iti": 4,
    "class_12": 5,
    "class_10": 6,
    "other": 7,
}
EDUCATION_LEVEL_FIELDS: dict[str, frozenset[str]] = {
    "class_10": frozenset(("board",)),
    "class_12": frozenset(("board", "stream")),
    **{level: frozenset(("degree", "specialisation")) for level in HIGHER_LEVELS},
}
ALL_LEVEL_RESTRICTED_FIELDS = frozenset(("board", "stream", "degree", "specialisation"))

CredentialEntry = WorkerEducation | WorkerCertificate | WorkerExtraDocument
NoticeArgs = tuple[Actor, str, uuid.UUID, Worker, bool]


@dataclass(frozen=True)
class KindSpec:
    kind: str
    path_segment: str
    model: Type[CredentialEntry]
    file_labels: tuple[str, ...]
    file_title: str
    allows_link_for_verify: bool
    supports_hr_only: bool
    hr_schema: Type[Any]
    my_schema: Type[Any]
    history_schema: Type[Any]
    extra_fields: Callable[[Any, date], dict[str, Any]]


def _is_expired(expires_on: Optional[date], today: date) -> bool:
    return expires_on is not None and expires_on < today


def _education_fields(entry: WorkerEducation, _today: date) -> dict[str, Any]:
    return {
        "level": entry.level,
        "institution": entry.institution,
        "board": entry.board,
        "stream": entry.stream,
        "degree": entry.degree,
        "specialisation": entry.specialisation,
        "start_year": entry.start_year,
        "end_year": entry.end_year,
        "still_studying": entry.still_studying,
        "marks_type": entry.marks_type,
        "marks_value": float(entry.marks_value) if entry.marks_value is not None else None,
        "marks_out_of": float(entry.marks_out_of) if entry.marks_out_of is not None else None,
        "roll_number": entry.roll_number,
    }


def _certificate_fields(entry: WorkerCertificate, today: date) -> dict[str, Any]:
    return {
        "name": entry.name,
        "issued_by": entry.issued_by,
        "certificate_number": entry.certificate_number,
        "issued_on": entry.issued_on,
        "expires_on": entry.expires_on,
        "is_expired": _is_expired(entry.expires_on, today),
        "link": entry.link,
    }


def _document_fields(entry: WorkerExtraDocument, today: date) -> dict[str, Any]:
    return {
        "name": entry.name,
        "document_type": entry.document_type,
        "note": entry.note,
        "issued_on": entry.issued_on,
        "expires_on": entry.expires_on,
        "is_expired": _is_expired(entry.expires_on, today),
        "hr_only": entry.hr_only,
    }


KINDS: dict[str, KindSpec] = {
    "education": KindSpec(
        kind="education",
        path_segment="education",
        model=WorkerEducation,
        file_labels=EDUCATION_FILE_LABELS,
        file_title="Employee education file",
        allows_link_for_verify=False,
        supports_hr_only=False,
        hr_schema=HrEducationResponse,
        my_schema=MyEducationResponse,
        history_schema=EducationHistoryResponse,
        extra_fields=_education_fields,
    ),
    "certificate": KindSpec(
        kind="certificate",
        path_segment="certificates",
        model=WorkerCertificate,
        file_labels=OTHER_FILE_LABELS,
        file_title="Employee certificate file",
        allows_link_for_verify=True,
        supports_hr_only=False,
        hr_schema=HrCertificateResponse,
        my_schema=MyCertificateResponse,
        history_schema=CertificateHistoryResponse,
        extra_fields=_certificate_fields,
    ),
    "document": KindSpec(
        kind="document",
        path_segment="extra-documents",
        model=WorkerExtraDocument,
        file_labels=OTHER_FILE_LABELS,
        file_title="Employee document file",
        allows_link_for_verify=False,
        supports_hr_only=True,
        hr_schema=HrExtraDocumentResponse,
        my_schema=MyExtraDocumentResponse,
        history_schema=ExtraDocumentHistoryResponse,
        extra_fields=_document_fields,
    ),
}


# --- Helpers: validation, normalization, serialization ----------------------------------------


def _clean_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _require_text(value: Optional[str], field: str, label: str) -> str:
    cleaned = _clean_optional_text(value)
    if not cleaned:
        raise ValidationFailedError(field, f"{label} is required")
    return cleaned


def _normalize_url(raw: Optional[str]) -> Optional[str]:
    cleaned = _clean_optional_text(raw)
    if cleaned is None:
        return None
    if len(cleaned) > 500:
        raise ValidationFailedError("link", "Link must be 500 characters or fewer")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        raise ValidationFailedError("link", "Link must be a valid http or https URL")
    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise ValidationFailedError("link", "Link must be a valid http or https URL") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValidationFailedError("link", "Link must start with http:// or https://")
    return cleaned


def _check_date_order(issued_on: Optional[date], expires_on: Optional[date]) -> None:
    if issued_on is not None and expires_on is not None and expires_on < issued_on:
        raise ValidationFailedError("expires_on", "Expiry date cannot be before issue date")


def _check_year(value: Optional[int], field: str, max_year: int) -> None:
    if value is None:
        return
    if value < MIN_YEAR or value > max_year:
        raise ValidationFailedError(field, f"Year must be between {MIN_YEAR} and {max_year}")


def _validate_and_apply_education(
    entry: WorkerEducation, fields: dict[str, Any], *, is_create: bool, current_year: int
) -> bool:
    """Validate and apply education fields to `entry`; return True when any value changed."""
    if is_create:
        level = fields["level"]
        institution = _require_text(fields.get("institution"), "institution", "Institution")
    else:
        if "level" in fields and fields["level"] is None:
            raise ValidationFailedError("level", "Level cannot be empty")
        if "institution" in fields and fields["institution"] is None:
            raise ValidationFailedError("institution", "Institution cannot be empty")
        if "still_studying" in fields and fields["still_studying"] is None:
            raise ValidationFailedError("still_studying", "Still studying must be true or false")
        level = fields.get("level", entry.level)
        institution = _require_text(
            fields["institution"] if "institution" in fields else entry.institution,
            "institution",
            "Institution",
        )

    allowed = EDUCATION_LEVEL_FIELDS[level]
    for field in ALL_LEVEL_RESTRICTED_FIELDS:
        if field in fields and fields[field] is not None and field not in allowed:
            raise ValidationFailedError(field, f"'{field}' is not valid for level '{level}'")

    new_values: dict[str, Any] = {"level": level, "institution": institution}
    for field in ALL_LEVEL_RESTRICTED_FIELDS:
        if field not in allowed:
            new_values[field] = None
        elif field in fields:
            new_values[field] = _clean_optional_text(fields[field])
        else:
            new_values[field] = None if is_create else getattr(entry, field)

    if level in SCHOOL_LEVELS and not new_values["board"]:
        raise ValidationFailedError("board", "Board is required for class 10 and class 12")
    if level in HIGHER_LEVELS and not new_values["degree"]:
        raise ValidationFailedError("degree", "Degree name is required for this level")

    max_year = current_year + MAX_YEAR_OFFSET
    start_year = fields["start_year"] if "start_year" in fields else (None if is_create else entry.start_year)
    still_studying = bool(
        fields["still_studying"] if "still_studying" in fields else (False if is_create else entry.still_studying)
    )
    if still_studying:
        if "end_year" in fields and fields["end_year"] is not None:
            raise ValidationFailedError("end_year", "Leave end year empty while still studying")
        end_year = None
    else:
        end_year = fields["end_year"] if "end_year" in fields else (None if is_create else entry.end_year)

    _check_year(start_year, "start_year", max_year)
    _check_year(end_year, "end_year", max_year)
    if start_year is not None and end_year is not None and end_year < start_year:
        raise ValidationFailedError("end_year", "End year cannot be before start year")

    new_values["start_year"] = start_year
    new_values["end_year"] = end_year
    new_values["still_studying"] = still_studying

    marks_type = fields["marks_type"] if "marks_type" in fields else (None if is_create else entry.marks_type)
    marks_value = fields["marks_value"] if "marks_value" in fields else (None if is_create else entry.marks_value)
    raw_out_of = fields["marks_out_of"] if "marks_out_of" in fields else (None if is_create else entry.marks_out_of)

    if marks_type is None:
        if "marks_value" in fields and fields["marks_value"] is not None:
            raise ValidationFailedError("marks_type", "Choose percent or cgpa when entering marks")
        if "marks_out_of" in fields and fields["marks_out_of"] is not None:
            raise ValidationFailedError("marks_out_of", "Choose cgpa before setting marks out of")
        if not is_create and "marks_type" in fields:
            marks_value = None
            raw_out_of = None
        elif marks_value is not None:
            raise ValidationFailedError("marks_type", "Choose percent or cgpa when entering marks")
        marks_out_of = None
    elif marks_type == "percent":
        if "marks_out_of" in fields and fields["marks_out_of"] is not None:
            raise ValidationFailedError("marks_out_of", "Marks out of is only used for CGPA")
        marks_out_of = None
        if marks_value is not None and not (Decimal("0") <= marks_value <= Decimal("100")):
            raise ValidationFailedError("marks_value", "Percentage must be between 0 and 100")
    else:
        marks_out_of = DEFAULT_CGPA_OUT_OF if raw_out_of is None else raw_out_of
        if marks_out_of <= Decimal("0"):
            raise ValidationFailedError("marks_out_of", "Marks out of must be greater than 0")
        if marks_value is not None and not (Decimal("0") <= marks_value <= marks_out_of):
            raise ValidationFailedError("marks_value", f"CGPA must be between 0 and {marks_out_of}")

    new_values["marks_type"] = marks_type
    new_values["marks_value"] = marks_value
    new_values["marks_out_of"] = marks_out_of
    if "roll_number" in fields:
        new_values["roll_number"] = _clean_optional_text(fields["roll_number"])
    elif is_create:
        new_values["roll_number"] = None

    changed = False
    for key, value in new_values.items():
        if getattr(entry, key) != value:
            setattr(entry, key, value)
            changed = True
    return changed


def _validate_and_apply_certificate(
    entry: WorkerCertificate, fields: dict[str, Any], *, is_create: bool
) -> bool:
    if is_create:
        name = _require_text(fields.get("name"), "name", "Certificate name")
    else:
        if "name" in fields and fields["name"] is None:
            raise ValidationFailedError("name", "Certificate name cannot be empty")
        name = _require_text(fields["name"] if "name" in fields else entry.name, "name", "Certificate name")

    issued_on = fields["issued_on"] if "issued_on" in fields else (None if is_create else entry.issued_on)
    expires_on = fields["expires_on"] if "expires_on" in fields else (None if is_create else entry.expires_on)
    _check_date_order(issued_on, expires_on)

    new_values: dict[str, Any] = {
        "name": name,
        "issued_on": issued_on,
        "expires_on": expires_on,
    }
    for field in ("issued_by", "certificate_number"):
        if field in fields:
            new_values[field] = _clean_optional_text(fields[field])
        elif is_create:
            new_values[field] = None
    if "link" in fields:
        new_values["link"] = _normalize_url(fields["link"])
    elif is_create:
        new_values["link"] = None

    changed = False
    for key, value in new_values.items():
        if getattr(entry, key) != value:
            setattr(entry, key, value)
            changed = True
    return changed


def _validate_and_apply_document(
    entry: WorkerExtraDocument,
    fields: dict[str, Any],
    *,
    is_create: bool,
    actor: Actor,
    worker: Worker,
    self_service: bool,
) -> bool:
    if is_create:
        name = _require_text(fields.get("name"), "name", "Document name")
        document_type = fields["document_type"]
    else:
        if "name" in fields and fields["name"] is None:
            raise ValidationFailedError("name", "Document name cannot be empty")
        if "document_type" in fields and fields["document_type"] is None:
            raise ValidationFailedError("document_type", "Document type cannot be empty")
        if "hr_only" in fields and fields["hr_only"] is None:
            raise ValidationFailedError("hr_only", "hr_only must be true or false")
        name = _require_text(fields["name"] if "name" in fields else entry.name, "name", "Document name")
        document_type = fields.get("document_type", entry.document_type)

    issued_on = fields["issued_on"] if "issued_on" in fields else (None if is_create else entry.issued_on)
    expires_on = fields["expires_on"] if "expires_on" in fields else (None if is_create else entry.expires_on)
    _check_date_order(issued_on, expires_on)

    if "hr_only" in fields and fields["hr_only"] is True:
        if self_service:
            raise PermissionDeniedError(permissions.EMPLOYEE_FILE_MANAGE)
        if is_own_record(actor, worker):
            raise ConflictError("You cannot mark your own document as HR only", code="HR_ONLY_FORBIDDEN")
        if not is_create and worker.user_id is not None and entry.created_by == worker.user_id:
            raise ConflictError(
                "A document uploaded by the employee cannot be hidden from them", code="HR_ONLY_FORBIDDEN"
            )

    new_values: dict[str, Any] = {
        "name": name,
        "document_type": document_type,
        "issued_on": issued_on,
        "expires_on": expires_on,
    }
    if "note" in fields:
        new_values["note"] = _clean_optional_text(fields["note"])
    elif is_create:
        new_values["note"] = None
    if "hr_only" in fields:
        new_values["hr_only"] = bool(fields["hr_only"])
    elif is_create:
        new_values["hr_only"] = False

    changed = False
    for key, value in new_values.items():
        if getattr(entry, key) != value:
            setattr(entry, key, value)
            changed = True
    return changed


def _apply_fields(
    spec: KindSpec,
    entry: CredentialEntry,
    fields: dict[str, Any],
    *,
    is_create: bool,
    actor: Actor,
    worker: Worker,
    self_service: bool,
    current_year: int,
) -> bool:
    if spec.kind == "education":
        return _validate_and_apply_education(entry, fields, is_create=is_create, current_year=current_year)
    if spec.kind == "certificate":
        return _validate_and_apply_certificate(entry, fields, is_create=is_create)
    return _validate_and_apply_document(
        entry, fields, is_create=is_create, actor=actor, worker=worker, self_service=self_service
    )


def _reset_to_verify(entry: CredentialEntry) -> None:
    entry.status = TO_VERIFY
    entry.rejection_reason = None
    entry.checked_by = None
    entry.checked_at = None
    entry.version += 1


def _is_hidden_hr_only(spec: KindSpec, entry: CredentialEntry, actor: Actor, worker: Worker) -> bool:
    return spec.supports_hr_only and getattr(entry, "hr_only", False) and is_own_record(actor, worker)


def _may_remove(actor: Actor, worker: Worker, item: CredentialEntry | WorkerCredentialFile) -> bool:
    """About oneself, from either side: only what one added, and not once somebody has verified it."""
    if not is_own_record(actor, worker):
        return True
    added_by = item.uploaded_by if isinstance(item, WorkerCredentialFile) else item.created_by
    return added_by == actor.user_id and not item.was_verified


def _check_removable(actor: Actor, worker: Worker, item: CredentialEntry | WorkerCredentialFile) -> None:
    if _may_remove(actor, worker, item):
        return
    if item.was_verified:
        raise ConflictError("This was verified, so only HR can remove it", code="ENTRY_VERIFIED")
    raise ConflictError("This was added by HR, so only HR can remove it", code="ENTRY_ADDED_BY_HR")


def _file_response(actor: Actor, worker: Worker, file_row: WorkerCredentialFile) -> CredentialFileResponse:
    return CredentialFileResponse(
        id=file_row.id,
        label=file_row.label,
        file_name=file_row.file_name,
        mime_type=file_row.mime_type,
        size=file_row.size,
        uploaded_at=file_row.uploaded_at,
        can_remove=_may_remove(actor, worker, file_row),
    )


def _history_file_response(
    actor: Actor, worker: Worker, file_row: WorkerCredentialFile
) -> CredentialHistoryFileResponse:
    return CredentialHistoryFileResponse(
        id=file_row.id,
        label=file_row.label,
        file_name=file_row.file_name,
        mime_type=file_row.mime_type,
        size=file_row.size,
        uploaded_at=file_row.uploaded_at,
        can_remove=file_row.removed_at is None and _may_remove(actor, worker, file_row),
        uploaded_by=file_row.uploaded_by,
        removed_by=file_row.removed_by,
        removed_at=file_row.removed_at,
        is_removed=file_row.removed_at is not None,
    )


def _serialize_entry(
    actor: Actor,
    spec: KindSpec,
    entry: CredentialEntry,
    worker: Worker,
    files: list[WorkerCredentialFile],
    today: date,
    *,
    hr_view: bool,
    include_history: bool = False,
) -> Any:
    common: dict[str, Any] = {
        "id": entry.id,
        "status": entry.status,
        "rejection_reason": entry.rejection_reason,
        "version": entry.version,
        "created_by_self": worker.user_id is not None and entry.created_by == worker.user_id,
        "can_remove": _may_remove(actor, worker, entry),
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
        "checked_at": entry.checked_at,
        **spec.extra_fields(entry, today),
    }
    if include_history:
        return spec.history_schema(
            **common,
            added_by=entry.created_by,
            checked_by=entry.checked_by,
            files=[_history_file_response(actor, worker, f) for f in files],
        )
    live_files = [_file_response(actor, worker, f) for f in files if f.removed_at is None]
    if hr_view:
        return spec.hr_schema(**common, added_by=entry.created_by, checked_by=entry.checked_by, files=live_files)
    return spec.my_schema(**common, files=live_files)


def _sort_education(entries: list[WorkerEducation]) -> list[WorkerEducation]:
    return sorted(
        entries,
        key=lambda e: (
            LEVEL_RANK.get(e.level, 99),
            -(e.end_year if e.end_year is not None else 9999),
            -(e.created_at.timestamp() if e.created_at is not None else 0.0),
        ),
    )


# --- DB loading helpers -----------------------------------------------------------------------


async def _own_worker(session: AsyncSession, actor: Actor) -> Worker:
    worker = (
        await session.execute(
            select(Worker).where(Worker.organization_id == actor.organization_id, Worker.user_id == actor.user_id)
        )
    ).scalar_one_or_none()
    if worker is None:
        raise WorkerNotFoundError()
    return worker


async def _resolve_worker(
    session: AsyncSession,
    actor: Actor,
    worker_id: Optional[uuid.UUID],
    *needed_permissions: str,
    self_service: bool,
) -> Worker:
    if self_service:
        return await _own_worker(session, actor)
    if worker_id is None:
        raise WorkerNotFoundError()
    return await worker_in_scope(session, actor, worker_id, *needed_permissions)


async def _load_entry(
    session: AsyncSession,
    spec: KindSpec,
    actor: Actor,
    worker: Worker,
    entry_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> CredentialEntry:
    query = select(spec.model).where(
        spec.model.id == entry_id,
        spec.model.organization_id == actor.organization_id,
        spec.model.worker_id == worker.id,
        spec.model.removed_at.is_(None),
    )
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    entry = (await session.execute(query)).scalar_one_or_none()
    if entry is None or _is_hidden_hr_only(spec, entry, actor, worker):
        raise CredentialNotFoundError()
    return entry


async def _load_files_map(
    session: AsyncSession,
    organization_id: uuid.UUID,
    entry_kind: str,
    entry_ids: list[uuid.UUID],
    *,
    include_removed: bool = False,
) -> dict[uuid.UUID, list[WorkerCredentialFile]]:
    if not entry_ids:
        return {}
    query = select(WorkerCredentialFile).where(
        WorkerCredentialFile.organization_id == organization_id,
        WorkerCredentialFile.entry_kind == entry_kind,
        WorkerCredentialFile.entry_id.in_(entry_ids),
    )
    if not include_removed:
        query = query.where(WorkerCredentialFile.removed_at.is_(None))
    rows = (await session.execute(query.order_by(WorkerCredentialFile.uploaded_at.asc()))).scalars().all()
    grouped: dict[uuid.UUID, list[WorkerCredentialFile]] = {}
    for row in rows:
        grouped.setdefault(row.entry_id, []).append(row)
    return grouped


async def _live_entry_count(
    session: AsyncSession, spec: KindSpec, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> int:
    return int(
        (
            await session.execute(
                select(func.count(spec.model.id)).where(
                    spec.model.organization_id == organization_id,
                    spec.model.worker_id == worker_id,
                    spec.model.removed_at.is_(None),
                )
            )
        ).scalar_one()
    )


async def _live_file_count(
    session: AsyncSession, organization_id: uuid.UUID, entry_kind: str, entry_id: uuid.UUID
) -> int:
    return int(
        (
            await session.execute(
                select(func.count(WorkerCredentialFile.id)).where(
                    WorkerCredentialFile.organization_id == organization_id,
                    WorkerCredentialFile.entry_kind == entry_kind,
                    WorkerCredentialFile.entry_id == entry_id,
                    WorkerCredentialFile.removed_at.is_(None),
                )
            )
        ).scalar_one()
    )


async def _today_for_org(identity: IdentityClient, organization_id: uuid.UUID) -> date:
    zone = await local_time.organization_zone(identity, organization_id)
    return datetime.now(zone).date()


async def _training_certificates(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID, today: date
) -> list[TrainingCertificateResponse]:
    rows = (
        await session.execute(
            select(TrainingEnrollment, TrainingCourse)
            .join(TrainingSession, TrainingSession.id == TrainingEnrollment.session_id)
            .join(TrainingCourse, TrainingCourse.id == TrainingSession.course_id)
            .where(
                TrainingEnrollment.organization_id == organization_id,
                TrainingEnrollment.worker_id == worker_id,
                TrainingEnrollment.certificate_number.is_not(None),
                TrainingEnrollment.certificate_number != "",
            )
            .order_by(
                TrainingEnrollment.certificate_issued_on.desc(),  # NULLs last on MySQL, which has no NULLS LAST
                TrainingEnrollment.created_at.desc(),
            )
        )
    ).all()
    return [
        TrainingCertificateResponse(
            enrollment_id=enrollment.id,
            course_id=course.id,
            course_title=course.title,
            course_code=course.code,
            certificate_number=enrollment.certificate_number or "",
            issued_on=enrollment.certificate_issued_on,
            expires_on=enrollment.certificate_expires_on,
            is_expired=_is_expired(enrollment.certificate_expires_on, today),
            has_file=enrollment.certificate_document_id is not None,
        )
        for enrollment, course in rows
    ]


async def _earlier_upload(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID
) -> Optional[EarlierUploadResponse]:
    doc = (
        await session.execute(
            select(WorkerDocument).where(
                WorkerDocument.organization_id == organization_id,
                WorkerDocument.worker_id == worker_id,
                WorkerDocument.document_type == worker_documents.EDUCATION_TYPE,
            )
        )
    ).scalar_one_or_none()
    if doc is None or doc.document_id is None:
        return None
    return EarlierUploadResponse(
        file_name=doc.file_name,
        status=doc.status,
        verified_at=doc.verified_at,
        read_only=True,
    )


async def _list_kind_rows(
    session: AsyncSession, spec: KindSpec, actor: Actor, worker: Worker
) -> list[CredentialEntry]:
    query = select(spec.model).where(
        spec.model.organization_id == actor.organization_id,
        spec.model.worker_id == worker.id,
        spec.model.removed_at.is_(None),
    )
    if spec.supports_hr_only and is_own_record(actor, worker):
        query = query.where(spec.model.hr_only.is_(False))
    rows = list((await session.execute(query.order_by(spec.model.created_at.desc()))).scalars().all())
    if spec.kind == "education":
        return _sort_education(rows)
    return rows


# --- Public operations ------------------------------------------------------------------------


async def get_credentials(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> HrCredentialsResponse | MyCredentialsResponse:
    worker = await _resolve_worker(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_READ, self_service=self_service
    )
    today = await _today_for_org(identity, actor.organization_id)
    hr_view = not self_service

    edu_rows = await _list_kind_rows(session, KINDS["education"], actor, worker)
    cert_rows = await _list_kind_rows(session, KINDS["certificate"], actor, worker)
    doc_rows = await _list_kind_rows(session, KINDS["document"], actor, worker)

    edu_files = await _load_files_map(session, actor.organization_id, "education", [e.id for e in edu_rows])
    cert_files = await _load_files_map(session, actor.organization_id, "certificate", [e.id for e in cert_rows])
    doc_files = await _load_files_map(session, actor.organization_id, "document", [e.id for e in doc_rows])

    include_training = self_service or worker_scope(actor, permissions.TRAINING_READ).covers(worker)
    training_certs = (
        await _training_certificates(session, actor.organization_id, worker.id, today)
        if include_training
        else []
    )
    earlier = await _earlier_upload(session, actor.organization_id, worker.id)

    payload = {
        "education": [
            _serialize_entry(actor, KINDS["education"], e, worker, edu_files.get(e.id, []), today, hr_view=hr_view)
            for e in edu_rows
        ],
        "certificates": [
            _serialize_entry(actor, KINDS["certificate"], e, worker, cert_files.get(e.id, []), today, hr_view=hr_view)
            for e in cert_rows
        ],
        "documents": [
            _serialize_entry(actor, KINDS["document"], e, worker, doc_files.get(e.id, []), today, hr_view=hr_view)
            for e in doc_rows
        ],
        "training_certificates": training_certs,
        "earlier_upload": earlier,
        "can_manage": (
            actor.has(permissions.EMPLOYEE_FILE_SUBMIT_OWN)
            if self_service
            else worker_scope(actor, permissions.EMPLOYEE_FILE_MANAGE).covers(worker)
        ),
        "can_verify": (
            False
            if self_service
            else (
                worker_scope(actor, permissions.EMPLOYEE_FILE_VERIFY).covers(worker)
                and not is_own_record(actor, worker)
            )
        ),
    }
    if hr_view:
        return HrCredentialsResponse(**payload)
    return MyCredentialsResponse(**payload)


async def create_entry(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    spec: KindSpec,
    data: Any,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> Any:
    worker = await _resolve_worker(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_MANAGE, self_service=self_service
    )
    if await _live_entry_count(session, spec, actor.organization_id, worker.id) >= MAX_ENTRIES_PER_KIND:
        raise ConflictError(f"At most {MAX_ENTRIES_PER_KIND} entries are allowed per section", code="ENTRY_LIMIT")

    today = await _today_for_org(identity, actor.organization_id)
    entry = spec.model(
        organization_id=actor.organization_id,
        worker_id=worker.id,
        status=TO_VERIFY,
        version=1,
        created_by=actor.user_id,
    )
    fields = data.model_dump(exclude_unset=False)
    _apply_fields(
        spec, entry, fields, is_create=True, actor=actor, worker=worker, self_service=self_service, current_year=today.year
    )
    session.add(entry)
    await session.flush()
    await session.refresh(entry)
    worker_documents.log_access(session, actor, worker.id, "create", f"{spec.kind}:{entry.id}")
    return _serialize_entry(actor, spec, entry, worker, [], today, hr_view=not self_service)


async def update_entry(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    spec: KindSpec,
    entry_id: uuid.UUID,
    data: Any,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> Any:
    worker = await _resolve_worker(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_MANAGE, self_service=self_service
    )
    entry = await _load_entry(session, spec, actor, worker, entry_id, for_update=True)
    today = await _today_for_org(identity, actor.organization_id)
    fields = data.model_dump(exclude_unset=True)
    if fields.get("hr_only") and worker.user_id is not None:
        live = (await _load_files_map(session, actor.organization_id, spec.kind, [entry.id])).get(entry.id, [])
        if any(f.uploaded_by == worker.user_id for f in live):
            raise ConflictError(
                "A document with files the employee uploaded cannot be hidden from them", code="HR_ONLY_FORBIDDEN"
            )
    changed = _apply_fields(
        spec,
        entry,
        fields,
        is_create=False,
        actor=actor,
        worker=worker,
        self_service=self_service,
        current_year=today.year,
    )
    if changed:
        _reset_to_verify(entry)
        await session.flush()
        await session.refresh(entry)
        worker_documents.log_access(session, actor, worker.id, "update", f"{spec.kind}:{entry.id}")

    files = (await _load_files_map(session, actor.organization_id, spec.kind, [entry.id])).get(entry.id, [])
    return _serialize_entry(actor, spec, entry, worker, files, today, hr_view=not self_service)


async def delete_entry(
    session: AsyncSession,
    actor: Actor,
    spec: KindSpec,
    entry_id: uuid.UUID,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> None:
    worker = await _resolve_worker(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_MANAGE, self_service=self_service
    )
    entry = await _load_entry(session, spec, actor, worker, entry_id, for_update=True)
    _check_removable(actor, worker, entry)
    entry.removed_by = actor.user_id
    entry.removed_at = datetime.now(timezone.utc)
    entry.version += 1
    await session.flush()
    worker_documents.log_access(session, actor, worker.id, "delete", f"{spec.kind}:{entry.id}")


async def upload_file(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    documents: DocumentsClient,
    spec: KindSpec,
    entry_id: uuid.UUID,
    payload: CredentialFileUpload,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> Any:
    try:
        worker = await _resolve_worker(
            session, actor, worker_id, permissions.EMPLOYEE_FILE_MANAGE, self_service=self_service
        )
        entry = await _load_entry(session, spec, actor, worker, entry_id, for_update=True)
        if payload.label not in spec.file_labels:
            allowed = ", ".join(spec.file_labels)
            raise ValidationFailedError("label", f"Label must be one of: {allowed}")
        if await _live_file_count(session, actor.organization_id, spec.kind, entry.id) >= MAX_FILES_PER_ENTRY:
            raise ConflictError(f"At most {MAX_FILES_PER_ENTRY} files are allowed per entry", code="FILE_LIMIT")

        content, mime_type, safe_name = decode_scan(payload.file_name, payload.content_base64, "content_base64")
        doc_id = await documents.store_credential_file(
            actor.organization_id,
            entry.id,
            file_name=safe_name,
            mime_type=mime_type,
            content=content,
            title=spec.file_title,
        )
        file_row = WorkerCredentialFile(
            organization_id=actor.organization_id,
            worker_id=worker.id,
            entry_kind=spec.kind,
            entry_id=entry.id,
            label=payload.label,
            file_name=safe_name,
            mime_type=mime_type,
            size=len(content),
            document_id=doc_id,
            sha256=hashlib.sha256(content).hexdigest(),
            uploaded_by=actor.user_id,
        )
        session.add(file_row)
        _reset_to_verify(entry)
        await session.flush()
        await session.refresh(entry)
        worker_documents.log_access(session, actor, worker.id, "upload", f"{spec.kind}:{entry.id}")
    except (PeopleServiceError, SQLAlchemyError):
        await session.rollback()
        raise

    today = await _today_for_org(identity, actor.organization_id)
    files = (await _load_files_map(session, actor.organization_id, spec.kind, [entry.id])).get(entry.id, [])
    return _serialize_entry(actor, spec, entry, worker, files, today, hr_view=not self_service)


async def delete_file(
    session: AsyncSession,
    actor: Actor,
    spec: KindSpec,
    entry_id: uuid.UUID,
    file_id: uuid.UUID,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> None:
    worker = await _resolve_worker(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_MANAGE, self_service=self_service
    )
    entry = await _load_entry(session, spec, actor, worker, entry_id, for_update=True)
    file_row = (
        await session.execute(
            select(WorkerCredentialFile)
            .where(
                WorkerCredentialFile.id == file_id,
                WorkerCredentialFile.organization_id == actor.organization_id,
                WorkerCredentialFile.worker_id == worker.id,
                WorkerCredentialFile.entry_kind == spec.kind,
                WorkerCredentialFile.entry_id == entry.id,
                WorkerCredentialFile.removed_at.is_(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if file_row is None:
        raise CredentialNotFoundError("File not found")
    _check_removable(actor, worker, file_row)

    file_row.removed_by = actor.user_id
    file_row.removed_at = datetime.now(timezone.utc)
    _reset_to_verify(entry)
    await session.flush()
    worker_documents.log_access(session, actor, worker.id, "delete", f"{spec.kind}:{entry.id}")


async def get_file_link(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    spec: KindSpec,
    entry_id: uuid.UUID,
    file_id: uuid.UUID,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> FileLink:
    worker = await _resolve_worker(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_READ, self_service=self_service
    )
    entry = await _load_entry(session, spec, actor, worker, entry_id)

    allow_removed = False
    if not self_service:
        allow_removed = (
            worker_scope(actor, permissions.EMPLOYEE_FILE_MANAGE).covers(worker)
            or worker_scope(actor, permissions.EMPLOYEE_FILE_VERIFY).covers(worker)
        )
    query = select(WorkerCredentialFile).where(
        WorkerCredentialFile.id == file_id,
        WorkerCredentialFile.organization_id == actor.organization_id,
        WorkerCredentialFile.worker_id == worker.id,
        WorkerCredentialFile.entry_kind == spec.kind,
        WorkerCredentialFile.entry_id == entry.id,
    )
    if not allow_removed:
        query = query.where(WorkerCredentialFile.removed_at.is_(None))
    file_row = (await session.execute(query)).scalar_one_or_none()
    if file_row is None:
        raise CredentialNotFoundError("File not found")

    link = await documents.credential_file_link(
        actor.organization_id, entry.id, file_row.document_id, actor.user_id
    )
    if link is None:
        raise CredentialNotFoundError("File not found")
    worker_documents.log_access(session, actor, worker.id, "open", f"{spec.kind}:{entry.id}")
    await session.commit()
    return link


async def get_earlier_upload_link(
    session: AsyncSession,
    actor: Actor,
    documents: DocumentsClient,
    *,
    worker_id: Optional[uuid.UUID],
    self_service: bool,
) -> FileLink:
    worker = await _resolve_worker(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_READ, self_service=self_service
    )
    doc = (
        await session.execute(
            select(WorkerDocument).where(
                WorkerDocument.organization_id == actor.organization_id,
                WorkerDocument.worker_id == worker.id,
                WorkerDocument.document_type == worker_documents.EDUCATION_TYPE,
            )
        )
    ).scalar_one_or_none()
    if doc is None or doc.document_id is None:
        raise CredentialNotFoundError("No earlier education upload found")
    link = await documents.employee_file_link(
        actor.organization_id, worker.id, doc.document_id, actor.user_id
    )
    if link is None:
        raise CredentialNotFoundError("No earlier education upload found")
    worker_documents.log_access(session, actor, worker.id, "open", f"document:{worker_documents.EDUCATION_TYPE}")
    await session.commit()
    return link


async def _mark_verified(session: AsyncSession, spec: KindSpec, entry: CredentialEntry, value: bool) -> None:
    entry.was_verified = value
    files = await _load_files_map(session, entry.organization_id, spec.kind, [entry.id])
    for file_row in files.get(entry.id, []):
        file_row.was_verified = value


async def verify_entry(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    spec: KindSpec,
    worker_id: uuid.UUID,
    entry_id: uuid.UUID,
    expected_version: int,
) -> Any:
    worker = await worker_in_scope(session, actor, worker_id, permissions.EMPLOYEE_FILE_VERIFY)
    entry = await _load_entry(session, spec, actor, worker, entry_id, for_update=True)
    if is_own_record(actor, worker):
        raise SelfApprovalError("You cannot verify your own records")
    if entry.version != expected_version:
        raise ConflictError("This entry was changed. Reload and try again.", code="ENTRY_CHANGED")
    if entry.status not in (TO_VERIFY, REJECTED):
        raise ConflictError(f"Entry is already {entry.status}", code="ENTRY_STATE")

    live_count = await _live_file_count(session, actor.organization_id, spec.kind, entry.id)
    has_link = spec.allows_link_for_verify and bool(getattr(entry, "link", None))
    if live_count == 0 and not has_link:
        message = (
            "Attach at least one file or add a verification link before verifying"
            if spec.allows_link_for_verify
            else "Attach at least one file before verifying"
        )
        raise ConflictError(message, code="ENTRY_INCOMPLETE")

    await _mark_verified(session, spec, entry, True)
    entry.status = VERIFIED
    entry.checked_by = actor.user_id
    entry.checked_at = datetime.now(timezone.utc)
    entry.rejection_reason = None
    entry.version += 1
    await session.flush()
    await session.refresh(entry)
    worker_documents.log_access(session, actor, worker.id, "verify", f"{spec.kind}:{entry.id}")
    if spec.kind == "education":
        await close_onboarding_if_complete(session, actor.organization_id, worker.id, actor_user_id=actor.user_id)

    today = await _today_for_org(identity, actor.organization_id)
    files = (await _load_files_map(session, actor.organization_id, spec.kind, [entry.id])).get(entry.id, [])
    return _serialize_entry(actor, spec, entry, worker, files, today, hr_view=True)


async def reject_entry(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    spec: KindSpec,
    worker_id: uuid.UUID,
    entry_id: uuid.UUID,
    expected_version: int,
    reason: str,
) -> tuple[Any, NoticeArgs]:
    worker = await worker_in_scope(session, actor, worker_id, permissions.EMPLOYEE_FILE_VERIFY)
    entry = await _load_entry(session, spec, actor, worker, entry_id, for_update=True)
    if is_own_record(actor, worker):
        raise SelfApprovalError("You cannot reject your own records")
    if entry.version != expected_version:
        raise ConflictError("This entry was changed. Reload and try again.", code="ENTRY_CHANGED")
    if entry.status not in (TO_VERIFY, VERIFIED):
        raise ConflictError(f"Entry is already {entry.status}", code="ENTRY_STATE")

    cleaned_reason = _require_text(reason, "reason", "Rejection reason")
    await _mark_verified(session, spec, entry, False)
    entry.status = REJECTED
    entry.checked_by = actor.user_id
    entry.checked_at = datetime.now(timezone.utc)
    entry.rejection_reason = cleaned_reason
    entry.version += 1
    await session.flush()
    await session.refresh(entry)
    worker_documents.log_access(session, actor, worker.id, "reject", f"{spec.kind}:{entry.id}")

    today = await _today_for_org(identity, actor.organization_id)
    files = (await _load_files_map(session, actor.organization_id, spec.kind, [entry.id])).get(entry.id, [])
    hr_only = bool(getattr(entry, "hr_only", False)) if spec.supports_hr_only else False
    return (
        _serialize_entry(actor, spec, entry, worker, files, today, hr_view=True),
        (actor, spec.kind, entry.id, worker, hr_only),
    )


async def get_entry_history(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    spec: KindSpec,
    worker_id: uuid.UUID,
    entry_id: uuid.UUID,
) -> Any:
    if not actor.has(permissions.EMPLOYEE_FILE_READ):
        raise PermissionDeniedError(permissions.EMPLOYEE_FILE_READ)
    if not (actor.has(permissions.EMPLOYEE_FILE_MANAGE) or actor.has(permissions.EMPLOYEE_FILE_VERIFY)):
        raise PermissionDeniedError(permissions.EMPLOYEE_FILE_MANAGE)
    worker = await worker_in_scope(session, actor, worker_id, permissions.EMPLOYEE_FILE_READ)
    await worker_in_scope(
        session, actor, worker_id, permissions.EMPLOYEE_FILE_MANAGE, permissions.EMPLOYEE_FILE_VERIFY
    )
    entry = await _load_entry(session, spec, actor, worker, entry_id)
    today = await _today_for_org(identity, actor.organization_id)
    files = (
        await _load_files_map(session, actor.organization_id, spec.kind, [entry.id], include_removed=True)
    ).get(entry.id, [])
    return _serialize_entry(actor, spec, entry, worker, files, today, hr_view=True, include_history=True)
