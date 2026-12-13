"""
A proposal's file and emailing it to the customer.

Written in FBOS (online): a draft is previewed on the fly, marked "Draft", and never stored. Sending
renders the final PDF once, stores it in documents on the proposal, and marks the proposal sent, all
before the email leaves; the caller commits only after it has. If the email fails, nothing is
committed and the PDF already stored is reused (as its next version) on the next try.

Uploaded: the team's own file (a PDF or Word document attached to the proposal) is what the customer
gets. Nothing is drawn; sending freezes the file's version at that moment.
"""

import base64
from dataclasses import dataclass
from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import (
    DocumentNotAttachedError,
    InvalidStateTransitionError,
    ProposalFileRequiredError,
    ProposalFileTypeNotAllowedError,
    ProposalFrozenError,
    ProposalNotEmailableError,
    ProposalNotUploadedError,
)
from models.client import Client
from models.opportunity import Opportunity
from models.proposal import Proposal
from schemas.customer_email import EmailedFile
from schemas.proposal import PROPOSAL_FILE_TYPES, ProposalEmailCreate, ProposalEmailDraft, ProposalEmailSent
from services import customer_email, pdf_render, proposal_service
from services.documents_client import DocumentsClient, SubjectRef
from services.identity_client import Actor

SUBJECT_TYPE = "revenue.proposal"
PDF_MIME = "application/pdf"


def subject(proposal: Proposal) -> SubjectRef:
    return SubjectRef(SUBJECT_TYPE, proposal.id)


def file_name(proposal: Proposal) -> str:
    return f"{proposal.proposal_no} v{proposal.version_no}.pdf"


def pdf_title(proposal: Proposal) -> str:
    return f"Proposal {proposal_service.label(proposal)}"


async def render(session: AsyncSession, org_id: uuid.UUID, proposal: Proposal, draft: bool) -> bytes:
    client = await session.get(Client, proposal.client_id)
    org = await pdf_render.letterhead(session, org_id)
    images = await pdf_render.letterhead_images(session, org_id)
    items = await proposal_service.item_responses(session, proposal)
    html = pdf_render.proposal_html(org, pdf_render.customer(client), proposal, items, draft, images)
    return await pdf_render.to_pdf(html)


@dataclass(frozen=True)
class StoredPdf:
    """What the customer gets (a drawn PDF, or the uploaded file) with the name and type it goes as."""

    content: bytes
    document_id: uuid.UUID
    version_no: int
    file_name: str
    mime_type: str = PDF_MIME

    def as_record(self) -> dict:
        return {"document_id": str(self.document_id), "version_no": self.version_no, "file_name": self.file_name}


def _sent_name(proposal: Proposal) -> str:
    return proposal.file_name if proposal.source == "uploaded" and proposal.file_name else file_name(proposal)


async def _attached(
    documents: DocumentsClient, authorization: str, org_id: uuid.UUID, proposal: Proposal, document_id: uuid.UUID,
) -> dict:
    """The document as listed on the proposal, with a current version; DOCUMENT_NOT_ATTACHED otherwise."""
    found = next(
        (
            doc for doc in await documents.list_for_subject(authorization, org_id, subject(proposal))
            if doc.get("id") == str(document_id) and doc.get("current_version")
        ),
        None,
    )
    if found is None:
        raise DocumentNotAttachedError(document_id)
    return found


async def _uploaded_file(
    session: AsyncSession, org_id: uuid.UUID, proposal: Proposal, documents: DocumentsClient, authorization: str,
    freeze: bool,
) -> StoredPdf:
    """The uploaded file: the version the customer got once sent, else the current one (kept on the proposal if `freeze`)."""
    if not proposal.file_document_id:
        raise ProposalFileRequiredError()
    if proposal.pdf_document_id and proposal.pdf_version_no:
        document_id, version_no = proposal.pdf_document_id, proposal.pdf_version_no
    else:
        doc = await _attached(documents, authorization, org_id, proposal, proposal.file_document_id)
        document_id, version_no = proposal.file_document_id, doc["current_version"]["version_no"]
        if freeze:
            proposal.pdf_document_id, proposal.pdf_version_no = document_id, version_no
    content = await documents.download(authorization, org_id, document_id, version_no, timeout=settings.mail_timeout_seconds)
    return StoredPdf(
        content, document_id, version_no, _sent_name(proposal), proposal.file_mime_type or "application/octet-stream",
    )


