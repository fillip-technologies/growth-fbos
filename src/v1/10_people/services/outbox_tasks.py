"""
Transactional outbox events queued into `10_people.outbox` and relayed to Delivery's
`/internal/linked-tasks` and `/internal/linked-tasks/close` endpoints (T5-3).
Reuses the existing `Outbox` table with `delivery.linked_task.*` event types so
`identity_sync`'s `WorkerIdentitySyncRequested` relay stays completely isolated.
"""

import asyncio
from datetime import datetime, time, timedelta, timezone
import logging
from typing import Any, Optional
import uuid

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import AsyncSessionLocal
from models.platform import Outbox
from models.worker import Worker

logger = logging.getLogger("people.outbox_tasks")

DELIVERY_API = "/api/delivery/v1"
FINANCE_PAYROLL_PATH = "/api/finance/v1/internal/payroll-postings"
UPSERT_EVENT = "delivery.linked_task.upsert.v1"
CLOSE_EVENT = "delivery.linked_task.close.v1"
PAYROLL_DISBURSED_EVENT = "PayrollDisbursed"
BATCH_SIZE = 50
BACKOFF_BASE_SECONDS = 30
MAX_BACKOFF_SECONDS = 1800


def _retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(BACKOFF_BASE_SECONDS * (2 ** max(0, attempts - 1)), MAX_BACKOFF_SECONDS))


def queue_linked_task(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    link_key: str,
    event_key: str,
    title: str,
    subject_type: str,
    subject_id: uuid.UUID,
    task_type_code: str = "task",
    owning_unit_id: Optional[uuid.UUID] = None,
    assignee_user_id: Optional[uuid.UUID] = None,
    assignee_rule: Optional[dict[str, Any]] = None,
    due_at: Optional[datetime] = None,
    due_in_days: Optional[int] = None,
    description: Optional[str] = None,
    created_by: Optional[uuid.UUID] = None,
    checklist: Optional[list[dict[str, Any]]] = None,
) -> Outbox:
    body: dict[str, Any] = {
        "organization_id": str(organization_id),
        "link_key": link_key,
        "event_key": event_key,
        "title": title[:255],
        "task_type_code": task_type_code,
        "subject": {"type": subject_type, "id": str(subject_id)},
    }
    if owning_unit_id is not None:
        body["owning_unit_id"] = str(owning_unit_id)
    if assignee_user_id is not None:
        body["assignee_user_id"] = str(assignee_user_id)
    if assignee_rule is not None:
        body["assignee_rule"] = assignee_rule
    if due_at is not None:
        aware = due_at.replace(tzinfo=timezone.utc) if due_at.tzinfo is None else due_at
        body["due_at"] = aware.isoformat()
    if due_in_days is not None:
        body["due_in_days"] = due_in_days
    if description:
        body["description"] = description
    if created_by is not None:
        body["created_by"] = str(created_by)
    if checklist:
        body["checklist"] = checklist

    row = Outbox(
        organization_id=organization_id,
        event_type=UPSERT_EVENT,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=body,
    )
    session.add(row)
    return row


def queue_linked_task_close(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    link_key: str,
    outcome: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    note: Optional[str] = None,
) -> Outbox:
    body: dict[str, Any] = {
        "organization_id": str(organization_id),
        "link_key": link_key,
    }
    if outcome:
        body["outcome"] = outcome
    if actor_user_id is not None:
        body["actor_user_id"] = str(actor_user_id)
    if note:
        body["note"] = note

    row = Outbox(
        organization_id=organization_id,
        event_type=CLOSE_EVENT,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=body,
    )
    session.add(row)
    return row


async def resolve_manager_user_id(session: AsyncSession, org_id: uuid.UUID, worker: Worker) -> Optional[uuid.UUID]:
    if not worker.manager_id:
        return None
    mgr = (
        await session.execute(
            select(Worker.user_id).where(Worker.id == worker.manager_id, Worker.organization_id == org_id)
        )
    ).scalar_one_or_none()
    return mgr


