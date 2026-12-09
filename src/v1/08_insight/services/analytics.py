import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    DashboardNotFoundError,
    DuplicateReportCodeError,
    MetricNotFoundError,
    ReportNotFoundError,
    ReportRunNotFoundError,
    ValidationFailedError,
)
from models.analytics import Dashboard, MetricDaily, ReportDefinition, ReportRun
from schemas.analytics import (
    DashboardResponse,
    MetricPoint,
    MetricSeriesResponse,
    ReportDefinitionCreate,
    ReportDefinitionResponse,
    ReportDefinitionUpdate,
    ReportRunCreate,
    ReportRunOutput,
    ReportRunResponse,
    ReportSourceColumnResponse,
    ReportSourceFilterResponse,
    ReportSourceResponse,
    WidgetResponse,
)
from schemas.audit import JobResponse
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from services.ceo_metrics import is_ceo_metric
from services.report_sources import (
    REPORT_SOURCES,
    get_source,
    list_report_sources as catalog_sources,
    validate_columns,
    validate_filters,
)


# --- Dashboard ---------------------------------------------------------------


async def get_dashboard(
    session: AsyncSession,
    org_id: uuid.UUID,
    dashboard_code: str,
    period_id: Optional[uuid.UUID],
    vertical_id: Optional[uuid.UUID],
) -> DashboardResponse:
    result = await session.execute(
        select(Dashboard).where(
            Dashboard.organization_id == org_id,
            Dashboard.code == dashboard_code,
        )
    )
    dashboard = result.scalars().first()
    if not dashboard:
        raise DashboardNotFoundError(dashboard_code)

    layout = dashboard.layout or {}
    title = layout.get("title", dashboard.code)
    raw_widgets = layout.get("widgets", [])

    widgets = [
        WidgetResponse(
            id=w.get("id", ""),
            type=w.get("type", ""),
            title=w.get("title", ""),
            metric_code=w.get("metric_code"),
            data=w.get("data"),
        )
        for w in raw_widgets
        if isinstance(w, dict)
    ]

    return DashboardResponse(
        code=dashboard.code,
        title=title,
        refreshed_at=datetime.now(timezone.utc),
        widgets=widgets,
    )


# --- Metric series ------------------------------------------------------------


async def get_metric_series(
    session: AsyncSession,
    org_id: uuid.UUID,
    metric_code: str,
    from_: date,
    to: date,
    granularity: str,
    dimension: Optional[str],
    unit_id: Optional[uuid.UUID],
) -> MetricSeriesResponse:
    # The CEO snapshots are read only through /metric-snapshots, with the Command Center's permissions.
    if is_ceo_metric(metric_code):
        raise MetricNotFoundError(metric_code)
    query = select(MetricDaily).where(
        MetricDaily.organization_id == org_id,
        MetricDaily.metric_code == metric_code,
        MetricDaily.day >= from_,
        MetricDaily.day <= to,
    )

    if unit_id is not None:
        query = query.where(MetricDaily.dimension_key == str(unit_id))

    query = query.order_by(MetricDaily.day.asc())
    result = await session.execute(query)
    rows = list(result.scalars().all())

    if not rows and not await _metric_exists(session, org_id, metric_code):
        raise MetricNotFoundError(metric_code)

    points = _aggregate_metric_points(rows, granularity)

    return MetricSeriesResponse(
        metric_code=metric_code,
        from_=from_,
        to=to,
        granularity=granularity or "day",
        dimension=dimension,
        points=points,
    )


async def _metric_exists(session: AsyncSession, org_id: uuid.UUID, metric_code: str) -> bool:
    result = await session.execute(
        select(MetricDaily.metric_code).where(
            MetricDaily.organization_id == org_id,
            MetricDaily.metric_code == metric_code,
        ).limit(1)
    )
    return result.scalars().first() is not None


def _aggregate_metric_points(rows: list[MetricDaily], granularity: Optional[str]) -> list[MetricPoint]:
    if not rows:
        return []

    gran = granularity or "day"

    if gran == "day":
        return [
            MetricPoint(
                period=str(row.day),
                value=float(row.value),
                dimension_value=row.dimension_key if row.dimension_key != "global" else None,
            )
            for row in rows
        ]

    # Group by period bucket then average values
    buckets: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for row in rows:
        period = _period_key(row.day, gran)
        dim_val = row.dimension_key if row.dimension_key != "global" else None
        buckets[period].append((float(row.value), dim_val or ""))

    points = []
    for period in sorted(buckets):
        values = [v for v, _ in buckets[period]]
        dim_values = {d for _, d in buckets[period] if d}
        avg_value = sum(values) / len(values)
        dimension_value = next(iter(dim_values)) if len(dim_values) == 1 else None
        points.append(MetricPoint(period=period, value=avg_value, dimension_value=dimension_value))

    return points