async def view(
    session: AsyncSession, org_id: uuid.UUID, proposal: Proposal, documents: DocumentsClient, authorization: str,
) -> tuple[bytes, str, str]:
    """What GET /pdf shows: (content, mime type, file name)."""
    if proposal.source == "uploaded":
        shown = await _uploaded_file(session, org_id, proposal, documents, authorization, freeze=False)
        return shown.content, shown.mime_type, shown.file_name
    if proposal.pdf_document_id and proposal.pdf_version_no:
        content = (await final_pdf(session, org_id, proposal, documents, authorization)).content
    else:
        content = await render(session, org_id, proposal, draft=proposal.status == "draft")
    return content, PDF_MIME, file_name(proposal)


async def final_pdf(
    session: AsyncSession, org_id: uuid.UUID, proposal: Proposal, documents: DocumentsClient, authorization: str,
) -> StoredPdf:
    """
    What the customer gets. Uploaded: the file, its version frozen on the proposal. Written: the stored
    PDF once there is one, else rendered now and stored.
    """
    if proposal.source == "uploaded":
        return await _uploaded_file(session, org_id, proposal, documents, authorization, freeze=True)
    if proposal.pdf_document_id and proposal.pdf_version_no:
        content = await documents.download(
            authorization, org_id, proposal.pdf_document_id, proposal.pdf_version_no, timeout=settings.mail_timeout_seconds
        )
        return StoredPdf(content, proposal.pdf_document_id, proposal.pdf_version_no, file_name(proposal))

    content = await render(session, org_id, proposal, draft=False)
    title = pdf_title(proposal)
    # A send that failed after storing left its PDF on the proposal: this one is its next version.
    earlier = next(
        (doc for doc in await documents.list_for_subject(authorization, org_id, subject(proposal)) if doc.get("title") == title),
        None,
    )
    stored = await documents.store_file(
        authorization, org_id, subject(proposal), file_name(proposal), content, title,
        document_id=uuid.UUID(earlier["id"]) if earlier else None,
    )
    document_id, version_no = uuid.UUID(stored["id"]), stored["current_version"]["version_no"]
    proposal.pdf_document_id, proposal.pdf_version_no = document_id, version_no
    return StoredPdf(content, document_id, version_no, file_name(proposal))


async def set_file(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, documents: DocumentsClient, authorization: str,
    proposal_id: uuid.UUID, document_id: Optional[uuid.UUID], if_match: Optional[str],
) -> Proposal:
    """Make an attached PDF or Word document the uploaded draft's file, or with None clear it."""
    proposal = await proposal_service.get_in_org(session, org_id, proposal_id)
    proposal_service.check_version(if_match, proposal.version)
    if proposal.status != "draft":
        raise ProposalFrozenError(proposal.status)
    if proposal.source != "uploaded":
        raise ProposalNotUploadedError()
    if document_id is None:
        if not proposal.file_document_id:
            return proposal
        cleared = {"document_id": str(proposal.file_document_id), "file_name": proposal.file_name}
        proposal_service.set_file(proposal, None, None, None)
        proposal.version += 1
        await proposal_service.record(session, org_id, proposal, "file_cleared", actor.user_id, data=cleared)
        return proposal

    version = (await _attached(documents, authorization, org_id, proposal, document_id))["current_version"]
    mime_type = version.get("mime_type")
    if mime_type not in PROPOSAL_FILE_TYPES:
        raise ProposalFileTypeNotAllowedError(mime_type, PROPOSAL_FILE_TYPES)
    proposal_service.set_file(proposal, document_id, version.get("file_name"), mime_type)
    proposal.version += 1
    await proposal_service.record(
        session, org_id, proposal, "file_set", actor.user_id,
        data={"document_id": str(document_id), "file_name": version.get("file_name")},
    )
    return proposal