async def queue_onboarding_checklist(
    session: AsyncSession,
    org_id: uuid.UUID,
    worker: Worker,
    *,
    actor_user_id: Optional[uuid.UUID] = None,
) -> Optional[Outbox]:
    if worker.date_of_joining is None:
        return None
    from models.job_description import PeopleSettings
    from services.worker_documents import get_requirements, requirement_items

    reqs = await get_requirements(session, org_id)
    req_items = [item for item in requirement_items(reqs) if item["required"]]
    checklist = [{"text": f"Verify {item['label']}", "mandatory": True} for item in req_items]
    settings = await session.get(PeopleSettings, org_id)
    if settings is not None and settings.verification_required:
        checklist.append({"text": "Complete background verification", "mandatory": True})
    if not checklist:
        checklist = [
            {"text": "Complete employee documents and bank verification", "mandatory": True},
        ]
    mgr_user_id = await resolve_manager_user_id(session, org_id, worker)
    assignee_rule = {"type": "unit_head", "unit_id": str(worker.unit_id)} if (worker.unit_id and mgr_user_id is None) else None
    full_name = f"{worker.first_name} {worker.last_name}".strip() or worker.work_email or worker.worker_code
    due_at = datetime.combine(worker.date_of_joining, time(17, 0), tzinfo=timezone.utc)
    return queue_linked_task(
        session,
        org_id,
        aggregate_type="worker",
        aggregate_id=worker.id,
        link_key=f"people.onboarding:{worker.id}:checklist",
        event_key="people.onboarding.joining",
        title=f"Onboarding checklist for {full_name}",
        subject_type="people.worker",
        subject_id=worker.id,
        task_type_code="task",
        owning_unit_id=worker.unit_id,
        assignee_user_id=mgr_user_id,
        assignee_rule=assignee_rule,
        due_at=due_at,
        created_by=actor_user_id,
        checklist=checklist,
    )


async def close_onboarding_if_complete(
    session: AsyncSession,
    org_id: uuid.UUID,
    worker_id: uuid.UUID,
    *,
    actor_user_id: Optional[uuid.UUID] = None,
) -> bool:
    from models.job_description import PeopleSettings
    from models.worker import WorkerBankAccount, WorkerDocument
    from services.document_catalog import BANK_ACCOUNT_ITEM
    from services.verification import compute_worker_verification_state
    from services.verification_rules import verification_onboarding_status
    from services.worker_documents import (
        EDUCATION_TYPE,
        VERIFIED,
        education_entry_statuses,
        effective_education_status,
        get_requirements,
    )

    requirements = await get_requirements(session, org_id)
    required_codes = [code for code, req in requirements.items() if req]
    settings = await session.get(PeopleSettings, org_id)
    verification_required = bool(settings is not None and settings.verification_required)
    if not required_codes and not verification_required:
        return False

    docs = {
        doc.document_type: doc.status
        for doc in (
            await session.execute(
                select(WorkerDocument).where(WorkerDocument.organization_id == org_id, WorkerDocument.worker_id == worker_id)
            )
        ).scalars()
    }
    edu_statuses = await education_entry_statuses(session, org_id, worker_id) if EDUCATION_TYPE in required_codes else []
    primary_bank_status = (
        await session.execute(
            select(WorkerBankAccount.status).where(
                WorkerBankAccount.organization_id == org_id,
                WorkerBankAccount.worker_id == worker_id,
                WorkerBankAccount.is_primary.is_(True),
            )
        )
    ).scalar_one_or_none()

    for code in required_codes:
        if code == BANK_ACCOUNT_ITEM:
            status = primary_bank_status
        elif code == EDUCATION_TYPE:
            status = effective_education_status(docs.get(EDUCATION_TYPE), edu_statuses)
        else:
            status = docs.get(code)
        if status != VERIFIED:
            return False

    if verification_required:
        type_statuses, has_active_consent = await compute_worker_verification_state(session, org_id, worker_id)
        if verification_onboarding_status(type_statuses, has_active_consent) != VERIFIED:
            return False

    queue_linked_task_close(
        session,
        org_id,
        aggregate_type="worker",
        aggregate_id=worker_id,
        link_key=f"people.onboarding:{worker_id}:checklist",
        outcome="checklist_done",
        actor_user_id=actor_user_id,
    )
    return True


