"""Shared pieces of the company-run tests: a scripted registry, records, and the session factory runs use."""

from datetime import date
from typing import Optional

import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from dependencies import get_company_connectors, get_run_session_factory
from main import app
from services.company_sources import (
    NEWEST_FIRST,
    CompanyConnectors,
    CompanyPage,
    CompanyQuery,
    CompanyRecord,
    SourceError,
)


def rec(
    number: str, incorporated: Optional[date], *, name: Optional[str] = None, source: str = "opencorporates",
    country: str = "GB", jurisdiction: Optional[str] = None, dissolved: bool = False, **fields,
) -> CompanyRecord:
    return CompanyRecord(
        source=source, jurisdiction=jurisdiction or country.lower(), registry_number=number,
        name=name or f"Company {number} Ltd", country=country, incorporated_on=incorporated, dissolved=dissolved,
        **fields,
    )


class FakeConnector:
    """
    A registry answering from a script of pages (lists of records, cut to the dates asked). `fail_on` makes the n-th call (from 1) raise.
    Every call is kept in `calls` as (query, cursor).
    """

    def __init__(
        self, pages: list[list[CompanyRecord]], *, source: str = "opencorporates", order: str = NEWEST_FIRST,
        counts_calls: bool = True, configured: bool = True, fail_on: Optional[dict[int, SourceError]] = None,
        truncated_last: bool = False, unfiltered: bool = False,
    ) -> None:
        self.source, self.order, self.counts_calls, self.configured = source, order, counts_calls, configured
        self.pages = pages
        self.fail_on = fail_on or {}
        self.truncated_last = truncated_last
        self.unfiltered = unfiltered
        self.calls: list[tuple[CompanyQuery, int]] = []

    async def fetch_page(self, query: CompanyQuery, cursor: int) -> CompanyPage:
        self.calls.append((query, cursor))
        if len(self.calls) in self.fail_on:
            raise self.fail_on[len(self.calls)]
        records = self.pages[cursor - 1] if cursor <= len(self.pages) else []
        # A registry only answers for the dates asked: the record's incorporation date, when it has one.
        if not self.unfiltered:
            records = [r for r in records if r.incorporated_on is None or query.date_from <= r.incorporated_on <= query.date_to]
        more = cursor < len(self.pages)
        return CompanyPage(
            records, next_cursor=cursor + 1 if more else None, truncated=bool(self.truncated_last and not more)
        )


def serving(connectors: CompanyConnectors):
    """A `connectors_for` that gives every company the same scripted connectors."""

    async def connectors_for(org_id):
        return connectors

    return connectors_for


@pytest_asyncio.fixture
async def factory(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def wired(factory):
    """Hands a test the dependencies the run routes read; the test sets `connectors.by_source`."""
    connectors = CompanyConnectors()
    app.dependency_overrides[get_company_connectors] = lambda: connectors
    app.dependency_overrides[get_run_session_factory] = lambda: factory
    yield connectors
    app.dependency_overrides.pop(get_company_connectors, None)
    app.dependency_overrides.pop(get_run_session_factory, None)
