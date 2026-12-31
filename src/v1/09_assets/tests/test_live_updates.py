"""Live updates: what a committed transaction tells the gateway, and when it stays silent."""
import asyncio
from collections.abc import Awaitable, Callable
import json
from typing import Optional
import uuid

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import Uuid, delete, insert, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import StaticPool

from services import live_updates as module
from services.live_updates import LiveUpdates, ReadRequestsMiddleware

ORG, OTHER_ORG, USER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


class LiveBase(DeclarativeBase):
    pass


class Order(LiveBase):
    __tablename__ = "purchase_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(default="")


class OrderLine(LiveBase):
    __tablename__ = "purchase_order_lines"
    id: Mapped[int] = mapped_column(primary_key=True)


class Reminder(LiveBase):
    __tablename__ = "reminders"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(Uuid)


class Outbox(LiveBase):
    __tablename__ = "outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(Uuid)


Scenario = Callable[[async_sessionmaker[AsyncSession], LiveUpdates], Awaitable[None]]


async def sent(live: LiveUpdates) -> None:
    """Everything reported so far has reached the gateway."""
    await asyncio.gather(*live._tasks)


def reported(
    monkeypatch: pytest.MonkeyPatch, scenario: Scenario, gateway_status: int = 204, collect_seconds: float = 0.02
) -> list[dict]:
    """Runs `scenario` on an empty database; answers the calls the gateway got."""
    calls: list[dict] = []

    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/live/changes"
        assert request.headers["x-fbos-internal-token"] == "secret"
        calls.append(json.loads(request.content))
        return httpx.Response(gateway_status)

    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as connection:
            await connection.run_sync(LiveBase.metadata.create_all)
        live = LiveUpdates()
        live.start("http://gateway", "secret", "purchasing", personal={"reminders": "user_id"})
        await live._http.aclose()
        live._http = httpx.AsyncClient(base_url="http://gateway", transport=httpx.MockTransport(gateway))
        try:
            await scenario(async_sessionmaker(engine, expire_on_commit=False), live)
        finally:
            await live.stop()
            await engine.dispose()

    monkeypatch.setattr(module, "COLLECT_SECONDS", collect_seconds)
    asyncio.run(run())
    return calls


def changes(calls: list[dict]) -> list[dict]:
    return [change for call in calls for change in call["changes"]]


def company(*resources: str) -> dict:
    return {"organization_id": str(ORG), "resources": list(resources)}


def test_a_saved_row_is_reported_by_table_and_company(monkeypatch):
    async def scenario(sessions, _live):
        async with sessions() as session:
            session.add_all([Order(id=1, organization_id=ORG, title="secret title"), OrderLine(id=1)])
            await session.commit()

    calls = reported(monkeypatch, scenario)

    # The line names no company; it was saved with an order that does.
    assert changes(calls) == [company("purchase-order-lines", "purchase-orders")]
    assert calls[0]["service"] == "purchasing"
    assert calls[0]["age_ms"] >= 0
    assert "secret title" not in json.dumps(calls)


def test_updates_deletes_and_statements_are_reported(monkeypatch):
    steps = [
        lambda: update(Order).where(Order.organization_id == ORG, Order.id == 1).values(title="b"),
        lambda: delete(Order).where(Order.organization_id == ORG),
    ]

    async def scenario(sessions, live):
        async with sessions() as session:
            await session.execute(insert(Order), [{"id": 1, "organization_id": ORG, "title": "a"}])
            await session.commit()
        await sent(live)
        async with sessions() as session:
            order = await session.get(Order, 1)
            order.title = "changed"
            await session.commit()
        await sent(live)
        for step in steps:
            async with sessions() as session:
                await session.execute(step())
                await session.commit()
            await sent(live)

    calls = reported(monkeypatch, scenario)

    assert len(calls) == 4
    assert changes(calls) == [company("purchase-orders")] * 4


def test_a_burst_is_one_call_with_each_company_apart(monkeypatch):
    async def scenario(sessions, _live):
        for number, organization_id in enumerate([ORG, ORG, OTHER_ORG]):
            async with sessions() as session:
                session.add(Order(id=number, organization_id=organization_id))
                await session.commit()

    calls = reported(monkeypatch, scenario, collect_seconds=1.0)

    assert len(calls) == 1
    assert {change["organization_id"] for change in calls[0]["changes"]} == {str(ORG), str(OTHER_ORG)}


def test_a_personal_row_names_its_user_and_is_dropped_without_one(monkeypatch):
    async def scenario(sessions, _live):
        async with sessions() as session:
            session.add_all([Order(id=1, organization_id=ORG), Reminder(id=1, user_id=USER), Reminder(id=2)])
            await session.commit()

    told = changes(reported(monkeypatch, scenario))

    assert len(told) == 2
    assert company("purchase-orders") in told
    assert {"user_id": str(USER), "resources": ["reminders"]} in told


def test_nothing_saved_nothing_said(monkeypatch):
    async def scenario(sessions, _live):
        async with sessions() as session:
            session.add(Order(id=1, organization_id=ORG))
            await session.flush()
            await session.rollback()
            await session.get(Order, 1)
            await session.commit()  # only read
            session.add(Outbox(id=1, organization_id=ORG))  # bookkeeping
            await session.commit()

    assert reported(monkeypatch, scenario) == []


def test_a_savepoint_is_reported_with_the_whole_transaction(monkeypatch):
    async def scenario(sessions, live):
        async with sessions() as session:
            async with session.begin_nested():
                session.add(Order(id=1, organization_id=ORG))
            assert not live._waiting  # released, but not saved yet
            await session.commit()

    assert changes(reported(monkeypatch, scenario)) == [company("purchase-orders")]


def test_a_write_during_a_read_request_is_not_reported(monkeypatch):
    """Else every open tab would read again, which writes again, without end."""

    async def scenario(sessions, live):
        app = FastAPI()
        app.add_middleware(ReadRequestsMiddleware)

        @app.api_route("/orders/{number}", methods=["GET", "POST"])
        async def touch(number: int) -> dict:
            async with sessions() as session:
                session.add(Order(id=number, organization_id=ORG))
                await session.commit()
            return {}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
            await client.get("/orders/1")
            await sent(live)
            await client.post("/orders/2")

    assert len(reported(monkeypatch, scenario)) == 1


@pytest.mark.parametrize("gateway_status", [403, 500])
def test_a_refusing_gateway_does_not_fail_the_save(monkeypatch, gateway_status):
    async def scenario(sessions, _live):
        async with sessions() as session:
            session.add(Order(id=1, organization_id=ORG))
            await session.commit()
            assert await session.get(Order, 1)

    assert len(reported(monkeypatch, scenario, gateway_status)) == 1


def test_a_mistake_here_does_not_fail_the_save(monkeypatch):
    async def scenario(sessions, live):
        monkeypatch.setattr(live, "_note", lambda *_: 1 / 0)
        async with sessions() as session:
            session.add(Order(id=1, organization_id=ORG))
            await session.commit()
            assert await session.get(Order, 1)

    assert reported(monkeypatch, scenario) == []


def test_without_a_gateway_nothing_is_listened_to():
    live = LiveUpdates()
    live.start("", "", "purchasing")
    assert live._http is None
    asyncio.run(live.stop())
