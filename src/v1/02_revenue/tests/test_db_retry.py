"""retry_on_conflict: a deadlock victim or snapshot conflict is run again; nothing else is."""

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from services.db_retry import retry_on_conflict
from services.company_sources import CompanyConnectors
from tests.prospect_run_helpers import factory, serving  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


class Driver(Exception):
    pass


def conflict(code: int) -> OperationalError:
    return OperationalError("stmt", {}, Driver(code, "message"))


async def test_a_deadlock_is_run_again_and_the_result_returned():
    calls = []

    async def operation():
        calls.append(1)
        if len(calls) < 3:
            raise conflict(1213)
        return "saved"

    assert await retry_on_conflict(operation) == "saved" and len(calls) == 3


async def test_snapshot_conflict_1020_is_run_again():
    calls = []

    async def operation():
        calls.append(1)
        if len(calls) == 1:
            raise conflict(1020)
        return "ok"

    assert await retry_on_conflict(operation) == "ok"


async def test_the_last_conflict_and_other_errors_are_raised_without_more_tries():
    calls = []

    async def always():
        calls.append(1)
        raise conflict(1213)

    with pytest.raises(OperationalError):
        await retry_on_conflict(always, attempts=3)
    assert len(calls) == 3

    other = []

    async def lost_connection():
        other.append(1)
        raise OperationalError("stmt", {}, Driver(2013, "gone"))

    with pytest.raises(OperationalError):
        await retry_on_conflict(lost_connection)
    assert len(other) == 1

    async def duplicate():
        raise IntegrityError("stmt", {}, Driver(1062, "dup"))

    with pytest.raises(IntegrityError):
        await retry_on_conflict(duplicate)


async def test_the_page_of_a_run_is_stored_again_from_its_starting_counters_after_a_deadlock(factory, monkeypatch):
    """The counters the first attempt had advanced must not be counted twice."""
    from datetime import date

    from services import prospect_runs
    from tests.conftest import TEST_ORG_ID
    from tests.prospect_run_helpers import FakeConnector, rec
    from tests.test_prospect_runs import _runs

    real = prospect_runs._write_page
    attempts = []

    async def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            args[4].found += 99  # a counter the failed attempt had advanced
            raise conflict(1213)
        return await real(*args, **kwargs)

    monkeypatch.setattr(prospect_runs, "_write_page", flaky)
    connector = FakeConnector([[rec("1", date.today()), rec("2", date.today())]])
    await prospect_runs.run_source_country(factory, serving(CompanyConnectors({"opencorporates": connector})), TEST_ORG_ID, "opencorporates", "GB", today=date.today())
    [run] = await _runs(factory)
    assert (run.found, run.created, len(attempts)) == (2, 2, 2)
