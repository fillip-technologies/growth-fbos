"""
Background worker executing queued report runs (`status == "queued"`).

Follows People's worker pattern (`REPORT_WORKER_ENABLED`, default off, off in tests). Claims
each queued run atomically with `UPDATE report_runs ... WHERE status='queued'` so concurrent
processes never execute the same run twice, pages rows via RB-4, enforces the 50,000-row cap,
writes CSV using catalog column labels, and uploads via RB-1 `/internal/service-documents`.
"""

import asyncio
import csv
from datetime import datetime, timedelta, timezone
import io
import logging
from typing import Any, Optional
import uuid

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from exceptions import ValidationFailedError
from models.analytics import ReportDefinition, ReportRun
from services.report_clients import ReportClients, ReportSourceFetchError, ReportStorageError
from services.report_sources import get_source, validate_columns, validate_filters

logger = logging.getLogger("insight.report_worker")

DEFAULT_ROW_CAP = 50_000
# A run still `running` this long after it was claimed was cut off (the process stopped): fail it
# so it never shows as running forever. Far longer than a 50,000-row run takes.
STALE_RUN_AFTER = timedelta(minutes=30)
STALE_RUN_ERROR = "The report stopped before it finished. Run it again."


async def fail_stale_runs(session_factory: async_sessionmaker, *, now: Optional[datetime] = None) -> int:
    """Mark runs left `running` by a stopped worker as failed. Returns how many."""
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        res = await session.execute(
            update(ReportRun)
            .where(ReportRun.status == "running", ReportRun.claimed_at < now - STALE_RUN_AFTER)
            .values(status="failed", error=STALE_RUN_ERROR, finished_at=now)
        )
        await session.commit()
        return res.rowcount or 0


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    text = str(value)
    if text and text[0] in ("=", "+", "@", "\t", "\r"):
        return f"'{text}"
    return text


