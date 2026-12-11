"""Two-step check-first CSV import for campaign daily results (Google Ads & Meta Ads, AD-4)."""

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import io
import logging
import re
from typing import Optional
import uuid

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    CampaignImportClosedError,
    CampaignImportHasErrorsError,
    CampaignImportNotCheckedError,
    CampaignImportNotFoundError,
    CampaignImportTooManyRowsError,
    CampaignNotFoundError,
    RevenueServiceError,
)
from models.campaign import AdCampaign, AdCampaignDaily, AdCampaignImport, AdCampaignImportRow
from schemas.campaign_import import (
    MAX_BATCH_ROWS,
    MAX_FILE_ROWS,
    DailyColumnFormat,
    DailyImportCheckResult,
    DailyImportCreate,
    DailyImportCsvCheckRequest,
    DailyImportFormat,
    DailyImportResponse,
    DailyImportRowInput,
    DailyImportRowResponse,
    DailyImportRowsPage,
    DailyRowProblem,
)
from services.campaign_service import CampaignMatcher, get_campaign, load_campaign_matcher
from services.identity_client import Actor

logger = logging.getLogger("revenue.campaign_import")

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLASH_DMY = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_DASH_DMY = re.compile(r"^(\d{1,2})-(\d{1,2})-(\d{4})$")
_CURRENCY_STRIP = re.compile(r"[,₹$€£\s]|^(?:INR|USD|EUR|GBP)\s*", re.IGNORECASE)

DATE_ALIASES = ("metric_date", "date", "day", "reporting_starts", "date_start", "reporting_date", "starts")
CAMPAIGN_ALIASES = ("campaign", "campaign_name", "campaign_no", "campaign_code", "utm_campaign")
SPEND_ALIASES = ("spend", "cost", "cost_inr", "cost_usd", "amount_spent", "amount_spent_inr", "amount_spent_usd")
IMPRESSIONS_ALIASES = ("impressions", "impr")
CLICKS_ALIASES = ("clicks", "link_clicks", "clicks_all", "outbound_clicks", "unique_link_clicks")
# Columns that always count leads, whatever the campaign's objective.
LEADS_ALIASES = (
    "leads_reported", "leads", "meta_leads", "on_facebook_leads", "website_leads",
    "leads_form", "instant_form_leads", "lead_form_submissions", "all_leads",
)
CONVERSIONS_ALIASES = (
    "conversions", "conv", "all_conv", "purchases", "website_purchases", "meta_purchases",
    "on_facebook_purchases", "app_installs", "mobile_app_installs",
)
# Meta's "Results" counts what the campaign is optimised for (leads, link clicks, reach, purchases...):
# "Result indicator" (or "Result type") names it, else the campaign's objective decides.
RESULTS_ALIASES = ("results",)
RESULT_INDICATOR_ALIASES = ("result_indicator", "result_type", "results_indicator")

# Result indicator fragments (Ads Manager prints e.g. "actions:onsite_conversion.lead_grouped",
# "actions:link_click", "reach", "actions:offsite_conversion.fb_pixel_purchase") -> metric they fill.
_RESULT_KINDS = (
    ("leads", ("lead", "messaging_conversation", "contact", "complete_registration", "submit_application", "schedule")),
    ("conversions", ("purchase", "conversion", "app_install", "mobile_app_install", "add_to_cart", "initiate_checkout", "subscribe")),
    ("clicks", ("link_click", "landing_page_view", "outbound_click")),
)
# Objectives whose results are one of our metrics; awareness and engagement results (reach, ThruPlays,
# post engagement) are not stored.
_OBJECTIVE_RESULT_METRIC = {"leads": "leads_reported", "sales": "conversions", "app_promotion": "conversions", "traffic": "clicks"}
_KIND_TO_METRIC = {"leads": "leads_reported", "conversions": "conversions", "clicks": "clicks"}