def _period_key(day: date, granularity: str) -> str:
    if granularity == "week":
        iso = day.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if granularity == "month":
        return f"{day.year}-{day.month:02d}"
    return str(day)


# --- Reports -----------------------------------------------------------------

_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")


def list_report_sources() -> list[ReportSourceResponse]:
    return [
        ReportSourceResponse(
            key=src.key,
            label=src.label,
            columns=[ReportSourceColumnResponse(key=c.key, label=c.label, type=c.type) for c in src.columns],
            filters=[
                ReportSourceFilterResponse(
                    key=f.key,
                    label=f.label,
                    type=f.type,
                    options=list(f.options) if f.options else None,
                )
                for f in src.filters
            ],
        )
        for src in catalog_sources()
    ]


def _serialize_report(report: ReportDefinition) -> ReportDefinitionResponse:
    return ReportDefinitionResponse(
        id=report.id,
        code=report.code,
        name=report.name,
        dataset=report.dataset,
        source=report.dataset,
        columns=list(report.columns or []),
        filters=dict(report.filters or {}),
        parameters_schema=report.parameters_schema,
        schedule_rule=report.schedule_rule,
    )


def _slugify_report_code(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not slug:
        slug = "report"
    return slug[:80]


async def _find_report_by_ref(session: AsyncSession, org_id: uuid.UUID, report_ref: str) -> ReportDefinition:
    try:
        report_id = uuid.UUID(report_ref)
    except ValueError:
        report_id = None

    if report_id is not None:
        by_id = (
            await session.execute(
                select(ReportDefinition).where(
                    ReportDefinition.organization_id == org_id,
                    ReportDefinition.id == report_id,
                )
            )
        ).scalars().first()
        if by_id is not None:
            return by_id

    by_code = (
        await session.execute(
            select(ReportDefinition).where(
                ReportDefinition.organization_id == org_id,
                ReportDefinition.code == report_ref,
            )
        )
    ).scalars().first()
    if by_code is None:
        raise ReportNotFoundError(report_ref)
    return by_code


def _serialize_run(run: ReportRun, report_code: str, report_name: Optional[str]) -> ReportRunResponse:
    file_name = f"{report_code}.{run.format}" if run.output_document_id and run.format else None
    output = ReportRunOutput(document_id=run.output_document_id, file_name=file_name) if run.output_document_id else None
    requested_by = {"id": str(run.requested_by), "name": "User"} if run.requested_by else None
    return ReportRunResponse(
        id=run.id,
        report_code=report_code,
        report_name=report_name,
        format=run.format,
        status=run.status,
        requested_by=requested_by,
        parameters=run.parameters,
        output=output,
        row_count=run.row_count,
        started_at=run.started_at,
        finished_at=run.finished_at,
        error=run.error,
    )


async def list_reports(
    session: AsyncSession,
    org_id: uuid.UUID,
    limit: int,
    cursor: Optional[str],
) -> PageResponse[ReportDefinitionResponse]:
    query = select(ReportDefinition).where(ReportDefinition.organization_id == org_id)
    if cursor:
        last_code = decode_cursor(cursor).get("code")
        if last_code:
            query = query.where(ReportDefinition.code > last_code)
    rows = list((await session.execute(query.order_by(ReportDefinition.code.asc()).limit(limit + 1))).scalars().all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor({"code": rows[-1].code}) if has_more and rows else None
    return PageResponse(
        data=[_serialize_report(r) for r in rows],
        page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
    )


async def create_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    payload: ReportDefinitionCreate,
) -> ReportDefinitionResponse:
    name = payload.name.strip()
    if not name:
        raise ValidationFailedError([{"field": "name", "code": "min_length", "message": "Report name is required."}])

    source = get_source(payload.source)
    columns = validate_columns(source, payload.columns)
    filters = validate_filters(source, payload.filters)

    if payload.code is not None:
        code = payload.code.strip().lower()
        if not _CODE_RE.match(code):
            raise ValidationFailedError(
                [{"field": "code", "code": "invalid_format", "message": "Code may only contain lowercase letters, numbers, '-' and '_'."}]
            )
        existing = (
            await session.execute(
                select(ReportDefinition.id).where(
                    ReportDefinition.organization_id == org_id,
                    ReportDefinition.code == code,
                )
            )
        ).first()
        if existing:
            raise DuplicateReportCodeError(code)
    else:
        base_code = _slugify_report_code(name)
        code = base_code
        existing = (
            await session.execute(
                select(ReportDefinition.id).where(
                    ReportDefinition.organization_id == org_id,
                    ReportDefinition.code == code,
                )
            )
        ).first()
        if existing:
            code = f"{base_code}-{uuid.uuid4().hex[:6]}"

    report = ReportDefinition(
        organization_id=org_id,
        code=code,
        name=name,
        dataset=source.key,
        columns=columns,
        filters=filters,
        schedule_rule=payload.schedule_rule,
    )
    session.add(report)
    await session.flush()
    return _serialize_report(report)


async def update_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    report_ref: str,
    payload: ReportDefinitionUpdate,
) -> ReportDefinitionResponse:
    report = await _find_report_by_ref(session, org_id, report_ref)
    fields = payload.model_fields_set

    if "name" in fields:
        if payload.name is None or not payload.name.strip():
            raise ValidationFailedError([{"field": "name", "code": "min_length", "message": "Report name is required."}])
        report.name = payload.name.strip()

    target_source_key = payload.source if ("source" in fields and payload.source is not None) else report.dataset
    source_in_catalog = target_source_key in REPORT_SOURCES
    if "source" in fields or "columns" in fields or "filters" in fields or source_in_catalog:
        source = get_source(target_source_key)
        raw_cols = payload.columns if "columns" in fields else list(report.columns or [])
        raw_filters = payload.filters if "filters" in fields else dict(report.filters or {})
        report.dataset = source.key
        report.columns = validate_columns(source, raw_cols or [])
        report.filters = validate_filters(source, raw_filters)

    if "schedule_rule" in fields:
        report.schedule_rule = payload.schedule_rule

    await session.flush()
    return _serialize_report(report)


