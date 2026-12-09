from datetime import date, timedelta
import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies import get_report_clients
from main import app
from models.analytics import DimDate, FactRevenue, MetricDaily
import permissions
from services.report_clients import ReportClients
from tests.conftest import BASE, OTHER_ORG_ID

pytestmark = pytest.mark.asyncio


def _mock_sales_clients(handler) -> ReportClients:
    sales_http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://revenue-test")
    docs_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(500)), base_url="http://docs-test")
    return ReportClients(documents_http=docs_http, source_clients={"sales": sales_http}, internal_token="test-token")


async def _seed_dim_dates(session: AsyncSession, days: list[date]) -> None:
    for d in days:
        q = (d.month - 1) // 3 + 1
        session.add(
            DimDate(
                day=d,
                fiscal_year=str(d.year),
                fiscal_quarter=f"{d.year}-Q{q}",
                month=f"{d.year:04d}-{d.month:02d}",
                is_working_day=d.weekday() < 5,
            )
        )
    await session.flush()


async def test_alert_rules_crud_evaluation_and_event_lifecycle(client_as, db_session: AsyncSession):
    today = date.today()
    for offset in range(5):
        day = today - timedelta(days=4 - offset)
        val = 100.0 if offset < 4 else 50.0  # 50% drop on latest day
        db_session.add(
            MetricDaily(
                day=day,
                organization_id=uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9"),
                metric_code="tasks.throughput",
                dimension_key="global",
                value=val,
            )
        )
    db_session.add(
        MetricDaily(
            day=today,
            organization_id=uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9"),
            metric_code="tickets.breached",
            dimension_key="global",
            value=7.0,
        )
    )
    await db_session.commit()

    mgr = client_as(permissions.ANALYTICS_READ, permissions.ALERT_MANAGE)

    r1 = (
        await mgr.post(
            f"{BASE}/alert-rules",
            json={
                "metric_code": "tasks.throughput",
                "condition": {
                    "operator": "pct_drop_gt",
                    "threshold": 25.0,
                    "lookback_days": 7,
                    "label": "Throughput drop",
                },
                "severity": "critical",
            },
        )
    )
    assert r1.status_code == 201, r1.text
    rule1 = r1.json()

    r2 = await mgr.post(
        f"{BASE}/alert-rules",
        json={
            "metric_code": "tickets.breached",
            "condition": {"operator": "gte", "threshold": 5.0, "label": "SLA breaches"},
            "severity": "warning",
        },
    )
    assert r2.status_code == 201, r2.text
    rule2 = r2.json()

    # Patch rule2 severity -> critical
    patched = await mgr.patch(f"{BASE}/alert-rules/{rule2['id']}", json={"severity": "critical"})
    assert patched.status_code == 200
    assert patched.json()["severity"] == "critical"

    # Evaluate rules
    eval_res = await mgr.post(f"{BASE}/alert-rules/evaluate", json={"as_of": today.isoformat()})
    assert eval_res.status_code == 200, eval_res.text
    eval_body = eval_res.json()
    assert eval_body["rules_checked"] == 2
    assert eval_body["triggered_count"] == 2

    # Re-evaluating same day does not create duplicate events
    eval_again = await mgr.post(f"{BASE}/alert-rules/evaluate")
    assert eval_again.status_code == 200
    assert eval_again.json()["triggered_count"] == 0

    # List open events -> acknowledge -> resolve
    events = (await mgr.get(f"{BASE}/alert-events?status=open")).json()["data"]
    assert len(events) == 2
    ev_id = events[0]["id"]

    ack = await mgr.post(f"{BASE}/alert-events/{ev_id}/acknowledge")
    assert ack.status_code == 200
    assert ack.json()["status"] == "acknowledged"

    resolved = await mgr.post(f"{BASE}/alert-events/{ev_id}/resolve")
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"

    # Re-acknowledging resolved event -> 409
    assert (await mgr.post(f"{BASE}/alert-events/{ev_id}/acknowledge")).status_code == 409

    # Tenant isolation on rule lookup -> 404
    other_reader = client_as(permissions.ANALYTICS_READ, org_id=OTHER_ORG_ID)
    assert (await other_reader.get(f"{BASE}/alert-rules/{rule1['id']}")).status_code == 404

    # Delete disabled rule
    mgr2 = client_as(permissions.ANALYTICS_READ, permissions.ALERT_MANAGE)
    assert (await mgr2.delete(f"{BASE}/alert-rules/{rule2['id']}")).status_code == 204
    assert (await mgr2.get(f"{BASE}/alert-rules/{rule2['id']}")).status_code == 404