def result_metric(indicator: Optional[str], objective: Optional[str]) -> Optional[str]:
    """Which daily metric a Meta "Results" number belongs to, or None when it is none of ours."""
    text = (indicator or "").strip().lower()
    if text:
        for kind, fragments in _RESULT_KINDS:
            if any(fragment in text for fragment in fragments):
                return _KIND_TO_METRIC[kind]
        return None
    return _OBJECTIVE_RESULT_METRIC.get(objective or "")


COLUMNS: list[DailyColumnFormat] = [
    DailyColumnFormat(
        key="metric_date",
        label="Date",
        aliases=["Day", "Date", "Reporting starts"],
        required="yes",
        description="Metric date (YYYY-MM-DD, DD/MM/YYYY, or Google Ads date format).",
        example="2026-12-01",
    ),
    DailyColumnFormat(
        key="campaign",
        label="Campaign",
        aliases=["Campaign", "Campaign name", "utm_campaign"],
        required="when_multi_campaign",
        description="Campaign name, code, or UTM tag. Optional when importing directly inside one campaign.",
        example="Q4 Search Lead Gen",
    ),
    DailyColumnFormat(
        key="spend",
        label="Spend / Cost",
        aliases=["Spend", "Cost", "Cost (INR)", "Amount spent (INR)"],
        required="yes",
        description="Daily spend amount (commas and currency symbols are stripped).",
        example="1250.50",
    ),
    DailyColumnFormat(
        key="impressions",
        label="Impressions",
        aliases=["Impressions", "Impr."],
        required="no",
        description="Daily impressions count.",
        example="18400",
    ),
    DailyColumnFormat(
        key="clicks",
        label="Clicks",
        aliases=["Clicks", "Link clicks", "Clicks (all)", "Outbound clicks"],
        required="no",
        description="Daily clicks count.",
        example="420",
    ),
    DailyColumnFormat(
        key="leads_reported",
        label="Leads reported / Results",
        aliases=["Leads", "Meta leads", "On-Facebook Leads", "Website leads", "Results"],
        required="no",
        description=(
            "Leads reported by the ad platform (Google or Meta). Meta's 'Results' column counts what the campaign "
            "is optimised for: with a 'Result indicator' column it goes to leads, conversions or clicks by that; "
            "otherwise by the campaign's objective (leads -> leads, sales / app promotion -> conversions, traffic -> clicks)."
        ),
        example="16",
    ),
    DailyColumnFormat(
        key="conversions",
        label="Conversions",
        aliases=["Conversions", "All conv.", "Purchases", "Website purchases", "App installs"],
        required="no",
        description="Platform-reported conversions.",
        example="12",
    ),
]

TEMPLATE_ROWS = [
    "Day,Campaign,Cost (INR),Impr.,Clicks,Leads,Conversions",
    "2026-12-01,Q4 Search Lead Gen,1500.00,12000,320,14,10",
    "2026-12-02,Q4 Search Lead Gen,1620.50,13100,355,16,12",
]

FORMAT = DailyImportFormat(
    columns=COLUMNS,
    date_formats=["YYYY-MM-DD", "DD/MM/YYYY", "DD-MM-YYYY", "MMM D, YYYY"],
    platform_hints=["auto", "google_ads", "meta"],
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "Accepts Google Ads ('Day', 'Cost (INR)', 'Impr.', 'Clicks', 'Conversions') and Meta Ads ('Reporting starts', 'Campaign name', 'Amount spent (INR)', 'Impressions', 'Link clicks', 'Results', 'Result indicator', 'Leads', 'Purchases') exports, comma or tab separated, UTF-8 or UTF-16.",
        "Break the Meta report down by Day (Breakdown > By time > Day) so each row is one day.",
        "Meta 'Results' follow the 'Result indicator' column, else the campaign's objective; reach, ThruPlays and engagement results are not stored.",
        "Every row is checked first; nothing is saved to daily campaign results until all rows are checked and you click Import.",
        "Importing writes all valid rows in a single atomic batch and never triggers notifications, tasks, or approvals.",
    ],
    template_csv="\n".join(TEMPLATE_ROWS) + "\n",
)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def column_key(header: str) -> str:
    """Normalize Google/Meta headers such as 'Amount spent (INR)' or 'Impr.' -> 'amount_spent_inr' / 'impr'."""
    return re.sub(r"[^\w]+", "_", header.strip().lower()).strip("_")