async def _deliver_row(
    http: httpx.AsyncClient,
    internal_token: str,
    row: Outbox,
    finance_http: Optional[httpx.AsyncClient] = None,
) -> Optional[str]:
    headers = {"X-FBOS-Internal-Token": internal_token} if internal_token else {}
    try:
        if row.event_type == PAYROLL_DISBURSED_EVENT:
            if finance_http is None:
                return "Money service is not configured"
            resp = await finance_http.post(FINANCE_PAYROLL_PATH, json=row.payload, headers=headers)
        else:
            path = f"{DELIVERY_API}/internal/linked-tasks" if row.event_type == UPSERT_EVENT else f"{DELIVERY_API}/internal/linked-tasks/close"
            resp = await http.post(path, json=row.payload, headers=headers)
    except httpx.HTTPError as exc:
        return f"{type(exc).__name__}: {exc}"[:500]
    if resp.status_code < 300:
        return None
    if resp.status_code == 429 or resp.status_code >= 500 or resp.status_code == 404:
        return f"HTTP {resp.status_code}: {resp.text[:300]}"
    err = f"HTTP {resp.status_code}: {resp.text[:300]}"
    if row.event_type == PAYROLL_DISBURSED_EVENT:
        # Keep refused payroll postings unpublished and visible so operators can fix closed periods or balances (R4.1).
        logger.warning("People payroll outbox event %s refused (%s): %s", row.id, resp.status_code, resp.text[:300])
        return err
    logger.warning("People outbox event %s permanently refused (%s): %s", row.id, resp.status_code, resp.text[:300])
    return None


async def relay_pending(
    session_factory: async_sessionmaker[AsyncSession],
    delivery_http: httpx.AsyncClient,
    internal_token: str,
    *,
    now: Optional[datetime] = None,
    finance_http: Optional[httpx.AsyncClient] = None,
) -> dict[str, int]:
    event_types = (UPSERT_EVENT, CLOSE_EVENT) + ((PAYROLL_DISBURSED_EVENT,) if finance_http is not None else ())
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        rows = list(
            (
                await session.execute(
                    select(Outbox)
                    .where(
                        Outbox.published_at.is_(None),
                        Outbox.event_type.in_(event_types),
                        or_(Outbox.next_attempt_at.is_(None), Outbox.next_attempt_at <= now),
                    )
                    .order_by(Outbox.created_at.asc(), Outbox.id.asc())
                    .limit(BATCH_SIZE)
                )
            ).scalars().all()
        )
        session.expunge_all()

    sent = 0
    deferred = 0
    for row in rows:
        err = await _deliver_row(delivery_http, internal_token, row, finance_http=finance_http)
        attempts = row.attempts + 1
        async with session_factory() as session:
            if err is None:
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == row.id)
                    .values(published_at=now, attempts=attempts, last_error=None, next_attempt_at=None)
                )
                sent += 1
            else:
                # Retry refused 4xx payroll postings slowly (1h) while keeping them visible as unpublished.
                is_payroll_refusal = (
                    row.event_type == PAYROLL_DISBURSED_EVENT
                    and err.startswith("HTTP 4")
                    and not err.startswith(("HTTP 404", "HTTP 429"))
                )
                delay = timedelta(hours=1) if is_payroll_refusal else _retry_delay(attempts)
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == row.id)
                    .values(attempts=attempts, last_error=err, next_attempt_at=now + delay)
                )
                deferred += 1
            await session.commit()
    return {"sent": sent, "deferred": deferred}


async def run_forever(
    delivery_http: httpx.AsyncClient,
    internal_token: str,
    interval_seconds: float = 5.0,
    finance_http: Optional[httpx.AsyncClient] = None,
) -> None:
    while True:
        try:
            await relay_pending(AsyncSessionLocal, delivery_http, internal_token, finance_http=finance_http)
        except (SQLAlchemyError, httpx.HTTPError) as exc:
            logger.warning("People linked-task outbox relay error: %s", exc)
        await asyncio.sleep(max(1.0, interval_seconds))


def log_if_stopped(done: asyncio.Task) -> None:
    """Attached to the relay task: an unexpected error ends it, so say so in the log."""
    if not done.cancelled() and done.exception():
        logger.error("Task outbox relay stopped", exc_info=done.exception())