async def test_metric_and_revenue_cash_deterministic_forecasts(client_as, db_session: AsyncSession):
    org_id = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
    today = date.today()
    client_id = uuid.uuid4()

    # Clear upward trend on operational metric: 10, 20, 30, 40, 50
    for idx in range(5):
        day = today - timedelta(days=4 - idx)
        db_session.add(
            MetricDaily(
                day=day,
                organization_id=org_id,
                metric_code="tasks.completed",
                dimension_key="global",
                value=float((idx + 1) * 10),
            )
        )

    # Monthly revenue & collections over last 3 months (sourced from RB-4a sales, not fact_revenue)
    sample_days: list[date] = []
    for m_back in (2, 1, 0):
        # Compute 1st of month cleanly
        year = today.year
        month = today.month - m_back
        while month <= 0:
            month += 12
            year -= 1
        d = date(year, month, 1)
        sample_days.append(d)

    await _seed_dim_dates(db_session, sample_days)
    # Seed stale/unrelated FactRevenue to prove it is NOT read for revenue-cash forecast
    db_session.add(
        FactRevenue(
            invoice_id=uuid.uuid4(),
            organization_id=org_id,
            client_id=client_id,
            issue_day=sample_days[0],
            taxable_amount=9_999_999.0,
            settled_amount=9_999_999.0,
        )
    )
    for i, d in enumerate(sample_days):
        db_session.add(
            MetricDaily(
                day=d,
                organization_id=org_id,
                metric_code="ceo.operating_expenses",
                dimension_key="global",
                value=40_000.0 + i * 5_000.0,
            )
        )
    await db_session.commit()

    seen_calls: list[dict[str, str]] = []

    def _sales_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/revenue/v1/internal/report-rows/sales"
        params = dict(request.url.params)
        seen_calls.append(params)
        after = params.get("after")
        if after is None:
            # Page 1: months 0 and 1 plus proforma/draft noise that must be ignored
            return httpx.Response(
                200,
                json={
                    "rows": [
                        {
                            "invoice_no": "INV-001",
                            "doc_type": "tax_invoice",
                            "issue_date": sample_days[0].isoformat(),
                            "taxable_total": 100_000.0,
                            "amount_settled": 80_000.0,
                            "status": "partially_paid",
                        },
                        {
                            "invoice_no": "PRO-001",
                            "doc_type": "proforma",
                            "issue_date": sample_days[0].isoformat(),
                            "taxable_total": 500_000.0,
                            "amount_settled": 500_000.0,
                            "status": "paid",
                        },
                        {
                            "invoice_no": "DRF-001",
                            "doc_type": "tax_invoice",
                            "issue_date": sample_days[0].isoformat(),
                            "taxable_total": 300_000.0,
                            "amount_settled": 0.0,
                            "status": "draft",
                        },
                        {
                            "invoice_no": "INV-002",
                            "doc_type": "debit_note",
                            "issue_date": sample_days[1].isoformat(),
                            "taxable_total": 125_000.0,
                            "amount_settled": 100_000.0,
                            "status": "partially_paid",
                        },
                    ],
                    "next_after": "cursor-2",
                },
            )
        assert after == "cursor-2"
        # Page 2: month 2 invoice + credit note adjustment + cancelled invoice (ignored)
        return httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "invoice_no": "INV-003",
                        "doc_type": "tax_invoice",
                        "issue_date": sample_days[2].isoformat(),
                        "taxable_total": 160_000.0,
                        "amount_settled": 120_000.0,
                        "status": "paid",
                    },
                    {
                        "invoice_no": "CN-001",
                        "doc_type": "credit_note",
                        "issue_date": sample_days[2].isoformat(),
                        "taxable_total": 10_000.0,
                        "amount_settled": 0.0,
                        "status": "issued",
                    },
                    {
                        "invoice_no": "CAN-001",
                        "doc_type": "tax_invoice",
                        "issue_date": sample_days[2].isoformat(),
                        "taxable_total": 90_000.0,
                        "amount_settled": 0.0,
                        "status": "cancelled",
                    },
                ],
                "next_after": None,
            },
        )

    mock_clients = _mock_sales_clients(_sales_handler)
    app.dependency_overrides[get_report_clients] = (lambda c: (lambda: c))(mock_clients)

    try:
        analyst = client_as(permissions.ANALYTICS_READ)
        fc = await analyst.get(
            f"{BASE}/forecasts/tasks.completed?granularity=day&lookback_periods=10&horizon_periods=3"
        )
        assert fc.status_code == 200, fc.text
        fc_body = fc.json()
        assert fc_body["method"] == "linear_trend_ols"
        assert fc_body["summary"]["trend"] == "up"
        assert fc_body["summary"]["slope_per_period"] == 10.0
        assert [p["predicted"] for p in fc_body["forecast"]] == [60.0, 70.0, 80.0]

        # Financial CEO metric requires CEO_DASHBOARD_READ + CEO_DASHBOARD_FINANCIALS
        assert (await analyst.get(f"{BASE}/forecasts/ceo.operating_expenses")).status_code == 403

        # Revenue & cash forecast WITHOUT financial permission hides outflows/net cash
        rc_basic = await analyst.get(f"{BASE}/forecasts/revenue-cash?lookback_months=3&horizon_months=2")
        assert rc_basic.status_code == 200, rc_basic.text
        rc_basic_body = rc_basic.json()
        assert rc_basic_body["includes_outflows"] is False
        assert rc_basic_body["projected_net_cash_total"] is None
        assert len(rc_basic_body["forecast"]) == 2
        # Historical monthly totals match sales rows (100k, 125k, 150k) & ignore 9,999,999 FactRevenue
        assert [p["revenue"] for p in rc_basic_body["historical"]] == [100_000.0, 125_000.0, 150_000.0]
        assert [p["cash_inflow"] for p in rc_basic_body["historical"]] == [80_000.0, 100_000.0, 120_000.0]
        assert rc_basic_body["projected_revenue_total"] == 375_000.0
        assert rc_basic_body["projected_cash_inflow_total"] == 300_000.0
        assert len(seen_calls) == 2

        # With CEO_DASHBOARD_FINANCIALS, includes outflows and net cash
        ceo = client_as(
            permissions.ANALYTICS_READ,
            permissions.CEO_DASHBOARD_READ,
            permissions.CEO_DASHBOARD_FINANCIALS,
        )
        rc_full = await ceo.get(f"{BASE}/forecasts/revenue-cash?lookback_months=3&horizon_months=2")
        assert rc_full.status_code == 200, rc_full.text
        rc_full_body = rc_full.json()
        assert rc_full_body["includes_outflows"] is True
        assert rc_full_body["projected_net_cash_total"] is not None
        assert rc_full_body["historical"][-1]["cash_outflow"] == 50000.0
        assert rc_full_body["historical"][-1]["net_cash"] == 70000.0
    finally:
        await mock_clients.source_clients["sales"].aclose()
        await mock_clients.documents_http.aclose()