def build_csv_bytes(column_specs: list[tuple[str, str]], rows: list[dict[str, Any]]) -> bytes:
    """Serialize `rows` to UTF-8 CSV with human column labels in the header row."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow([label for _, label in column_specs])
    keys = [key for key, _ in column_specs]
    for row in rows:
        writer.writerow([_csv_cell(row.get(key)) for key in keys])
    return buf.getvalue().encode("utf-8")


async def claim_next_queued_run(
    session_factory: async_sessionmaker,
) -> Optional[tuple[uuid.UUID, uuid.UUID]]:
    """
    Atomically claim one queued report run (`WHERE id = :id AND status = 'queued'`).
    Returns `(run_id, report_id)` for the claiming worker, or `None` if nothing was claimed.
    """
    async with session_factory() as session:
        candidate = (
            await session.execute(
                select(ReportRun.id, ReportRun.report_id)
                .where(ReportRun.status == "queued")
                .order_by(ReportRun.id.asc())
                .limit(1)
            )
        ).first()
        if not candidate:
            return None
        run_id, report_id = candidate
        now = datetime.now(timezone.utc)
        res = await session.execute(
            update(ReportRun)
            .where(ReportRun.id == run_id, ReportRun.status == "queued")
            .values(status="running", claimed_at=now, started_at=now)
        )
        await session.commit()
        if res.rowcount != 1:
            return None
        return run_id, report_id


async def _mark_failed(
    session_factory: async_sessionmaker,
    run_id: uuid.UUID,
    error_message: str,
    *,
    row_count: Optional[int] = None,
) -> None:
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        values: dict[str, Any] = {
            "status": "failed",
            "error": error_message,
            "finished_at": now,
        }
        if row_count is not None:
            values["row_count"] = row_count
        await session.execute(update(ReportRun).where(ReportRun.id == run_id).values(**values))
        await session.commit()


async def _mark_done(
    session_factory: async_sessionmaker,
    run_id: uuid.UUID,
    document_id: uuid.UUID,
    row_count: int,
) -> None:
    now = datetime.now(timezone.utc)
    # Retry DB status update once if the storage upload succeeded and DB had a transient hiccup,
    # avoiding leaving `status='running'` after the file is already persisted.
    for attempt in range(2):
        try:
            async with session_factory() as session:
                await session.execute(
                    update(ReportRun)
                    .where(ReportRun.id == run_id)
                    .values(
                        status="done",
                        output_document_id=document_id,
                        row_count=row_count,
                        error=None,
                        finished_at=now,
                    )
                )
                await session.commit()
                return
        except SQLAlchemyError:
            if attempt == 1:
                raise
            await asyncio.sleep(0.1)


async def execute_claimed_run(
    session_factory: async_sessionmaker,
    clients: ReportClients,
    run_id: uuid.UUID,
    *,
    row_cap: int = DEFAULT_ROW_CAP,
) -> str:
    """Execute one already-claimed `ReportRun`. Returns final status ('done' or 'failed')."""
    async with session_factory() as session:
        loaded = (
            await session.execute(
                select(ReportRun, ReportDefinition)
                .join(ReportDefinition, ReportDefinition.id == ReportRun.report_id)
                .where(ReportRun.id == run_id)
            )
        ).first()
    if not loaded:
        return "failed"
    run, report = loaded

    if run.format != "csv":
        await _mark_failed(session_factory, run_id, "Only CSV report exports are supported.")
        return "failed"

    if run.requested_by is None:
        await _mark_failed(session_factory, run_id, "Could not verify who requested this report.")
        return "failed"

    try:
        source = get_source(report.dataset)
        selected_cols = list(report.columns or [col.key for col in source.columns])
        validated_cols = validate_columns(source, selected_cols)
        merged_filters = {**dict(report.filters or {}), **dict(run.parameters or {})}
        filters = validate_filters(source, merged_filters)
    except ValidationFailedError:
        await _mark_failed(session_factory, run_id, "The report definition or filters are invalid.")
        return "failed"

    col_map = source.column_map
    column_specs = [(key, col_map[key].label) for key in validated_cols]

    collected: list[dict[str, Any]] = []
    after: Optional[str] = None
    seen_cursors: set[str] = set()

    try:
        while True:
            remaining = row_cap - len(collected)
            page_limit = min(1000, remaining + 1)
            page_rows, next_after = await clients.fetch_source_page(
                source.key,
                report.organization_id,
                run.requested_by,
                filters,
                after=after,
                limit=page_limit,
            )
            collected.extend(page_rows)
            if len(collected) > row_cap:
                await _mark_failed(
                    session_factory,
                    run_id,
                    f"Too many rows (limit {row_cap:,}). Narrow the filters and try again.",
                    row_count=len(collected),
                )
                return "failed"
            if not next_after or not page_rows:
                break
            if next_after in seen_cursors:
                await _mark_failed(
                    session_factory,
                    run_id,
                    "Report data could not be loaded cleanly. Try again.",
                )
                return "failed"
            seen_cursors.add(next_after)
            after = next_after

        csv_bytes = build_csv_bytes(column_specs, collected)
        file_name = f"{report.code}.csv"
        document_id = await clients.upload_report_csv(
            organization_id=report.organization_id,
            owner_user_id=run.requested_by,
            run_id=run.id,
            file_name=file_name,
            title=report.name,
            csv_bytes=csv_bytes,
        )
    except (ReportSourceFetchError, ReportStorageError) as exc:
        await _mark_failed(session_factory, run_id, exc.user_message)
        return "failed"
    except Exception:
        logger.exception("Unexpected failure executing report run %s", run_id)
        await _mark_failed(session_factory, run_id, "Report generation failed unexpectedly. Please try again.")
        return "failed"

    await _mark_done(session_factory, run_id, document_id, len(collected))
    return "done"


async def run_once(
    session_factory: async_sessionmaker,
    clients: ReportClients,
    *,
    row_cap: int = DEFAULT_ROW_CAP,
) -> Optional[str]:
    """Claim and execute at most one queued run. Returns 'done', 'failed', or None."""
    claimed = await claim_next_queued_run(session_factory)
    if claimed is None:
        return None
    run_id, _ = claimed
    return await execute_claimed_run(session_factory, clients, run_id, row_cap=row_cap)


async def run_forever(
    session_factory: async_sessionmaker,
    clients: ReportClients,
    *,
    poll_interval_seconds: float = 5.0,
    row_cap: int = DEFAULT_ROW_CAP,
) -> None:
    while True:
        try:
            await fail_stale_runs(session_factory)
            outcome = await run_once(session_factory, clients, row_cap=row_cap)
            if outcome is not None:
                continue  # Process next queued item right away
        except SQLAlchemyError:
            logger.exception("Report worker database error; trying again next round")
        except Exception:
            logger.exception("Report worker round failed; trying again next round")
        await asyncio.sleep(poll_interval_seconds)