def parse_metric_date(raw: str) -> date:
    cleaned = raw.strip()
    if _ISO_DATE.match(cleaned):
        return date.fromisoformat(cleaned)
    if match := _SLASH_DMY.match(cleaned):
        day, month, year = (int(p) for p in match.groups())
        return date(year, month, day)
    if match := _DASH_DMY.match(cleaned):
        day, month, year = (int(p) for p in match.groups())
        return date(year, month, day)
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise ValueError(cleaned)


def _first_present(cells: dict[str, str], aliases: tuple[str, ...], *, prefix: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    for alias in aliases:
        if alias in cells:
            return alias, cells[alias]
    if prefix:
        for key, value in cells.items():
            if key.startswith(prefix):
                return key, value
    return None, None


@dataclass
class _CheckedRow:
    data: dict = field(default_factory=dict)
    errors: list[DailyRowProblem] = field(default_factory=list)
    warnings: list[DailyRowProblem] = field(default_factory=list)

    def error(self, column: Optional[str], message: str) -> None:
        self.errors.append(DailyRowProblem(column=column, message=message))

    def warn(self, column: Optional[str], message: str) -> None:
        self.warnings.append(DailyRowProblem(column=column, message=message))


def _parse_money(row: _CheckedRow, col: Optional[str], raw: Optional[str]) -> Decimal:
    if raw is None or raw.strip() in {"", "--", "-"}:
        return Decimal("0.00")
    cleaned = _CURRENCY_STRIP.sub("", raw.strip())
    # Handle trailing currency code e.g. "1200 INR"
    cleaned = re.sub(r"\s*(?:INR|USD|EUR|GBP)$", "", cleaned, flags=re.IGNORECASE).strip()
    try:
        amount = Decimal(cleaned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        row.error(col or "spend", f"'{raw}' is not a valid amount.")
        return Decimal("0.00")
    if amount < 0:
        row.error(col or "spend", "Spend cannot be negative.")
        return Decimal("0.00")
    return amount


def _parse_int_metric(row: _CheckedRow, col: str, raw: Optional[str]) -> int:
    if raw is None or raw.strip() in {"", "--", "-"}:
        return 0
    cleaned = raw.strip().replace(",", "").replace(" ", "")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        row.error(col, f"'{raw}' is not a valid whole number.")
        return 0
    if dec < 0:
        row.error(col, f"'{col}' cannot be negative.")
        return 0
    rounded = int(dec.to_integral_value(rounding=ROUND_HALF_UP))
    if dec != Decimal(rounded):
        row.warn(col, f"Rounded fractional value '{raw}' to {rounded}.")
    return rounded


def check_values(
    values: dict[str, Optional[str]],
    *,
    platform_hint: str = "auto",
) -> _CheckedRow:
    row = _CheckedRow()
    cells: dict[str, str] = {}
    all_keys: set[str] = set()
    for header, val in values.items():
        key = column_key(header)
        all_keys.add(key)
        text = (val or "").strip()
        if text:
            cells[key] = text

    date_col, date_raw = _first_present(cells, DATE_ALIASES)
    metric_date: Optional[date] = None
    if date_raw is None:
        row.error("metric_date", "A date column ('Day', 'Date', or 'Reporting starts') is required.")
    else:
        try:
            metric_date = parse_metric_date(date_raw)
        except ValueError:
            row.error(date_col or "metric_date", f"'{date_raw}' is not a recognized date (use YYYY-MM-DD or DD/MM/YYYY).")

    _, campaign_text = _first_present(cells, CAMPAIGN_ALIASES)

    has_spend_col = any(
        k in all_keys for k in SPEND_ALIASES
    ) or any(k.startswith("cost_") or k.startswith("amount_spent_") for k in all_keys)
    spend_col, spend_raw = _first_present(cells, SPEND_ALIASES, prefix="cost_")
    if spend_raw is None:
        spend_col, spend_raw = _first_present(cells, SPEND_ALIASES, prefix="amount_spent_")
    if not has_spend_col:
        row.error("spend", "A spend/cost column ('Spend', 'Cost (INR)', or 'Amount spent (INR)') is required.")
        spend = Decimal("0.00")
    else:
        spend = _parse_money(row, spend_col or "spend", spend_raw)

    imp_col, imp_raw = _first_present(cells, IMPRESSIONS_ALIASES)
    impressions = _parse_int_metric(row, imp_col or "impressions", imp_raw)

    click_col, click_raw = _first_present(cells, CLICKS_ALIASES)
    clicks = _parse_int_metric(row, click_col or "clicks", click_raw)

    leads_col, leads_raw = _first_present(cells, LEADS_ALIASES)
    leads_reported = _parse_int_metric(row, leads_col or "leads_reported", leads_raw)

    conv_col, conv_raw = _first_present(cells, CONVERSIONS_ALIASES)
    conversions = _parse_int_metric(row, conv_col or "conversions", conv_raw)

    results_col, results_raw = _first_present(cells, RESULTS_ALIASES)
    results = _parse_int_metric(row, results_col, results_raw) if results_col else None
    _, indicator = _first_present(cells, RESULT_INDICATOR_ALIASES)

    if platform_hint == "google_ads" and leads_col is None and conv_col is not None and conversions > 0:
        # Google Ads reports Conversions cleanly when no separate Leads column is included.
        pass

    row.data = {
        "metric_date": metric_date.isoformat() if metric_date else None,
        "campaign_text": campaign_text,
        "spend": f"{spend:.2f}",
        "impressions": impressions,
        "clicks": clicks,
        "leads_reported": leads_reported,
        "conversions": conversions,
    }
    if results is not None:
        # Placed on a metric by apply_results once the row's campaign (and its objective) is known.
        row.data["results"] = results
        row.data["result_indicator"] = indicator
        row.data["_explicit"] = [
            metric
            for metric, col in (("leads_reported", leads_col), ("conversions", conv_col), ("clicks", click_col))
            if col is not None
        ]
    return row


def apply_results(row: _CheckedRow, objective: Optional[str]) -> None:
    """Put Meta's "Results" on the metric it counts, unless the file has its own column for that metric."""
    explicit = row.data.pop("_explicit", None)
    results = row.data.get("results")
    if results is None:
        return
    indicator = row.data.get("result_indicator")
    metric = result_metric(indicator, objective)
    if metric is None:
        what = f"'{indicator}'" if indicator else f"a {objective or 'unknown'} campaign"
        row.warn("results", f"Results of {what} are not leads, conversions or clicks; not stored.")
        return
    if metric in (explicit or []):
        return
    row.data[metric] = results


def _delimiter(text: str) -> str:
    """Comma, tab or semicolon: whichever splits the first non-blank lines most (Meta's own downloads are often tab separated)."""
    lines = [line for line in text.splitlines() if line.strip()][:10]
    if not lines:
        return ","
    best, best_count = ",", 0
    for candidate in (",", "\t", ";"):
        count = max(len(next(csv.reader([line], delimiter=candidate))) for line in lines)
        if count > best_count:
            best, best_count = candidate, count
    return best


def parse_csv_rows(csv_text: str) -> list[DailyImportRowInput]:
    """
    Parse raw Google Ads or Meta CSV text into normalized DailyImportRowInput rows.
    Automatically skips UTF-8 BOM, optional pre-header banner lines, blank lines, and summary Total rows.
    """
    cleaned = csv_text.lstrip("\ufeff").replace("\x00", "")
    reader = csv.reader(io.StringIO(cleaned), delimiter=_delimiter(cleaned))
    raw_rows = list(reader)
    if not raw_rows:
        return []

    header_idx: Optional[int] = None
    known_headers = (
        set(DATE_ALIASES) | set(SPEND_ALIASES) | set(IMPRESSIONS_ALIASES) | set(CLICKS_ALIASES)
        | set(CAMPAIGN_ALIASES) | set(LEADS_ALIASES) | set(RESULTS_ALIASES) | set(CONVERSIONS_ALIASES)
    )
    for idx, cells in enumerate(raw_rows[:10]):
        norm = {column_key(c) for c in cells if c.strip()}
        if any(d in norm for d in DATE_ALIASES) and len(norm & known_headers) >= 2:
            header_idx = idx
            break
    if header_idx is None:
        # Fallback to first non-empty row so per-row column validation reports exact errors
        for idx, cells in enumerate(raw_rows):
            if any(c.strip() for c in cells):
                header_idx = idx
                break
    if header_idx is None:
        return []

    headers = [c.strip() for c in raw_rows[header_idx]]
    parsed: list[DailyImportRowInput] = []
    for line_offset, cells in enumerate(raw_rows[header_idx + 1 :], start=header_idx + 2):
        if not any((c or "").strip() for c in cells):
            continue
        values = {
            headers[i] or f"col_{i}": (cells[i] if i < len(cells) else None)
            for i in range(len(headers))
            if headers[i]
        }
        norm_cells = {column_key(k): (v or "").strip() for k, v in values.items()}
        _, d_val = _first_present(norm_cells, DATE_ALIASES)
        _, c_val = _first_present(norm_cells, CAMPAIGN_ALIASES)
        if (d_val and d_val.lower().startswith("total")) or (
            not d_val and c_val and c_val.lower().startswith("total")
        ):
            continue
        parsed.append(DailyImportRowInput(row_no=line_offset, values=values))
    return parsed


async def _import_in_org(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, *, lock: bool = False
) -> AdCampaignImport:
    stmt = select(AdCampaignImport).where(
        AdCampaignImport.id == import_id,
        AdCampaignImport.organization_id == org_id,
    )
    if lock:
        stmt = stmt.with_for_update()
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        raise CampaignImportNotFoundError(import_id)
    return job


async def _counts(session: AsyncSession, import_id: uuid.UUID) -> tuple[int, int, int, int, int]:
    rows = (
        await session.execute(
            select(AdCampaignImportRow.action, func.count())
            .where(AdCampaignImportRow.import_id == import_id)
            .group_by(AdCampaignImportRow.action)
        )
    ).all()
    by_action = {action: int(cnt) for action, cnt in rows}
    checked = sum(by_action.values())
    return (
        checked,
        by_action.get("create", 0),
        by_action.get("update", 0),
        by_action.get("skip", 0),
        by_action.get("error", 0),
    )


async def to_response(session: AsyncSession, job: AdCampaignImport) -> DailyImportResponse:
    checked, to_create, to_update, to_skip, error_rows = await _counts(session, job.id)
    return DailyImportResponse(
        id=job.id,
        campaign_id=job.campaign_id,
        file_name=job.file_name,
        platform_hint=job.platform_hint,
        status=job.status,
        total_rows=job.total_rows,
        overwrite_existing=job.overwrite_existing,
        checked_rows=checked,
        to_create=to_create,
        to_update=to_update,
        to_skip=to_skip,
        error_rows=error_rows,
        created=job.created,
        updated=job.updated,
        skipped=job.skipped,
        failure=job.failure,
        started_by=job.started_by,
        started_at=job.started_at,
        finished_at=job.finished_at,
        version=job.version,
    )


def row_response(row: AdCampaignImportRow) -> DailyImportRowResponse:
    data = row.data or {}
    cid = data.get("campaign_id")
    mdate = data.get("metric_date")
    return DailyImportRowResponse(
        row_no=row.row_no,
        campaign_id=uuid.UUID(cid) if cid else None,
        campaign_name=data.get("campaign_name") or data.get("campaign_text"),
        metric_date=date.fromisoformat(mdate) if mdate else None,
        spend=float(data["spend"]) if data.get("spend") is not None else None,
        impressions=data.get("impressions"),
        clicks=data.get("clicks"),
        leads_reported=data.get("leads_reported"),
        conversions=data.get("conversions"),
        action=row.action,
        errors=[DailyRowProblem(**e) for e in (row.errors or [])],
        warnings=[DailyRowProblem(**w) for w in (row.warnings or [])],
        outcome=row.outcome,
        daily_id=row.daily_id,
    )


async def start(
    session: AsyncSession, actor: Actor, payload: DailyImportCreate
) -> AdCampaignImport:
    if payload.campaign_id is not None:
        await get_campaign(session, actor.organization_id, payload.campaign_id)
    job = AdCampaignImport(
        id=uuid.uuid4(),
        organization_id=actor.organization_id,
        campaign_id=payload.campaign_id,
        file_name=payload.file_name.strip(),
        platform_hint=payload.platform_hint,
        status="checking",
        total_rows=payload.total_rows,
        overwrite_existing=payload.overwrite_existing,
        started_by=actor.user_id,
        started_at=_now(),
        version=1,
    )
    session.add(job)
    await session.flush()
    return job


async def list_imports(session: AsyncSession, org_id: uuid.UUID, limit: int = 25) -> list[AdCampaignImport]:
    return list(
        (
            await session.execute(
                select(AdCampaignImport)
                .where(AdCampaignImport.organization_id == org_id)
                .order_by(AdCampaignImport.started_at.desc(), AdCampaignImport.id.desc())
                .limit(limit)
            )
        ).scalars().all()
    )


async def get_import(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> AdCampaignImport:
    return await _import_in_org(session, org_id, import_id)


async def list_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    import_id: uuid.UUID,
    problems_only: bool,
    after_row: int,
    limit: int,
) -> DailyImportRowsPage:
    await _import_in_org(session, org_id, import_id)
    stmt = (
        select(AdCampaignImportRow)
        .where(AdCampaignImportRow.import_id == import_id, AdCampaignImportRow.row_no >= after_row)
        .order_by(AdCampaignImportRow.row_no)
        .limit(limit + 1)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    if problems_only:
        rows = [r for r in rows if r.errors or r.warnings]
    has_more = len(rows) > limit
    page = rows[:limit]
    return DailyImportRowsPage(
        data=[row_response(r) for r in page],
        next_after_row=(page[-1].row_no + 1) if has_more and page else None,
    )


async def _keys_elsewhere_in_file(
    session: AsyncSession, import_id: uuid.UUID, row_nos: set[int]
) -> dict[tuple[str, str], int]:
    rows = (
        await session.execute(
            select(AdCampaignImportRow.row_no, AdCampaignImportRow.data)
            .where(AdCampaignImportRow.import_id == import_id, AdCampaignImportRow.row_no.not_in(row_nos))
            .order_by(AdCampaignImportRow.row_no)
        )
    ).all()
    first: dict[tuple[str, str], int] = {}
    for rno, data in rows:
        cid = (data or {}).get("campaign_id")
        mdate = (data or {}).get("metric_date")
        if cid and mdate:
            first.setdefault((cid, mdate), rno)
    return first


async def _existing_daily_keys(
    session: AsyncSession, org_id: uuid.UUID, pairs: set[tuple[uuid.UUID, date]]
) -> dict[tuple[uuid.UUID, date], AdCampaignDaily]:
    if not pairs:
        return {}
    rows = (
        await session.execute(
            select(AdCampaignDaily).where(
                AdCampaignDaily.organization_id == org_id,
                tuple_(AdCampaignDaily.campaign_id, AdCampaignDaily.metric_date).in_(list(pairs)),
            )
        )
    ).scalars().all()
    return {(r.campaign_id, r.metric_date): r for r in rows}


def _resolve_row_campaign(
    row: _CheckedRow,
    fixed_campaign: Optional[AdCampaign],
    matcher: CampaignMatcher,
) -> Optional[AdCampaign]:
    text = row.data.get("campaign_text")
    if fixed_campaign is not None:
        if text:
            matched = matcher.match_exact(text)
            if matched is not None and matched.id != fixed_campaign.id:
                row.error(
                    "campaign",
                    f"Row specifies campaign '{text}' ({matched.campaign_no}), which differs from the selected campaign '{fixed_campaign.name}'.",
                )
                return None
        return fixed_campaign
    if not text:
        row.error("campaign", "A campaign name, code, or utm_campaign column is required for multi-campaign imports.")
        return None
    matched = matcher.match_exact(text)
    if matched is None:
        row.error("campaign", f"No campaign in this organization matches '{text}'.")
        return None
    return matched


async def check_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    import_id: uuid.UUID,
    rows: list[DailyImportRowInput],
) -> tuple[AdCampaignImport, list[AdCampaignImportRow]]:
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise CampaignImportClosedError(job.status)

    by_row_no = {row.row_no: row for row in rows}
    others = (
        await session.execute(
            select(func.count()).where(
                AdCampaignImportRow.import_id == job.id,
                AdCampaignImportRow.row_no.not_in(set(by_row_no)),
            )
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise CampaignImportTooManyRowsError(job.total_rows)

    matcher = await load_campaign_matcher(session, org_id)
    fixed_campaign: Optional[AdCampaign] = None
    if job.campaign_id is not None:
        fixed_campaign = matcher.by_id.get(job.campaign_id)
        if fixed_campaign is None:
            raise CampaignNotFoundError(str(job.campaign_id))

    checked = {
        row_no: check_values(row.values, platform_hint=job.platform_hint)
        for row_no, row in by_row_no.items()
    }

    target_pairs: set[tuple[uuid.UUID, date]] = set()
    for row_no, checked_row in checked.items():
        camp = _resolve_row_campaign(checked_row, fixed_campaign, matcher)
        apply_results(checked_row, camp.objective if camp is not None else None)
        if camp is not None:
            checked_row.data["campaign_id"] = str(camp.id)
            checked_row.data["campaign_name"] = camp.name
            if checked_row.data.get("metric_date"):
                target_pairs.add((camp.id, date.fromisoformat(checked_row.data["metric_date"])))

    existing = await _existing_daily_keys(session, org_id, target_pairs)
    elsewhere = await _keys_elsewhere_in_file(session, job.id, set(by_row_no))
    seen_in_batch: dict[tuple[str, str], int] = {}

    kept: list[AdCampaignImportRow] = []
    for row_no in sorted(checked):
        c_row = checked[row_no]
        cid_str = c_row.data.get("campaign_id")
        mdate_str = c_row.data.get("metric_date")
        action = "create"
        if cid_str and mdate_str:
            key = (cid_str, mdate_str)
            dup_row = elsewhere.get(key) or seen_in_batch.get(key)
            if dup_row is not None:
                c_row.error("metric_date", f"Row {dup_row} already reports metrics for this campaign on {mdate_str}.")
            seen_in_batch.setdefault(key, row_no)
            pair = (uuid.UUID(cid_str), date.fromisoformat(mdate_str))
            if pair in existing and not c_row.errors:
                if job.overwrite_existing:
                    action = "update"
                    c_row.warn("metric_date", f"Existing daily entry on {mdate_str} will be updated.")
                else:
                    action = "skip"
                    c_row.warn("metric_date", f"Existing daily entry on {mdate_str} will be skipped.")

        kept.append(
            AdCampaignImportRow(
                id=uuid.uuid4(),
                import_id=job.id,
                row_no=row_no,
                data=c_row.data,
                errors=[p.model_dump() for p in c_row.errors],
                warnings=[p.model_dump() for p in c_row.warnings],
                action="error" if c_row.errors else action,
            )
        )

    await session.execute(
        delete(AdCampaignImportRow).where(
            AdCampaignImportRow.import_id == job.id,
            AdCampaignImportRow.row_no.in_(set(by_row_no)),
        )
    )
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


async def check_csv(
    session: AsyncSession, actor: Actor, payload: DailyImportCsvCheckRequest
) -> tuple[AdCampaignImport, list[AdCampaignImportRow]]:
    rows = parse_csv_rows(payload.csv_text)
    if not rows:
        raise RevenueServiceError(422, "EMPTY_CSV", "No campaign metric rows found in the CSV file.")
    if len(rows) > MAX_FILE_ROWS:
        raise CampaignImportTooManyRowsError(MAX_FILE_ROWS)
    job = await start(
        session,
        actor,
        DailyImportCreate(
            campaign_id=payload.campaign_id,
            file_name=payload.file_name,
            platform_hint=payload.platform_hint,
            total_rows=len(rows),
            overwrite_existing=payload.overwrite_existing,
        ),
    )
    all_checked: list[AdCampaignImportRow] = []
    for idx in range(0, len(rows), MAX_BATCH_ROWS):
        job, batch = await check_rows(session, actor.organization_id, job.id, rows[idx : idx + MAX_BATCH_ROWS])
        all_checked.extend(batch)
    return job, all_checked


async def _write_rows(session: AsyncSession, actor: Actor, job: AdCampaignImport) -> None:
    rows = list(
        (
            await session.execute(
                select(AdCampaignImportRow)
                .where(AdCampaignImportRow.import_id == job.id)
                .order_by(AdCampaignImportRow.row_no)
            )
        ).scalars().all()
    )
    pairs: set[tuple[uuid.UUID, date]] = set()
    for row in rows:
        data = row.data or {}
        if row.action != "error" and data.get("campaign_id") and data.get("metric_date"):
            pairs.add((uuid.UUID(data["campaign_id"]), date.fromisoformat(data["metric_date"])))

    existing = await _existing_daily_keys(session, job.organization_id, pairs)
    now = _now()
    created = updated = skipped = 0

    for row in rows:
        data = row.data or {}
        if row.action == "error" or row.action == "skip":
            row.outcome = "skipped"
            skipped += 1
            continue

        cid = uuid.UUID(data["campaign_id"])
        mdate = date.fromisoformat(data["metric_date"])
        spend = Decimal(str(data.get("spend", "0.00")))
        impressions = int(data.get("impressions", 0))
        clicks = int(data.get("clicks", 0))
        leads_reported = int(data.get("leads_reported", 0))
        conversions = int(data.get("conversions", 0))

        pair = (cid, mdate)
        current = existing.get(pair)
        if current is not None:
            if job.overwrite_existing:
                current.spend = spend
                current.impressions = impressions
                current.clicks = clicks
                current.leads_reported = leads_reported
                current.conversions = conversions
                current.source = "csv_import"
                current.updated_at = now
                row.outcome = "updated"
                row.daily_id = current.id
                updated += 1
            else:
                row.outcome = "skipped"
                row.daily_id = current.id
                skipped += 1
        else:
            daily = AdCampaignDaily(
                id=uuid.uuid4(),
                organization_id=job.organization_id,
                campaign_id=cid,
                metric_date=mdate,
                spend=spend,
                impressions=impressions,
                clicks=clicks,
                leads_reported=leads_reported,
                conversions=conversions,
                source="csv_import",
                created_by_user_id=actor.user_id,
                created_at=now,
                updated_at=now,
            )
            session.add(daily)
            existing[pair] = daily
            row.outcome = "created"
            row.daily_id = daily.id
            created += 1

    job.status = "imported"
    job.created, job.updated, job.skipped = created, updated, skipped
    job.finished_at = now
    job.version += 1
    await session.flush()


async def run(session: AsyncSession, actor: Actor, import_id: uuid.UUID, skip_errors: bool) -> AdCampaignImport:
    """
    Apply all checked rows to ad_campaign_daily in one atomic transaction.
    On failure, rolls back every daily write and marks the import as failed.
    """
    job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
    if job.status != "checking":
        raise CampaignImportClosedError(job.status)
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise CampaignImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise CampaignImportHasErrorsError(summary.error_rows)

    try:
        await _write_rows(session, actor, job)
    except SQLAlchemyError as exc:
        logger.exception("Campaign daily import %s failed; nothing was imported", import_id)
        await session.rollback()
        job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
        job.status = "failed"
        job.failure = f"Saving daily results failed ({exc.__class__.__name__}); nothing was imported."
        job.finished_at = _now()
        job.version += 1
        await session.flush()
    return job
