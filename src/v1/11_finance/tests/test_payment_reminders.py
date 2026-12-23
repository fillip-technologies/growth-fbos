"""Payment reminders for unpaid invoices (Money plan phase 7, step 7.8)."""
from datetime import date, timedelta
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from exceptions import FinanceServiceError, MailUnavailableError
from finance.reminders import dunning_level, stage_due
from models.collection import CollectionCase, CollectionFollowup
from models.document_email import DocumentEmail
from models.invoice import Invoice
from services import customer_emails
from services.collection_service import CollectionService
from services.razorpay_client import RazorpayClient
from services.reminder_runner import send_due_reminders
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, FakeCrm
from tests.test_customer_emails import FakeMail, _contacts, mail  # noqa: F401 (fixture)
from tests.test_finance_flow import customer, draft, issue
from tests.test_payment_links import _enable_rzp, enc_key, fake_rzp  # noqa: F401 (fixtures)

pytestmark = pytest.mark.asyncio

SCHEDULE = [-3, 0, 3, 7, 14]


@pytest.fixture
def factory(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


async def _turn_on(client, **over) -> None:
    current = await client.get(f"{BASE}/billing-settings")
    res = await client.patch(
        f"{BASE}/billing-settings",
        json={"invoice_reminders_enabled": True, **over},
        headers={"If-Match": f'"{current.json()["version"]}"'},
    )
    assert res.status_code == 200, res.text


async def _issued(client, crm: FakeCrm, name: str = "Late Co") -> tuple[str, dict, date]:
    cust_id = customer(crm, name=name)
    _contacts(crm, cust_id)
    invoice = await issue(client, await draft(client, cust_id))
    return cust_id, invoice, date.fromisoformat(invoice["due_date"])


async def _open_cases(factory, today: date) -> None:
    """What staff do with the collections refresh; the runner never opens cases."""
    async with factory() as session:
        await CollectionService.refresh(session, TEST_ORG_ID, today, uuid.uuid4())
        await session.commit()


async def _log_call(client, **body) -> None:
    case = (await client.get(f"{BASE}/collection-cases")).json()["data"][0]
    res = await client.post(
        f"{BASE}/collection-cases/{case['id']}/follow-ups",
        json={"channel": "call", "notes": "Spoke to them", **body},
    )
    assert res.status_code == 201, res.text


async def _row(db_session, model, ident):
    return await db_session.get(model, uuid.UUID(ident), populate_existing=True)


async def _all(db_session, model) -> list:
    return list((await db_session.execute(select(model).execution_options(populate_existing=True))).scalars())


async def test_only_the_latest_stage_reached_recently_is_due():
    assert [stage_due(days, SCHEDULE) for days in (-4, -3, -1, 0, 2, 3, 13, 14, 21, 22)] == [
        None, -3, -3, 0, 0, 3, 7, 14, 14, None,
    ]
    assert [dunning_level(stage, SCHEDULE) for stage in SCHEDULE] == [0, 0, 1, 2, 3]


async def test_reminders_are_off_until_the_company_turns_them_on(async_client, factory, crm: FakeCrm, mail):
    _, _, due = await _issued(async_client, crm)
    counts = await send_due_reminders(factory, today=due)
    assert counts["sent"] == 0 and mail.sent == []


async def test_each_stage_goes_once_and_overdue_ones_are_logged_on_the_case(
    async_client, db_session, factory, crm: FakeCrm, enc_key, mail
):
    cust_id, invoice, due = await _issued(async_client, crm)
    await _turn_on(async_client)

    assert (await send_due_reminders(factory, today=due - timedelta(days=4)))["sent"] == 0
    assert (await send_due_reminders(factory, today=due - timedelta(days=3)))["sent"] == 1
    assert (await send_due_reminders(factory, today=due - timedelta(days=3)))["sent"] == 0
    assert (await send_due_reminders(factory, today=due - timedelta(days=2)))["sent"] == 0
    first = mail.sent[0]
    assert first["to"] == ["priya@buyer.test"] and first["source"] == "finance.reminder"
    assert first["user_id"] is None and first["can_use_any"] is False
    assert "in 3 days" in first["text"] and "Amount to pay: INR 1,180.00" in first["text"]
    assert "View your invoices and statement online:" in first["text"]
    assert first["attachments"][0]["mime_type"] == "application/pdf"
    await _open_cases(factory, due + timedelta(days=1))
    assert (await send_due_reminders(factory, today=due + timedelta(days=3)))["sent"] == 1
    assert (await send_due_reminders(factory, today=due + timedelta(days=7)))["sent"] == 1
    assert "7 days overdue" in mail.sent[-1]["text"]
    case = (await _all(db_session, CollectionCase))[0]
    assert case.dunning_level == 2
    notes = [f.notes for f in await _all(db_session, CollectionFollowup)]
    assert len(notes) == 2 and all(invoice["invoice_no"] in note for note in notes)
    assert (await _row(db_session, Invoice, invoice["id"])).reminder_offset == 7

    history = (await async_client.get(f"{BASE}/invoices/{invoice['id']}/emails")).json()["items"]
    assert [h["source"] for h in history] == ["reminder"] * 3 and history[0]["sent_by"] is None


async def test_old_debts_are_not_all_chased_when_switched_on(async_client, factory, crm: FakeCrm, mail):
    _, _, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    assert (await send_due_reminders(factory, today=due + timedelta(days=60)))["sent"] == 0
    assert mail.sent == []


async def test_company_schedule(async_client, factory, crm: FakeCrm, enc_key, mail):
    _, _, due = await _issued(async_client, crm)
    await _turn_on(async_client, invoice_reminder_days=[10, 1, 1])
    assert (await async_client.get(f"{BASE}/billing-settings")).json()["invoice_reminder_days"] == [1, 10]
    assert (await send_due_reminders(factory, today=due))["sent"] == 0
    assert (await send_due_reminders(factory, today=due + timedelta(days=1)))["sent"] == 1


@pytest.mark.parametrize("body", [
    {"invoice_reminders_enabled": None}, {"invoice_reminder_days": []}, {"invoice_reminder_days": [91]},
])
async def test_bad_reminder_settings_are_refused(async_client, body):
    res = await async_client.patch(f"{BASE}/billing-settings", json=body, headers={"If-Match": '"0"'})
    assert res.status_code == 422, res.text


async def test_opted_out_customers_are_left_alone(async_client, factory, crm: FakeCrm, enc_key, mail):
    cust_id, _, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    url = f"{BASE}/customers/{cust_id}/reminder-settings"
    assert (await async_client.get(url)).json() == {"opted_out": False}
    assert (await async_client.put(url, json={"opted_out": True})).json() == {"opted_out": True}
    assert (await send_due_reminders(factory, today=due))["sent"] == 0

    other = {"X-Organization-Id": str(OTHER_ORG_ID)}
    assert (await async_client.put(url, json={"opted_out": False}, headers=other)).status_code == 404
    assert (await async_client.get(url)).json() == {"opted_out": True}


async def test_an_overdue_customer_without_an_owner_is_reminded_and_gets_no_case(
    async_client, db_session, factory, crm: FakeCrm, enc_key, mail
):
    _, _, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    assert (await send_due_reminders(factory, today=due + timedelta(days=3)))["sent"] == 1
    assert await _all(db_session, CollectionCase) == []
    assert await _all(db_session, CollectionFollowup) == []


@pytest.mark.parametrize("body", [{"outcome": "promised"}, {"outcome": "disputed"}])
async def test_promised_and_disputed_cases_are_not_chased(async_client, factory, crm: FakeCrm, enc_key, mail, body):
    _, _, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    await _open_cases(factory, due + timedelta(days=1))
    await _log_call(async_client, **body)
    counts = await send_due_reminders(factory, today=due + timedelta(days=7))
    assert counts["sent"] == 0 and counts["held"] == 1


@pytest.mark.parametrize("promised_after", [5, 30])  # inside the schedule, and well past its last stage
async def test_reminders_start_again_the_day_after_a_broken_promise(
    async_client, factory, crm: FakeCrm, enc_key, mail, promised_after
):
    _, _, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    await _open_cases(factory, due + timedelta(days=1))
    promised = due + timedelta(days=promised_after)
    await _log_call(async_client, outcome="promised", promised_date=promised.isoformat())

    assert (await send_due_reminders(factory, today=promised))["sent"] == 0
    assert (await send_due_reminders(factory, today=promised + timedelta(days=1)))["sent"] == 1
    assert (await send_due_reminders(factory, today=promised + timedelta(days=1)))["sent"] == 0


async def test_a_new_promise_without_a_date_holds_again(async_client, factory, crm: FakeCrm, enc_key, mail):
    _, _, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    await _open_cases(factory, due + timedelta(days=1))
    await _log_call(async_client, outcome="promised", promised_date=(due + timedelta(days=2)).isoformat())
    await _log_call(async_client, outcome="promised")
    assert (await send_due_reminders(factory, today=due + timedelta(days=7)))["held"] == 1


async def test_one_invoice_that_breaks_does_not_stop_the_others(
    async_client, factory, crm: FakeCrm, enc_key, mail, monkeypatch
):
    _, broken, due = await _issued(async_client, crm, name="Broken Co")
    _, fine, _ = await _issued(async_client, crm, name="Fine Co")
    await _turn_on(async_client)
    real = customer_emails.InvoiceService.get_invoice_pdf

    async def render(session, invoice_id, org_id):
        if str(invoice_id) == broken["id"]:
            raise RuntimeError("the PDF would not render")
        return await real(session, invoice_id, org_id)

    monkeypatch.setattr(customer_emails.InvoiceService, "get_invoice_pdf", render)
    counts = await send_due_reminders(factory, today=due)
    assert counts["sent"] == 1 and counts["failed"] == 1
    assert fine["invoice_no"] in mail.sent[0]["subject"]


async def test_paid_invoices_and_customers_without_an_email_get_nothing(
    async_client, db_session, factory, crm: FakeCrm, enc_key, mail
):
    cust_id, invoice, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    crm.contact_rows[cust_id] = []
    counts = await send_due_reminders(factory, today=due)
    assert counts["no_contact"] == 1 and mail.sent == []
    assert (await _row(db_session, Invoice, invoice["id"])).reminder_offset is None  # tried again later

    paid = await async_client.post(
        f"{BASE}/payments",
        json={
            "client_id": cust_id, "received_on": date.today().isoformat(), "method": "bank_transfer",
            "amount": {"amount": 1180, "currency": "INR"},
            "allocations": [{"invoice_id": invoice["id"], "amount": {"amount": 1180, "currency": "INR"}}],
        },
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert paid.status_code == 201, paid.text
    _contacts(crm, cust_id)
    assert (await send_due_reminders(factory, today=due))["sent"] == 0 and mail.sent == []


@pytest.mark.parametrize("failure", [
    MailUnavailableError(), FinanceServiceError(422, "MAIL_ACCOUNT_REQUIRED", "No mail account"),
])
async def test_a_reminder_that_did_not_leave_is_tried_again(
    async_client, db_session, factory, crm: FakeCrm, enc_key, mail: FakeMail, failure
):
    _, invoice, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    mail.fail = failure
    assert (await send_due_reminders(factory, today=due))["failed"] == 1
    assert (await _row(db_session, Invoice, invoice["id"])).reminder_offset is None
    mail.fail = None
    assert (await send_due_reminders(factory, today=due))["sent"] == 1
    assert [row.status for row in await _all(db_session, DocumentEmail)] == ["sent"]


async def test_a_reminder_that_may_have_left_is_not_repeated(
    async_client, db_session, factory, crm: FakeCrm, enc_key, mail: FakeMail
):
    _, invoice, due = await _issued(async_client, crm)
    await _turn_on(async_client)
    mail.fail = MailUnavailableError(maybe_sent=True)
    assert (await send_due_reminders(factory, today=due))["failed"] == 1
    mail.fail = None
    assert (await send_due_reminders(factory, today=due))["sent"] == 0 and mail.sent == []
    assert (await _row(db_session, Invoice, invoice["id"])).reminder_offset == 0


async def test_the_pay_link_goes_in_when_razorpay_is_on_and_is_left_out_when_it_fails(
    async_client, factory, crm: FakeCrm, enc_key, fake_rzp, mail
):
    calls, _, rzp = fake_rzp
    _, _, due = await _issued(async_client, crm)
    await _enable_rzp(async_client)
    await _turn_on(async_client)

    class Down(RazorpayClient):
        def __init__(self) -> None:
            pass

        async def create_payment_link(self, *args, **kwargs):
            raise FinanceServiceError(502, "GATEWAY_ERROR", "Razorpay is down")

    assert (await send_due_reminders(factory, today=due - timedelta(days=3), rzp_client=Down()))["sent"] == 1
    assert "Pay this invoice online" not in mail.sent[0]["text"] and calls == []

    assert (await send_due_reminders(factory, today=due, rzp_client=rzp))["sent"] == 1
    assert "Pay this invoice online: https://rzp.io/i/link1" in mail.sent[1]["text"]


async def test_mail_client_marks_only_unclear_failures():
    import httpx

    from services.mail_client import MailClient

    async def outcome(reply) -> bool:
        def respond(request: httpx.Request) -> httpx.Response:
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(reply)

        async with httpx.AsyncClient(base_url="http://comm", transport=httpx.MockTransport(respond)) as http:
            with pytest.raises(MailUnavailableError) as error:
                await MailClient(http, "tok").send({"subject": "s"})
        return error.value.maybe_sent

    assert [await outcome(reply) for reply in (httpx.ConnectError("x"), 502, 503)] == [False, False, False]
    assert [await outcome(reply) for reply in (httpx.ReadTimeout("x"), 500, 504)] == [True, True, True]
