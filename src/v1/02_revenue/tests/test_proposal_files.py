"""Proposals uploaded as the team's own file (PDF or Word): setting the file, sending it, viewing it, revising it."""

import uuid

import httpx
import pytest

from models.opportunity import Opportunity
from services.documents_client import SubjectRef
from tests.conftest import FakeDocuments
from tests.test_proposals import _email, _if_match, _opportunity_with_contact, _proposal
from tests.test_quotation_emails import outbox  # noqa: F401  (fixture)
from tests.test_sales_flow import BASE, _offering

pytestmark = pytest.mark.asyncio

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


async def _uploaded(client: httpx.AsyncClient, db_session, with_services: bool = True) -> tuple[dict, str]:
    qualified = await _opportunity_with_contact(client, db_session)
    opportunity_id = qualified["opportunity"]["id"]
    items = [{"offering_id": await _offering(client), "quantity": 2}] if with_services else []
    proposal = await _proposal(client, opportunity_id, source="uploaded", items=items)
    return proposal, opportunity_id


async def _attach(
    documents: FakeDocuments, proposal: dict, name: str = "Our proposal.pdf", mime: str = PDF, content: bytes = b"%PDF-own",
) -> str:
    stored = await documents.store_file(
        "Bearer test", None, SubjectRef("revenue.proposal", uuid.UUID(proposal["id"])), name, content, name,
        mime_type=mime, category_code="attachment",
    )
    return stored["id"]


async def _set_file(client: httpx.AsyncClient, proposal: dict, document_id: str) -> httpx.Response:
    return await client.put(
        f"{BASE}/proposals/{proposal['id']}/file", json={"document_id": document_id}, headers=_if_match(proposal)
    )


async def _with_file(client, db_session, documents, **attach) -> tuple[dict, str]:
    proposal, opportunity_id = await _uploaded(client, db_session)
    res = await _set_file(client, proposal, await _attach(documents, proposal, **attach))
    assert res.status_code == 200, res.json()
    return res.json(), opportunity_id


async def test_an_uploaded_proposal_starts_without_a_file(async_client, db_session):
    proposal, _ = await _uploaded(async_client, db_session)
    assert proposal["source"] == "uploaded" and proposal["file"] is None
    assert float(proposal["total"]["amount"]) == 200000.0


async def test_setting_the_file(async_client, db_session, fake_documents):
    proposal, _ = await _with_file(async_client, db_session, fake_documents)
    assert proposal["file"]["file_name"] == "Our proposal.pdf" and proposal["file"]["mime_type"] == PDF
    events = (await async_client.get(f"{BASE}/proposals/{proposal['id']}/events")).json()
    assert [e["event"] for e in events] == ["created", "file_set"]

    cleared = await async_client.delete(f"{BASE}/proposals/{proposal['id']}/file", headers=_if_match(proposal))
    assert cleared.status_code == 200 and cleared.json()["file"] is None


async def test_a_written_proposal_takes_no_file(async_client, db_session, fake_documents):
    qualified = await _opportunity_with_contact(async_client, db_session)
    proposal = await _proposal(async_client, qualified["opportunity"]["id"])
    res = await _set_file(async_client, proposal, await _attach(fake_documents, proposal))
    assert res.status_code == 409 and res.json()["detail"]["code"] == "PROPOSAL_NOT_UPLOADED"


async def test_the_file_must_be_attached_to_the_proposal(async_client, db_session):
    proposal, _ = await _uploaded(async_client, db_session)
    res = await _set_file(async_client, proposal, str(uuid.uuid4()))
    assert res.status_code == 422 and res.json()["detail"]["code"] == "DOCUMENT_NOT_ATTACHED"


async def test_the_file_must_be_a_pdf_or_word_document(async_client, db_session, fake_documents):
    proposal, _ = await _uploaded(async_client, db_session)
    document_id = await _attach(fake_documents, proposal, name="photo.png", mime="image/png")
    res = await _set_file(async_client, proposal, document_id)
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "PROPOSAL_FILE_TYPE_NOT_ALLOWED"
    assert DOCX in res.json()["detail"]["meta"]["allowed"]


async def test_sending_needs_the_file_and_the_services(async_client, db_session, fake_documents, outbox):
    proposal, _ = await _uploaded(async_client, db_session)
    res = await async_client.post(f"{BASE}/proposals/{proposal['id']}/emails", json=_email(), headers=_if_match(proposal))
    assert res.status_code == 422 and res.json()["detail"]["code"] == "PROPOSAL_FILE_REQUIRED"

    bare, _ = await _uploaded(async_client, db_session, with_services=False)
    with_file = (await _set_file(async_client, bare, await _attach(fake_documents, bare))).json()
    res = await async_client.post(f"{BASE}/proposals/{bare['id']}/send", headers=_if_match(with_file))
    assert res.status_code == 422 and res.json()["detail"]["code"] == "PROPOSAL_SERVICES_REQUIRED"
    assert outbox == []


