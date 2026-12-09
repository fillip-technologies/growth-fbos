"""Tests for Insight's report builder worker (RB-5 / RB-6)."""
import asyncio
import base64
import csv
import io
import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from config import Settings
from database.base import Base
from models.analytics import ReportDefinition, ReportRun
from services.report_clients import ReportClients, SERVICE_DOCUMENTS_PATH, SOURCE_PATHS
from services.report_worker import STALE_RUN_ERROR, claim_next_queued_run, fail_stale_runs, run_once
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def test_worker_defaults_off_with_50000_row_cap():
    fresh = Settings(_env_file=None)
    assert fresh.report_worker_enabled is False
    assert fresh.report_row_cap == 50_000


async def _make_queued_run(
    session_factory: async_sessionmaker,
    *,
    source: str = "sales",
    columns: list[str] | None = None,
    filters: dict | None = None,
    parameters: dict | None = None,
    fmt: str = "csv",
    requested_by: uuid.UUID | None = TEST_USER_ID,
) -> tuple[uuid.UUID, uuid.UUID]:
    async with session_factory() as session:
        report = ReportDefinition(
            organization_id=TEST_ORG_ID,
            code=f"rep-{uuid.uuid4().hex[:8]}",
            name="Sales Export",
            dataset=source,
            columns=columns if columns is not None else ["invoice_no", "customer_name", "grand_total", "days_overdue"],
            filters=filters or {},
        )
        session.add(report)
        await session.flush()
        run = ReportRun(
            report_id=report.id,
            requested_by=requested_by,
            parameters=parameters or {},
            format=fmt,
            status="queued",
        )
        session.add(run)
        await session.commit()
        return report.id, run.id


def _clients(source_handlers: dict, documents_handler) -> tuple[ReportClients, list[httpx.AsyncClient]]:
    http_clients: list[httpx.AsyncClient] = []
    docs_http = httpx.AsyncClient(transport=httpx.MockTransport(documents_handler), base_url="http://documents")
    http_clients.append(docs_http)
    src_map: dict[str, httpx.AsyncClient] = {}
    for key, handler in source_handlers.items():
        c = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=f"http://{key}")
        http_clients.append(c)
        src_map[key] = c
    return ReportClients(documents_http=docs_http, source_clients=src_map, internal_token="tok"), http_clients


async def test_worker_queued_to_done_pages_builds_labeled_csv_and_uploads(test_engine):
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    _, run_id = await _make_queued_run(
        session_factory,
        source="sales",
        filters={"status": "overdue"},
        parameters={"issue_from": "2026-10-01"},
    )
    uploaded: dict = {}
    doc_id = uuid.uuid4()
    page_calls: list[dict] = []

    def sales_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == SOURCE_PATHS["sales"]
        assert request.headers["x-fbos-internal-token"] == "tok"
        page_calls.append(dict(request.url.params))
        if "after" not in request.url.params:
            return httpx.Response(
                200,
                json={
                    "rows": [
                        {
                            "invoice_no": "INV-001",
                            "customer_name": "=Acme",
                            "grand_total": 1180.0,
                            "days_overdue": 5,
                        }
                    ],
                    "next_after": "cursor-1",
                },
            )
        return httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "invoice_no": "INV-002",
                        "customer_name": "Beta Corp",
                        "grand_total": 590.0,
                        "days_overdue": 0,
                    }
                ],
                "next_after": None,
            },
        )

    def docs_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == SERVICE_DOCUMENTS_PATH
        assert request.headers["x-fbos-internal-token"] == "tok"
        import json

        uploaded.update(json.loads(request.content))
        return httpx.Response(201, json={"id": str(doc_id)})

    clients, opened = _clients({"sales": sales_handler}, docs_handler)
    try:
        outcome = await run_once(session_factory, clients)
        assert outcome == "done"
        assert len(page_calls) == 2
        assert page_calls[0]["status"] == "overdue"
        assert page_calls[0]["issue_from"] == "2026-10-01"
        assert page_calls[1]["after"] == "cursor-1"

        assert uploaded["organization_id"] == str(TEST_ORG_ID)
        assert uploaded["owner_user_id"] == str(TEST_USER_ID)
        assert uploaded["mime_type"] == "text/csv"
        assert uploaded["category_code"] == "report"
        assert uploaded["subject"] == {"type": "insight.report_run", "id": str(run_id)}

        csv_text = base64.b64decode(uploaded["content_base64"]).decode("utf-8")
        rows = list(csv.reader(io.StringIO(csv_text)))
        assert rows == [
            ["Invoice no", "Customer", "Total", "Days overdue"],
            ["INV-001", "'=Acme", "1180.0", "5"],
            ["INV-002", "Beta Corp", "590.0", "0"],
        ]

        async with session_factory() as session:
            saved = await session.get(ReportRun, run_id)
            assert saved.status == "done"
            assert saved.output_document_id == doc_id
            assert saved.row_count == 2
            assert saved.error is None
            assert saved.claimed_at is not None
            assert saved.started_at is not None
            assert saved.finished_at is not None
    finally:
        for c in opened:
            await c.aclose()


