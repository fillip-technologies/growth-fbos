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