async def test_emailing_sends_the_file_as_it_is_and_values_the_opportunity(async_client, db_session, fake_documents, outbox):
    proposal, opportunity_id = await _with_file(
        async_client, db_session, fake_documents, name="Acme proposal.docx", mime=DOCX, content=b"word-bytes",
    )
    # Picking the file again doesn't attach it twice.
    body = _email(document_ids=[proposal["file"]["document_id"]])
    res = await async_client.post(f"{BASE}/proposals/{proposal['id']}/emails", json=body, headers=_if_match(proposal))

    assert res.status_code == 201, res.json()
    sent = res.json()["proposal"]
    assert sent["status"] == "sent"
    assert sent["pdf_document_id"] == proposal["file"]["document_id"] and sent["pdf_version_no"] == 1
    [email] = outbox
    assert [(a["file_name"], a["mime_type"]) for a in email["attachments"]] == [("Acme proposal.docx", DOCX)]

    opp = await db_session.get(Opportunity, uuid.UUID(opportunity_id))
    await db_session.refresh(opp)
    assert float(opp.expected_value) == 200000.0


async def test_viewing_an_uploaded_proposal_gives_its_file(async_client, db_session, fake_documents):
    proposal, _ = await _uploaded(async_client, db_session)
    res = await async_client.get(f"{BASE}/proposals/{proposal['id']}/pdf")
    assert res.status_code == 422 and res.json()["detail"]["code"] == "PROPOSAL_FILE_REQUIRED"

    proposal, _ = await _with_file(async_client, db_session, fake_documents, name="Plan.docx", mime=DOCX, content=b"word")
    res = await async_client.get(f"{BASE}/proposals/{proposal['id']}/pdf")
    assert res.status_code == 200 and res.content == b"word"
    assert res.headers["content-type"] == DOCX
    assert res.headers["content-disposition"].startswith('attachment; filename="Plan.docx"')


async def test_a_sent_proposal_keeps_the_version_the_customer_got(async_client, db_session, fake_documents, outbox):
    proposal, _ = await _with_file(async_client, db_session, fake_documents)
    sent = (await async_client.post(f"{BASE}/proposals/{proposal['id']}/send", headers=_if_match(proposal))).json()
    # A later version of the same document doesn't change what was sent.
    await fake_documents.store_file(
        "Bearer test", None, SubjectRef("revenue.proposal", uuid.UUID(proposal["id"])), "Our proposal.pdf", b"%PDF-new",
        "Our proposal.pdf", document_id=uuid.UUID(proposal["file"]["document_id"]),
    )
    res = await async_client.get(f"{BASE}/proposals/{proposal['id']}/pdf")
    assert res.content == b"%PDF-own"
    assert (await _set_file(async_client, sent, proposal["file"]["document_id"])).json()["detail"]["code"] == "PROPOSAL_FROZEN"


async def test_revising_an_uploaded_proposal_carries_its_file(async_client, db_session, fake_documents, outbox):
    proposal, _ = await _with_file(async_client, db_session, fake_documents)
    sent = (await async_client.post(f"{BASE}/proposals/{proposal['id']}/send", headers=_if_match(proposal))).json()

    res = await async_client.post(f"{BASE}/proposals/{sent['id']}/revisions", json={"note": "Lower price"})

    assert res.status_code == 201, res.json()
    v2 = res.json()
    assert v2["source"] == "uploaded" and v2["file"] == proposal["file"]
    assert v2["pdf_document_id"] is None
    assert fake_documents.excluded[-1] == []
    linked = await fake_documents.list_for_subject(None, None, SubjectRef("revenue.proposal", uuid.UUID(v2["id"])))
    assert [d["id"] for d in linked] == [proposal["file"]["document_id"]]


async def test_revising_a_written_proposal_leaves_its_old_pdf_behind(async_client, db_session, fake_documents, outbox):
    qualified = await _opportunity_with_contact(async_client, db_session)
    proposal = await _proposal(async_client, qualified["opportunity"]["id"], scope="Roll out the POS.")
    sent = (await async_client.post(f"{BASE}/proposals/{proposal['id']}/send", headers=_if_match(proposal))).json()

    v2 = (await async_client.post(f"{BASE}/proposals/{sent['id']}/revisions", json={})).json()

    assert fake_documents.excluded[-1] == [uuid.UUID(sent["pdf_document_id"])]
    assert await fake_documents.list_for_subject(None, None, SubjectRef("revenue.proposal", uuid.UUID(v2["id"]))) == []


async def test_a_draft_switches_between_written_and_uploaded(async_client, db_session, fake_documents):
    proposal, _ = await _with_file(async_client, db_session, fake_documents)
    res = await async_client.patch(f"{BASE}/proposals/{proposal['id']}", json={"source": "online"}, headers=_if_match(proposal))
    assert res.status_code == 200
    assert res.json()["source"] == "online" and res.json()["file"] is None and res.json()["items"]

    res = await async_client.patch(f"{BASE}/proposals/{proposal['id']}", json={"source": "uploaded"}, headers=_if_match(res.json()))
    assert res.json()["source"] == "uploaded"
