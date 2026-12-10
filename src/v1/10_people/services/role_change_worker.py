"""
Background work for People, run inside the service when ROLE_CHANGE_WORKER_ENABLED:

- applies approved role changes when their date comes, ends posts past their end date, escalates stalled approvals;
- keeps each employee's designation equal to their role in Identity;
- queues the login of everyone whose last working day has come, and (IDENTITY_SYNC_ENABLED) delivers the
  waiting changes to Identity and runs the drift check.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from config import settings
from database.session import AsyncSessionLocal
import services.designation as designation
import services.identity_sync as identity_sync
import services.posts as posts
import services.role_changes as role_changes
import services.worker_service as worker_service
from models.worker import Worker
from services.control_client import ControlClient
from services.identity_client import IdentityClient

logger = logging.getLogger("people.role_change_worker")

_sync_wake: Optional[asyncio.Event] = None


def trigger_identity_sync() -> None:
    """Wake the background Identity sync loop after a commit (no-op when the worker is not running)."""
    if _sync_wake is not None:
        _sync_wake.set()


async def run_once(control: Optional[ControlClient] = None) -> int:
    """Apply what is due and tell the people concerned. Returns how many role changes were applied."""
    async with AsyncSessionLocal() as session:
        applied = await role_changes.apply_due_role_changes(session)
        now = datetime.now(timezone.utc)
        for post in await posts.expire_posts(session, now.date()):
            worker = await session.get(Worker, post.worker_id)
            await identity_sync.queue_sync(session, worker)  # the access that post brought goes with it
        escalated = await role_changes.escalate_stalled_steps(session, now, control)
        await identity_sync.queue_due_leavers(session, now.date())
        await session.commit()
        for change in applied:
            await role_changes.announce(session, change, "applied")
        for change, _step in escalated:
            await role_changes.announce(session, change, "escalated")
        return len(applied)


async def refresh_designations(identity: IdentityClient) -> int:
    """Employees' designations follow their roles in Identity; this checks the ones looked at longest ago."""
    async with AsyncSessionLocal() as session:
        changed = await designation.sweep(session, identity, datetime.now(timezone.utc))
        await session.commit()
        return changed


async def create_missing_employees(identity: IdentityClient) -> int:
    """Create employee records for active employee logins that have none yet."""
    try:
        organizations = await identity.active_organizations()
    except HTTPException as error:
        logger.warning("Auto-create employees skipped: Identity did not answer (%s)", error.status_code)
        return 0

    created_total = 0
    for organization_id, tz_name in organizations:
        try:
            async with AsyncSessionLocal() as session:
                created = await worker_service.auto_create_workers_for_org(
                    session, identity, organization_id, tz_name=tz_name
                )
                await session.commit()
                created_total += len(created)
        except HTTPException as error:
            logger.warning(
                "Auto-create employees for organization %s skipped (%s)", organization_id, error.status_code
            )
    return created_total


async def sync_identity(identity: IdentityClient) -> tuple[int, int]:
    """Deliver the waiting changes to Identity, then check the employees not checked lately. Returns (delivered, checked)."""
    async with AsyncSessionLocal() as session:
        now = datetime.now(timezone.utc)
        delivered = await identity_sync.relay_pending(session, identity, now)
        await session.commit()
        checked = await identity_sync.run_drift_checks(session, identity, now)
        await session.commit()
        return delivered, checked


async def _relay_loop(identity: IdentityClient, wake: asyncio.Event) -> None:
    while True:
        try:
            await asyncio.wait_for(wake.wait(), timeout=settings.role_change_worker_interval_seconds)
        except asyncio.TimeoutError:
            pass
        wake.clear()
        try:
            async with AsyncSessionLocal() as session:
                delivered = await identity_sync.relay_pending(session, identity, datetime.now(timezone.utc))
                await session.commit()
                if delivered:
                    logger.info("Identity sync: %s delivered", delivered)
        except SQLAlchemyError:
            logger.exception("Identity sync relay failed; trying again next round")


async def run_forever(identity: IdentityClient, control: Optional[ControlClient] = None) -> None:
    global _sync_wake
    _sync_wake = asyncio.Event()
    relay_task = asyncio.create_task(_relay_loop(identity, _sync_wake)) if settings.identity_sync_enabled else None
    try:
        while True:
            try:
                count = await run_once(control)
                if count:
                    logger.info("Applied %s role change(s)", count)
                if settings.auto_employee_from_login:
                    created = await create_missing_employees(identity)
                    if created:
                        logger.info("Auto-created %s employee record(s) from logins", created)
                changed = await refresh_designations(identity)
                if changed:
                    logger.info("%s designation(s) now follow their role in Identity", changed)
                if settings.identity_sync_enabled:
                    delivered, checked = await sync_identity(identity)
                    if delivered or checked:
                        logger.info("Identity sync: %s delivered, %s checked for drift", delivered, checked)
            except SQLAlchemyError:
                logger.exception("Background round failed; trying again next round")
            await asyncio.sleep(settings.role_change_worker_interval_seconds)
    finally:
        _sync_wake = None
        if relay_task is not None:
            relay_task.cancel()