async def test_worker_queued_to_failed_uses_plain_error_without_service_names(test_engine):
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    for source_resp, docs_resp in (
        (httpx.Response(403, json={"detail": {"code": "PERMISSION_DENIED"}}), httpx.Response(201, json={"id": str(uuid.uuid4())})),
        (httpx.Response(503), httpx.Response(201, json={"id": str(uuid.uuid4())})),
        (httpx.Response(200, json={"rows": [{"invoice_no": "INV-1"}], "next_after": None}), httpx.Response(413)),
        (httpx.Response(200, json={"rows": [{"invoice_no": "INV-1"}], "next_after": None}), httpx.Response(503)),
    ):
        _, run_id = await _make_queued_run(session_factory, source="sales", columns=["invoice_no"])
        clients, opened = _clients(
            {"sales": lambda req, r=source_resp: r},
            lambda req, r=docs_resp: r,
        )
        try:
            outcome = await run_once(session_factory, clients)
            assert outcome == "failed"
            async with session_factory() as session:
                run = await session.get(ReportRun, run_id)
                assert run.status == "failed"
                assert run.output_document_id is None
                assert run.finished_at is not None
                assert run.error
                low = run.error.lower()
                for forbidden in ("revenue", "delivery", "people", "finance", "documents", "identity", "insight", "traceback", "exception"):
                    assert forbidden not in low
        finally:
            for c in opened:
                await c.aclose()


async def test_worker_row_cap_succeeds_at_cap_and_fails_above_cap(test_engine):
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    upload_calls = 0

    def docs_ok(req):
        nonlocal upload_calls
        upload_calls += 1
        return httpx.Response(201, json={"id": str(uuid.uuid4())})

    # 1. Exactly at cap (3 rows with row_cap=3) -> done
    _, ok_id = await _make_queued_run(session_factory, source="sales", columns=["invoice_no"])
    clients_ok, o1 = _clients(
        {"sales": lambda req: httpx.Response(200, json={"rows": [{"invoice_no": f"I-{i}"} for i in range(3)], "next_after": None})},
        docs_ok,
    )
    try:
        assert await run_once(session_factory, clients_ok, row_cap=3) == "done"
        assert upload_calls == 1
    finally:
        for c in o1:
            await c.aclose()

    # 2. Above cap (4 rows with row_cap=3) -> failed ("narrow the filters"), never uploads
    _, fail_id = await _make_queued_run(session_factory, source="sales", columns=["invoice_no"])
    clients_over, o2 = _clients(
        {"sales": lambda req: httpx.Response(200, json={"rows": [{"invoice_no": f"I-{i}"} for i in range(4)], "next_after": None})},
        docs_ok,
    )
    try:
        assert await run_once(session_factory, clients_over, row_cap=3) == "failed"
        assert upload_calls == 1  # Upload was NOT called when over row cap
        async with session_factory() as session:
            failed = await session.get(ReportRun, fail_id)
            assert failed.status == "failed"
            assert "narrow the filters" in failed.error.lower()
            ok = await session.get(ReportRun, ok_id)
            assert ok.status == "done"
            assert ok.row_count == 3
    finally:
        for c in o2:
            await c.aclose()


async def test_worker_atomic_claim_prevents_double_pickup(tmp_path):
    db_file = tmp_path / "worker_race.db"
    eng1 = create_async_engine(f"sqlite+aiosqlite:///{db_file}", echo=False)
    eng2 = create_async_engine(f"sqlite+aiosqlite:///{db_file}", echo=False)
    async with eng1.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    f1 = async_sessionmaker(eng1, class_=AsyncSession, expire_on_commit=False)
    f2 = async_sessionmaker(eng2, class_=AsyncSession, expire_on_commit=False)
    _, run_id = await _make_queued_run(f1, source="sales", columns=["invoice_no"])

    # Two independent DB engines/sessions race to claim the same queued row: only one wins
    c1, c2 = await asyncio.gather(claim_next_queued_run(f1), claim_next_queued_run(f2))
    winners = [c for c in (c1, c2) if c is not None]
    assert len(winners) == 1
    assert winners[0][0] == run_id

    # Now re-test racing full run_once from two concurrent workers on another queued run
    _, run_id2 = await _make_queued_run(f1, source="sales", columns=["invoice_no"])
    source_hits = 0
    upload_hits = 0

    def src(req):
        nonlocal source_hits
        source_hits += 1
        return httpx.Response(200, json={"rows": [{"invoice_no": "INV-RACE"}], "next_after": None})

    def doc(req):
        nonlocal upload_hits
        upload_hits += 1
        return httpx.Response(201, json={"id": str(uuid.uuid4())})

    clients1, o1 = _clients({"sales": src}, doc)
    clients2, o2 = _clients({"sales": src}, doc)
    try:
        res1, res2 = await asyncio.gather(run_once(f1, clients1), run_once(f2, clients2))
        assert sorted([str(res1), str(res2)]) == ["None", "done"]
        assert source_hits == 1
        assert upload_hits == 1
        async with f1() as session:
            finished = await session.get(ReportRun, run_id2)
            assert finished.status == "done"
    finally:
        for c in [*o1, *o2]:
            await c.aclose()
        await eng1.dispose()
        await eng2.dispose()


async def test_a_run_left_running_by_a_stopped_worker_is_failed_after_30_minutes(test_engine):
    from datetime import datetime, timedelta, timezone

    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    _, old_id = await _make_queued_run(session_factory)
    _, fresh_id = await _make_queued_run(session_factory)
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        (await session.get(ReportRun, old_id)).status = "running"
        (await session.get(ReportRun, old_id)).claimed_at = now - timedelta(minutes=31)
        (await session.get(ReportRun, fresh_id)).status = "running"
        (await session.get(ReportRun, fresh_id)).claimed_at = now - timedelta(minutes=5)
        await session.commit()

    assert await fail_stale_runs(session_factory, now=now) == 1
    async with session_factory() as session:
        old = await session.get(ReportRun, old_id)
        fresh = await session.get(ReportRun, fresh_id)
        assert (old.status, old.error) == ("failed", STALE_RUN_ERROR)
        assert fresh.status == "running"