async def test_revenue_cash_forecast_propagates_sales_auth_and_unavailable_errors(client_as):
    analyst = client_as(permissions.ANALYTICS_READ)

    forbidden_clients = _mock_sales_clients(lambda _req: httpx.Response(403, json={"detail": "forbidden"}))
    app.dependency_overrides[get_report_clients] = (lambda c: (lambda: c))(forbidden_clients)
    try:
        res_403 = await analyst.get(f"{BASE}/forecasts/revenue-cash?lookback_months=3&horizon_months=2")
        assert res_403.status_code == 403
        msg = res_403.json()["detail"]["message"]
        assert "revenue" not in msg.lower()
    finally:
        await forbidden_clients.source_clients["sales"].aclose()
        await forbidden_clients.documents_http.aclose()

    down_clients = _mock_sales_clients(lambda _req: httpx.Response(500, json={"error": "boom"}))
    app.dependency_overrides[get_report_clients] = (lambda c: (lambda: c))(down_clients)
    try:
        res_503 = await analyst.get(f"{BASE}/forecasts/revenue-cash?lookback_months=3&horizon_months=2")
        assert res_503.status_code == 503
        detail = res_503.json()["detail"]
        assert detail["code"] == "SOURCE_UNAVAILABLE"
        assert "revenue" not in detail["message"].lower()
    finally:
        await down_clients.source_clients["sales"].aclose()
        await down_clients.documents_http.aclose()
