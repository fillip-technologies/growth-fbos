"""Tests for Money's transactional outbox and relay worker (step 4.1)."""
from datetime import datetime, timedelta, timezone
import logging
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.outbox import Outbox
from services.outbox_worker import (
    ASSETS_VENDORS_PATH,
    REVENUE_PROVIDERS_PATH,
    VENDOR_ASSETS_UPSERT,
    VENDOR_REVENUE_UPSERT,
    queue_event,
    relay_pending,
)
from tests.conftest import TEST_ORG_ID


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="http://target.test", transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_row_written_in_same_transaction_and_rolled_back_together(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    agg_id = uuid.uuid4()

    async with factory() as session:
        queue_event(
            session,
            TEST_ORG_ID,
            event_type=VENDOR_ASSETS_UPSERT,
            aggregate_type="vendor",
            aggregate_id=agg_id,
            payload={"id": str(agg_id), "name": "Acme"},
        )
        await session.rollback()

    async with factory() as session:
        rows = (await session.execute(select(Outbox))).scalars().all()
        assert rows == []

    async with factory() as session:
        queue_event(
            session,
            TEST_ORG_ID,
            event_type=VENDOR_ASSETS_UPSERT,
            aggregate_type="vendor",
            aggregate_id=agg_id,
            payload={"id": str(agg_id), "name": "Acme"},
        )
        await session.commit()

    async with factory() as session:
        rows = (await session.execute(select(Outbox))).scalars().all()
        assert len(rows) == 1
        assert rows[0].published_at is None
        assert rows[0].attempts == 0


@pytest.mark.asyncio
async def test_relay_sends_to_assets_and_revenue_with_internal_token(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    vid = uuid.uuid4()
    seen: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, req.headers.get("X-FBOS-Internal-Token", ""), {}))
        return httpx.Response(200, json={"ok": True})

    async with factory() as session:
        queue_event(
            session, TEST_ORG_ID, event_type=VENDOR_ASSETS_UPSERT,
            aggregate_type="vendor", aggregate_id=vid, payload={"id": str(vid)},
        )
        queue_event(
            session, TEST_ORG_ID, event_type=VENDOR_REVENUE_UPSERT,
            aggregate_type="vendor", aggregate_id=vid, payload={"id": str(vid)},
        )
        await session.commit()

    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    async with _mock_client(handler) as assets_http, _mock_client(handler) as revenue_http:
        counts = await relay_pending(
            factory, {"assets": assets_http, "revenue": revenue_http}, "tok-123", now=now,
        )

    assert counts == {"sent": 2, "deferred": 0, "parked": 0}
    assert {s[0] for s in seen} == {ASSETS_VENDORS_PATH, REVENUE_PROVIDERS_PATH}
    assert all(s[1] == "tok-123" for s in seen)

    async with factory() as session:
        rows = (await session.execute(select(Outbox))).scalars().all()
        assert all(r.published_at is not None and r.attempts == 1 and r.last_error is None for r in rows)


@pytest.mark.asyncio
async def test_relay_retries_on_5xx_with_backoff(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    vid = uuid.uuid4()
    status = {"code": 503}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(status["code"], text="Service Unavailable")

    async with factory() as session:
        row = queue_event(
            session, TEST_ORG_ID, event_type=VENDOR_ASSETS_UPSERT,
            aggregate_type="vendor", aggregate_id=vid, payload={"id": str(vid)},
        )
        row_id = row.id
        await session.commit()

    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    async with _mock_client(handler) as assets_http:
        c1 = await relay_pending(factory, {"assets": assets_http}, "tok", now=t0)
        assert c1 == {"sent": 0, "deferred": 1, "parked": 0}

        async with factory() as session:
            r = await session.get(Outbox, row_id)
            assert r.published_at is None
            assert r.attempts == 1
            assert "HTTP 503" in (r.last_error or "")
            assert r.next_attempt_at.replace(tzinfo=timezone.utc) == t0 + timedelta(seconds=30)

        # Too early: not retried
        c2 = await relay_pending(factory, {"assets": assets_http}, "tok", now=t0 + timedelta(seconds=10))
        assert c2 == {"sent": 0, "deferred": 0, "parked": 0}

        # Server recovers
        status["code"] = 200
        c3 = await relay_pending(factory, {"assets": assets_http}, "tok", now=t0 + timedelta(seconds=31))
        assert c3 == {"sent": 1, "deferred": 0, "parked": 0}


@pytest.mark.asyncio
async def test_relay_logs_and_parks_permanent_4xx(test_engine, caplog):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    vid = uuid.uuid4()

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, text="bad payload")

    async with factory() as session:
        row = queue_event(
            session, TEST_ORG_ID, event_type=VENDOR_REVENUE_UPSERT,
            aggregate_type="vendor", aggregate_id=vid, payload={"id": str(vid)},
        )
        row_id = row.id
        await session.commit()

    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    with caplog.at_level(logging.WARNING, logger="finance.outbox"):
        async with _mock_client(handler) as revenue_http:
            counts = await relay_pending(factory, {"revenue": revenue_http}, "tok", now=now)

    assert counts == {"sent": 0, "deferred": 0, "parked": 1}
    assert any("permanently refused" in rec.message and "422" in rec.message for rec in caplog.records)

    async with factory() as session:
        r = await session.get(Outbox, row_id)
        assert r.published_at is not None
        assert r.attempts == 1
        assert "HTTP 422" in (r.last_error or "")
        assert r.next_attempt_at is None


@pytest.mark.asyncio
async def test_relay_blocks_newer_event_while_older_is_deferred(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    vid = uuid.uuid4()
    delivered_versions: list[int] = []
    mode = {"fail_first": True}

    def handler(req: httpx.Request) -> httpx.Response:
        import json
        body = json.loads(req.content.decode())
        if mode["fail_first"] and body["version"] == 1:
            return httpx.Response(503, text="down")
        delivered_versions.append(body["version"])
        return httpx.Response(200, json={"ok": True})

    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    async with factory() as session:
        r1 = queue_event(
            session, TEST_ORG_ID, event_type=VENDOR_ASSETS_UPSERT,
            aggregate_type="vendor", aggregate_id=vid, payload={"id": str(vid), "version": 1},
        )
        r1.created_at = t0
        r2 = queue_event(
            session, TEST_ORG_ID, event_type=VENDOR_ASSETS_UPSERT,
            aggregate_type="vendor", aggregate_id=vid, payload={"id": str(vid), "version": 2},
        )
        r2.created_at = t0 + timedelta(seconds=1)
        await session.commit()

    async with _mock_client(handler) as assets_http:
        # v1 fails -> v2 MUST be held back in the same sweep
        c1 = await relay_pending(factory, {"assets": assets_http}, "tok", now=t0 + timedelta(seconds=2))
        assert c1 == {"sent": 0, "deferred": 1, "parked": 0}
        assert delivered_versions == []

        # Next sweep before v1's retry time: v2 is STILL blocked by deferred v1
        c2 = await relay_pending(factory, {"assets": assets_http}, "tok", now=t0 + timedelta(seconds=10))
        assert c2 == {"sent": 0, "deferred": 0, "parked": 0}
        assert delivered_versions == []

        # Target recovers -> v1 then v2 delivered in order
        mode["fail_first"] = False
        c3 = await relay_pending(factory, {"assets": assets_http}, "tok", now=t0 + timedelta(seconds=60))
        assert c3 == {"sent": 2, "deferred": 0, "parked": 0}
        assert delivered_versions == [1, 2]