async def delete_report(session: AsyncSession, org_id: uuid.UUID, report_ref: str) -> None:
    report = await _find_report_by_ref(session, org_id, report_ref)
    await session.delete(report)
    await session.flush()


async def list_report_runs(
    session: AsyncSession,
    org_id: uuid.UUID,
    report_code: Optional[str],
    status: Optional[str],
    limit: int,
    cursor: Optional[str],
    requested_by: Optional[uuid.UUID] = None,
) -> PageResponse[ReportRunResponse]:
    """`requested_by`: only that person's runs (everyone but report managers sees only their own)."""
    query = (
        select(ReportRun, ReportDefinition.code, ReportDefinition.name)
        .join(ReportDefinition, ReportRun.report_id == ReportDefinition.id)
        .where(ReportDefinition.organization_id == org_id)
    )
    if requested_by is not None:
        query = query.where(ReportRun.requested_by == requested_by)
    if report_code is not None:
        query = query.where(ReportDefinition.code == report_code)
    if status is not None:
        query = query.where(ReportRun.status == status)
    if cursor:
        last_id = decode_cursor(cursor).get("id")
        if last_id:
            query = query.where(ReportRun.id > uuid.UUID(str(last_id)))

    rows = list((await session.execute(query.order_by(ReportRun.id.asc()).limit(limit + 1))).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor({"id": str(rows[-1][0].id)}) if has_more and rows else None

    data = [_serialize_run(run, code, name) for run, code, name in rows]
    return PageResponse(
        data=data,
        page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
    )


async def run_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    report_code: str,
    payload: ReportRunCreate,
    caller_user_id: uuid.UUID,
    idempotency_key: Optional[str],
) -> JobResponse:
    report = await _find_report_by_ref(session, org_id, report_code)

    is_source_report = report.dataset in REPORT_SOURCES
    if is_source_report:
        if payload.format != "csv":
            raise ValidationFailedError(
                [{"field": "format", "code": "invalid_enum", "message": "Only CSV format is supported."}]
            )
        source = get_source(report.dataset)
        parameters = validate_filters(source, payload.parameters)
    else:
        valid_formats = {"pdf", "xlsx", "csv"}
        if payload.format not in valid_formats:
            raise ValidationFailedError([{"field": "format", "code": "invalid_enum", "message": "format must be pdf, xlsx or csv"}])
        parameters = payload.parameters

    run = ReportRun(
        report_id=report.id,
        requested_by=caller_user_id,
        parameters=parameters,
        format=payload.format,
        status="queued",
    )
    session.add(run)
    await session.flush()

    status_url = f"/api/insight/v1/report-runs/{run.id}"
    return JobResponse(
        id=run.id,
        status=run.status,
        status_url=status_url,
        created_at=datetime.now(timezone.utc),
    )


async def get_report_run(
    session: AsyncSession,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    requested_by: Optional[uuid.UUID] = None,
) -> ReportRunResponse:
    query = (
        select(ReportRun, ReportDefinition.code, ReportDefinition.name)
        .join(ReportDefinition, ReportRun.report_id == ReportDefinition.id)
        .where(
            ReportRun.id == run_id,
            ReportDefinition.organization_id == org_id,
        )
    )
    if requested_by is not None:
        query = query.where(ReportRun.requested_by == requested_by)
    row = (await session.execute(query)).first()
    if not row:
        raise ReportRunNotFoundError(str(run_id))

    run, report_code, report_name = row
    return _serialize_run(run, report_code, report_name)
