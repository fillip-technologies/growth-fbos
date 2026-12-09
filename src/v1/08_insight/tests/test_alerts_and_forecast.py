from datetime import date, timedelta
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.analytics import DimDate, FactRevenue, MetricDaily
import permissions
from tests.conftest import BASE, OTHER_ORG_ID

pytestmark = pytest.mark.asyncio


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

    # Monthly revenue & collections over last 3 months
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
    for i, d in enumerate(sample_days):
        amount = 100_000.0 + i * 25_000.0
        db_session.add(
            FactRevenue(
                invoice_id=uuid.uuid4(),
                organization_id=org_id,
                client_id=client_id,
                issue_day=d,
                taxable_amount=amount,
                settled_amount=amount * 0.8,
            )
        )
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
    assert rc_basic_body["projected_revenue_total"] > 300_000.0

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