async def mark_sent(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, documents: DocumentsClient, authorization: str,
    proposal_id: uuid.UUID, if_match: Optional[str],
) -> Proposal:
    """Handed to the customer some other way: its PDF is stored and it is sent."""
    proposal = await proposal_service.get_in_org(session, org_id, proposal_id)
    proposal_service.check_version(if_match, proposal.version)
    if proposal.status != "draft":
        raise InvalidStateTransitionError(proposal.status, "send")
    await proposal_service.ensure_sendable(session, proposal)
    await final_pdf(session, org_id, proposal, documents, authorization)
    await proposal_service.mark_sent(
        session, org_id, proposal, actor.user_id,
        timeline=f"Marked proposal {proposal_service.label(proposal)} as sent to the customer.",
    )
    return proposal


async def build_draft(session: AsyncSession, org_id: uuid.UUID, actor: Actor, proposal_id: uuid.UUID) -> ProposalEmailDraft:
    proposal = await proposal_service.get_in_org(session, org_id, proposal_id)
    client = await session.get(Client, proposal.client_id)
    opportunity = await session.get(Opportunity, proposal.opportunity_id)
    contacts = await customer_email.contacts(session, proposal.client_id, opportunity)
    primary = customer_email.primary(contacts)
    message = (
        f"{customer_email.greeting(primary)}\n\n"
        f"Thank you for your time. Please find attached our proposal {proposal_service.label(proposal)}, "
        f"\"{proposal.title}\", setting out what we understood of your requirements and how we would meet them.\n\n"
        "We would be glad to discuss it and adjust anything you would like changed.\n\n"
        f"Regards,\n{actor.name}"
    )
    return ProposalEmailDraft(
        sender=await customer_email.sender(actor),
        contacts=contacts,
        to=[primary.email] if primary else [],
        subject=f"Proposal {proposal_service.label(proposal)}: {proposal.title} - {client.name}",
        message=message,
        marks_sent=proposal.status == "draft",
        emailable=proposal.status in proposal_service.EMAILABLE,
    )


async def send(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, documents: DocumentsClient, authorization: str,
    proposal_id: uuid.UUID, data: ProposalEmailCreate, if_match: Optional[str],
) -> ProposalEmailSent:
    """The proposal's PDF (and any files chosen from it) to the customer. The caller commits after this returns."""
    proposal = await proposal_service.get_in_org(session, org_id, proposal_id)
    if proposal.status not in proposal_service.EMAILABLE:
        raise ProposalNotEmailableError(proposal.status)
    marks_sent = proposal.status == "draft"
    if marks_sent:
        proposal_service.check_version(if_match, proposal.version)
        await proposal_service.ensure_sendable(session, proposal)

    # Chosen files first: a missing or oversized one refuses the email before anything changes.
    # The proposal itself goes first; picked again from the files, it isn't attached twice.
    sent_ids = {proposal.file_document_id, proposal.pdf_document_id} - {None}
    chosen = [i for i in data.document_ids if i not in sent_ids]
    attached, files = await customer_email.attachments(documents, authorization, org_id, subject(proposal), chosen)
    pdf = await final_pdf(session, org_id, proposal, documents, authorization)
    attached, files = customer_email.exclude_attachment(attached, files, pdf.document_id)
    attached = [{
        "file_name": pdf.file_name, "mime_type": pdf.mime_type,
        "content_base64": base64.b64encode(pdf.content).decode("ascii"),
    }] + attached
    files = [EmailedFile(document_id=pdf.document_id, file_name=pdf.file_name, size_bytes=len(pdf.content))] + files

    if marks_sent:
        await proposal_service.mark_sent(session, org_id, proposal, actor.user_id, timeline=None)

    sent = await customer_email.deliver(data, attached, actor, "revenue.proposal")

    await proposal_service.record(
        session, org_id, proposal, "emailed", actor.user_id,
        data=customer_email.event_data(data, files, sent=sent, sent_by=actor.name, pdf=pdf.as_record()),
        timeline=customer_email.summary(f"proposal {proposal_service.label(proposal)}", data, files),
        timeline_type="email",
    )
    return ProposalEmailSent(
        from_address=sent["from_address"], from_name=sent["from_name"], to=data.to, cc=data.cc, bcc=data.bcc,
        subject=data.subject, attachments=files, message_id=sent.get("message_id"),
        proposal=await proposal_service.to_response(session, proposal),
    )
