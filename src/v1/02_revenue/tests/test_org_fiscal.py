"""The fiscal year comes from the company (identity, DD-MM), converted once, with the tax regime as fallback."""
from datetime import date
from typing import Optional
import uuid

import httpx
import pytest

from exceptions import AuthServiceUnavailableError
from finance import policies
from finance.fiscal import from_day_month, fiscal_year_of
from finance.numbering import period_tokens
from finance.tax.config_schema import RegimeData
from services import org_fiscal
from tests.conftest import TEST_ORG_ID
from tests.test_cluster3 import _setup_client_and_offering

INDIA = RegimeData.model_construct(fiscal_year_start="04-01")


class FakeIdentity:
    def __init__(self, starts: Optional[dict[uuid.UUID, str]]) -> None:
        self.starts = starts
        self.calls = 0

    async def organization_fiscal_year_starts(self) -> dict[uuid.UUID, str]:
        self.calls += 1
        if self.starts is None:
            raise AuthServiceUnavailableError()
        return self.starts


@pytest.fixture
def identity():
    fake = FakeIdentity({TEST_ORG_ID: "01-04"})
    org_fiscal.start(fake)  # type: ignore[arg-type]
    yield fake
    org_fiscal.stop()


def test_identity_day_month_becomes_month_day():
    assert from_day_month("01-04") == "04-01"  # 1 April stays 1 April, never 4 January
    assert from_day_month("31-12") == "12-31"
    assert from_day_month("04-13") is None  # no 13th month
    assert from_day_month("2026-04") is None
    assert from_day_month(None) is None


def test_company_start_wins_over_regime_then_calendar():
    assert policies.fiscal_year_start("07-01", INDIA) == "07-01"
    assert policies.fiscal_year_start(None, INDIA) == "04-01"
    assert policies.fiscal_year_start(None, None) == "01-01"


def test_numbering_resets_on_1_april():
    company = from_day_month("01-04")
    assert period_tokens(date(2027, 3, 31), "fiscal_year", company).label == "2026-27"
    assert period_tokens(date(2027, 4, 1), "fiscal_year", company).label == "2027-28"
    assert fiscal_year_of(date(2027, 4, 1), company).quarter_of(date(2027, 4, 1)) == 1


@pytest.mark.asyncio
async def test_reads_identity_once_and_reuses_it(identity):
    assert await org_fiscal.fiscal_year_start(TEST_ORG_ID, None) == "04-01"
    assert await org_fiscal.fiscal_year_start(TEST_ORG_ID, None) == "04-01"
    assert identity.calls == 1


@pytest.mark.asyncio
async def test_identity_down_keeps_last_value_then_falls_back_to_regime(identity, monkeypatch):
    identity.starts = {TEST_ORG_ID: "01-07"}
    assert await org_fiscal.fiscal_year_start(TEST_ORG_ID, INDIA) == "07-01"

    identity.starts = None
    monkeypatch.setattr(org_fiscal.settings, "fiscal_year_cache_seconds", -1)  # always stale
    assert await org_fiscal.fiscal_year_start(TEST_ORG_ID, INDIA) == "07-01"

    org_fiscal.clear_cache()
    assert await org_fiscal.fiscal_year_start(TEST_ORG_ID, INDIA) == "04-01"


@pytest.mark.asyncio
async def test_unknown_company_uses_regime(identity):
    assert await org_fiscal.fiscal_year_start(uuid.uuid4(), INDIA) == "04-01"


@pytest.mark.asyncio
async def test_invoice_number_follows_the_company_year(async_client: httpx.AsyncClient, identity):
    # A calendar-year company: an invoice of 10 March 2025 is in year 25, not 24-25 as the GST pack would give.
    identity.starts = {TEST_ORG_ID: "01-01"}
    client_id, offering_id = await _setup_client_and_offering(async_client)
    created = await async_client.post("/api/revenue/v1/invoices", json={
        "client_id": client_id,
        "lines": [{
            "offering_id": offering_id, "description": "Support", "quantity": 1,
            "unit_price": {"amount": 1000.0, "currency": "INR"},
        }],
    })
    assert created.status_code == 201, created.text

    issued = await async_client.post(
        f"/api/revenue/v1/invoices/{created.json()['id']}/issue",
        json={"issue_date": "2025-03-10"},
        headers={"If-Match": created.headers["ETag"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert issued.status_code == 200, issued.text
    assert issued.json()["invoice_no"] == "INV/25/000001"


@pytest.mark.asyncio
async def test_billing_settings_show_the_company_year_read_only(async_client: httpx.AsyncClient, identity):
    got = await async_client.get("/api/revenue/v1/finance-settings")
    assert got.status_code == 200, got.text
    assert got.json()["fiscal_year_start"] == "04-01"

    changed = await async_client.patch(
        "/api/revenue/v1/finance-settings",
        json={"fiscal_year_start": "01-01", "default_payment_terms_days": 30},
        headers={"If-Match": got.headers["ETag"]},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["fiscal_year_start"] == "04-01"  # ignored: the company page sets it
    assert changed.json()["default_payment_terms_days"] == 30
