"""Tests for A9: backfill of existing `contract_type='amc'` contracts into `amcs` (scratch DB only)."""

from datetime import date
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from models import Base
from models.amc import Amc, AmcPlan
from models.client import Client
from models.contract import Contract, ContractTerm
from models.offering import Offering
from services.amc_backfill import IMPORTED_PLAN_NAME, backfill_amcs

# The service folder, where backfill_amcs.py lives; the script runs with the same Python as pytest.
SERVICE_DIR = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_backfill_report_apply_validation_and_idempotency(tmp_path):
    db_file = tmp_path / "backfill_scratch.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    org1 = uuid.uuid4()
    org2 = uuid.uuid4()
    try:
        async with sessions() as s:
            off1 = Offering(
                organization_id=org1,
                vertical_id=uuid.uuid4(),
                code="AMC-1",
                name="Legacy AMC",
                billing_model="recurring",
                list_price=12000,
            )
            off2 = Offering(
                organization_id=org2,
                vertical_id=uuid.uuid4(),
                code="AMC-2",
                name="Org2 AMC",
                billing_model="recurring",
                list_price=24000,
            )
            c1 = Client(organization_id=org1, code="C-1", name="Acme", client_type="private", status="active", owner_user_id=uuid.uuid4())
            c2 = Client(organization_id=org2, code="C-2", name="Beta", client_type="private", status="active", owner_user_id=uuid.uuid4())
            s.add_all([off1, off2, c1, c2])
            await s.flush()

            k_active = Contract(
                organization_id=org1,
                client_id=c1.id,
                contract_no="CT-2025-0001",
                contract_type="amc",
                status="active",
                start_date=date(2025, 4, 1),
                end_date=date(2026, 3, 31),
                total_value=12000,
                currency="INR",
            )
            k_expired = Contract(
                organization_id=org1,
                client_id=c1.id,
                contract_no="CT-2024-0001",
                contract_type="amc",
                status="expired",
                start_date=date(2024, 4, 1),
                end_date=date(2025, 3, 31),
                total_value=10000,
                currency="INR",
            )
            k_cancelled = Contract(
                organization_id=org2,
                client_id=c2.id,
                contract_no="CT-2025-0002",
                contract_type="amc",
                status="cancelled",
                start_date=date(2025, 1, 1),
                end_date=date(2025, 12, 31),
                total_value=24000,
                currency="INR",
            )
            k_non_amc = Contract(
                organization_id=org1,
                client_id=c1.id,
                contract_no="CT-2025-PROJ",
                contract_type="project",
                status="active",
                start_date=date(2025, 4, 1),
                total_value=50000,
                currency="INR",
            )
            s.add_all([k_active, k_expired, k_cancelled, k_non_amc])
            await s.flush()
            s.add_all(
                [
                    ContractTerm(
                        contract_id=k_active.id,
                        offering_id=off1.id,
                        quantity=1,
                        unit_price=12000,
                        billing_model="recurring",
                    ),
                    ContractTerm(
                        contract_id=k_expired.id,
                        offering_id=off1.id,
                        quantity=1,
                        unit_price=10000,
                        billing_model="recurring",
                    ),
                    ContractTerm(
                        contract_id=k_cancelled.id,
                        offering_id=off2.id,
                        quantity=1,
                        unit_price=24000,
                        billing_model="recurring",
                    ),
                ]
            )
            await s.commit()

        # 1. Default report only creates nothing.
        rep = await backfill_amcs(sessions, apply=False)
        assert not rep.errors
        assert rep.checked == 3
        assert len(rep.candidates) == 3
        assert rep.created == 0
        async with sessions() as s:
            assert (await s.execute(select(Amc))).scalars().all() == []

        # 2. Apply via CLI script against scratch SQLite DB.
        env = os.environ.copy()
        env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_file}"
        cli_report = subprocess.run(
            [sys.executable, "backfill_amcs.py"],
            cwd=SERVICE_DIR,
            env=env,
            capture_output=True,
            text=True,
        )
        assert cli_report.returncode == 0, f"STDOUT:\n{cli_report.stdout}\nSTDERR:\n{cli_report.stderr}"
        assert "3 would be created" in cli_report.stdout

        cli_apply = subprocess.run(
            [sys.executable, "backfill_amcs.py", "--apply"],
            cwd=SERVICE_DIR,
            env=env,
            capture_output=True,
            text=True,
        )
        assert cli_apply.returncode == 0, f"STDOUT:\n{cli_apply.stdout}\nSTDERR:\n{cli_apply.stderr}"
        assert "3 created" in cli_apply.stdout

        async with sessions() as s:
            amcs = (await s.execute(select(Amc).order_by(Amc.start_date.asc()))).scalars().all()
            assert len(amcs) == 3
            by_contract = {a.amc_contract_id: a for a in amcs}
            assert by_contract[k_active.id].status == "active"
            assert by_contract[k_expired.id].status == "expired"
            assert by_contract[k_cancelled.id].status == "cancelled"
            assert float(by_contract[k_active.id].price) == 12000.0

            plans = (await s.execute(select(AmcPlan).where(AmcPlan.name == IMPORTED_PLAN_NAME))).scalars().all()
            assert len(plans) == 2
            by_org_plan = {p.organization_id: p for p in plans}
            assert by_org_plan[org1].billed_as_offering_id == off1.id
            assert by_org_plan[org2].billed_as_offering_id == off2.id

        # 3. Second run is safe & creates nothing.
        rep2 = await backfill_amcs(sessions, apply=True)
        assert rep2.created == 0
        assert rep2.candidates == []

        # 4. Pre-check stops all writes if any new candidate is invalid (no term & no Imported AMC plan).
        org3 = uuid.uuid4()
        async with sessions() as s:
            c3 = Client(organization_id=org3, code="C-3", name="Gamma", client_type="private", status="active", owner_user_id=uuid.uuid4())
            s.add(c3)
            await s.flush()
            bad_contract = Contract(
                organization_id=org3,
                client_id=c3.id,
                contract_no="CT-2026-BAD",
                contract_type="amc",
                status="active",
                start_date=date(2026, 1, 1),
                total_value=5000,
                currency="INR",
            )
            # Also add a valid unlinked contract in org1 to prove org1 is NOT written when org3 fails validation.
            ok_contract = Contract(
                organization_id=org1,
                client_id=c1.id,
                contract_no="CT-2026-OK2",
                contract_type="amc",
                status="active",
                start_date=date(2026, 2, 1),
                end_date=date(2027, 1, 31),
                total_value=8000,
                currency="INR",
            )
            s.add_all([bad_contract, ok_contract])
            await s.commit()

        rep_bad = await backfill_amcs(sessions, apply=True)
        assert len(rep_bad.errors) == 1
        assert rep_bad.created == 0
        async with sessions() as s:
            assert (await s.scalar(select(Amc.id).where(Amc.amc_contract_id == ok_contract.id))) is None
    finally:
        await engine.dispose()
