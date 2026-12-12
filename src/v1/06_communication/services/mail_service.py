"""
Outgoing email over SMTP, for Mail Controller accounts and other FBOS services.

Unlike identity's mailer, a failure is raised: the person sending is waiting on the screen
and must know whether the mail left.
"""

import asyncio
import base64
import binascii
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
import html
import logging
import smtplib
import ssl
from typing import Any, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import (
    MailAccountNotAssignedError,
    MailAccountNotFoundError,
    MailAccountPausedError,
    MailHostNotAllowedError,
    MailNotConfiguredError,
    MailSendFailedError,
    ValidationFailedError,
)
from models.mail import MailAccount, MailAccountAccess, MailMessage
from schemas.emails import (
    EmailAttachment,
    EmailContent,
    EmailCreate,
    EmailSender,
    EmailSent,
    MailAccountOption,
)
import services.crypto as crypto
import services.public_hosts as public_hosts

logger = logging.getLogger("communication.mail")

MAX_MAIL_ATTACHMENT_BYTES = 15 * 1024 * 1024


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    encryption: str
    username: Optional[str] = None
    password: Optional[str] = None


def env_config() -> SmtpConfig:
    return SmtpConfig(
        host=settings.mail_host,
        port=settings.mail_port,
        encryption=settings.mail_encryption,
        username=settings.mail_username or None,
        password=settings.mail_password or None,
    )


def text_to_html(text: str) -> str:
    paragraphs = "".join(
        f'<p style="margin:0 0 12px;line-height:1.5">{html.escape(block).replace(chr(10), "<br>")}</p>'
        for block in text.split("\n\n")
        if block.strip()
    )
    return f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#0f172a;max-width:640px">{paragraphs}</div>'


def safe_smtp_error(exc: Exception, password: Optional[str] = None) -> str:
    text = str(exc)
    if password and len(password) >= 4 and password in text:
        text = text.replace(password, "[redacted]")
    return text


def decode_attachments(
    attachments: list[EmailAttachment],
    max_total_bytes: Optional[int] = None,
) -> tuple[list[tuple[EmailAttachment, bytes]], list[dict[str, Any]]]:
    decoded: list[tuple[EmailAttachment, bytes]] = []
    meta: list[dict[str, Any]] = []
    total_bytes = 0
    for attachment in attachments:
        try:
            content = base64.b64decode(attachment.content_base64, validate=True)
        except binascii.Error as exc:
            raise ValidationFailedError(
                [{"field": "attachments", "message": f"{attachment.file_name} is not valid base64"}]
            ) from exc
        total_bytes += len(content)
        if max_total_bytes is not None and total_bytes > max_total_bytes:
            raise ValidationFailedError(
                [{"field": "attachments", "code": "too_large", "message": "Attachments must total at most 15 MB."}]
            )
        decoded.append((attachment, content))
        meta.append({"file_name": attachment.file_name, "mime_type": attachment.mime_type, "size_bytes": len(content)})
    return decoded, meta


def config_for_account(account: MailAccount) -> SmtpConfig:
    password = crypto.decrypt(account.password_encrypted) if account.password_encrypted is not None else None
    return SmtpConfig(
        host=account.host,
        port=account.port,
        encryption=account.encryption,
        username=account.username,
        password=password,
    )


def account_to_option(account: MailAccount) -> MailAccountOption:
    return MailAccountOption(
        id=account.id,
        name=account.name,
        from_name=account.from_name,
        from_address=account.from_address,
        reply_to=account.reply_to,
        is_default=account.is_default,
    )


def _build_message(
    email: EmailContent,
    from_name: str,
    from_address: str,
    reply_to_default: Optional[str] = None,
    *,
    decoded_attachments: Optional[list[tuple[EmailAttachment, bytes]]] = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = email.subject
    msg["From"] = formataddr((from_name, from_address))
    msg["To"] = ", ".join(email.to)
    if email.cc:
        msg["Cc"] = ", ".join(email.cc)
    effective_reply_to = email.reply_to or reply_to_default
    if effective_reply_to:
        msg["Reply-To"] = effective_reply_to
    msg["Message-ID"] = make_msgid(domain=from_address.rsplit("@", 1)[-1])
    # Bcc stays off the headers; its addresses are only envelope recipients.
    msg.set_content(email.text)
    if email.html:
        msg.add_alternative(email.html, subtype="html")
    if decoded_attachments is None:
        decoded_attachments, _ = decode_attachments(email.attachments)
    for attachment, content in decoded_attachments:
        maintype, _, subtype = attachment.mime_type.partition("/")
        msg.add_attachment(
            content,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=attachment.file_name,
        )
    return msg


def _deliver(msg: EmailMessage, recipients: list[str], config: SmtpConfig) -> None:
    context = ssl.create_default_context()
    encryption = config.encryption.lower()
    smtp_class = smtplib.SMTP_SSL if encryption == "ssl" else smtplib.SMTP
    kwargs = {"context": context} if encryption == "ssl" else {}
    with smtp_class(config.host, config.port, timeout=30, **kwargs) as smtp:
        if encryption == "tls":
            smtp.starttls(context=context)
        if config.username:
            smtp.login(config.username, config.password or "")
        smtp.send_message(msg, to_addrs=recipients)


def _test_connection(config: SmtpConfig) -> None:
    context = ssl.create_default_context()
    encryption = config.encryption.lower()
    smtp_class = smtplib.SMTP_SSL if encryption == "ssl" else smtplib.SMTP
    kwargs = {"context": context} if encryption == "ssl" else {}
    with smtp_class(config.host, config.port, timeout=20, **kwargs) as smtp:
        if encryption == "tls":
            smtp.starttls(context=context)
        if config.username:
            smtp.login(config.username, config.password or "")
        code, message = smtp.noop()
        if code >= 400:
            raise smtplib.SMTPResponseException(code, message)


async def test_connection(config: SmtpConfig) -> None:
    try:
        await asyncio.to_thread(_test_connection, config)
    except (smtplib.SMTPException, OSError) as exc:
        reason = safe_smtp_error(exc, config.password)
        logger.warning("SMTP test connection to %s:%d failed: %s", config.host, config.port, reason)
        raise MailSendFailedError(reason) from exc


async def deliver(
    email: EmailContent,
    config: SmtpConfig,
    from_name: str,
    from_address: str,
    reply_to_default: Optional[str] = None,
    *,
    decoded_attachments: Optional[list[tuple[EmailAttachment, bytes]]] = None,
) -> str:
    msg = _build_message(
        email,
        from_name,
        from_address,
        reply_to_default,
        decoded_attachments=decoded_attachments,
    )
    recipients = [*email.to, *email.cc, *email.bcc]
    try:
        await asyncio.to_thread(_deliver, msg, recipients, config)
    except (smtplib.SMTPException, OSError) as exc:
        reason = safe_smtp_error(exc, config.password)
        logger.warning("Mail '%s' not sent: %s", email.subject, reason)
        raise MailSendFailedError(reason) from exc
    logger.info("Sent '%s' to %d recipient(s)", email.subject, len(recipients))
    return msg["Message-ID"]


def _env_sender() -> tuple[Optional[str], str, bool]:
    address = settings.mail_from_address or settings.mail_username
    enabled = bool(settings.mail_host and address)
    return address or None, settings.mail_from_name, enabled


async def sender(
    session: Optional[AsyncSession] = None,
    organization_id: Optional[uuid.UUID] = None,
    user_id: Optional[uuid.UUID] = None,
    can_use_any: bool = False,
) -> EmailSender:
    """The address mail goes out from and the usable organization accounts when `organization_id` is given."""
    env_address, env_name, env_enabled = _env_sender()
    if organization_id is None or session is None:
        return EmailSender(address=env_address, name=env_name, enabled=env_enabled)

    active_accounts = (
        await session.execute(
            select(MailAccount)
            .where(MailAccount.organization_id == organization_id, MailAccount.status == "active")
            .order_by(MailAccount.is_default.desc(), MailAccount.name.asc())
        )
    ).scalars().all()

    default_account = next((acc for acc in active_accounts if acc.is_default), None)
    assigned_ids: set[uuid.UUID] = set()
    if user_id is not None and not can_use_any:
        assigned_ids = set(
            (
                await session.execute(
                    select(MailAccountAccess.mail_account_id).where(
                        MailAccountAccess.organization_id == organization_id,
                        MailAccountAccess.user_id == user_id,
                    )
                )
            ).scalars().all()
        )

    usable = (
        active_accounts
        if can_use_any
        else [acc for acc in active_accounts if acc.is_default or acc.id in assigned_ids]
    )
    options = [account_to_option(acc) for acc in usable]
    address = default_account.from_address if default_account else env_address
    name = default_account.from_name if default_account else env_name
    return EmailSender(
        address=address,
        name=name,
        enabled=bool(options) or env_enabled,
        accounts=options,
        default_account_id=default_account.id if default_account else None,
    )


async def _resolve_internal_account(
    session: AsyncSession,
    email: EmailCreate,
) -> Optional[MailAccount]:
    assert email.organization_id is not None
    if email.mail_account_id is not None:
        account = (
            await session.execute(
                select(MailAccount).where(
                    MailAccount.id == email.mail_account_id,
                    MailAccount.organization_id == email.organization_id,
                )
            )
        ).scalars().first()
        if account is None:
            raise MailAccountNotFoundError()
        if account.status != "active":
            raise MailAccountPausedError()
        if not email.can_use_any and not account.is_default:
            assigned = False
            if email.user_id is not None:
                assigned = (
                    await session.execute(
                        select(MailAccountAccess.id).where(
                            MailAccountAccess.mail_account_id == account.id,
                            MailAccountAccess.user_id == email.user_id,
                        )
                    )
                ).scalar_one_or_none() is not None
            if not assigned:
                raise MailAccountNotAssignedError()
        return account

    return (
        await session.execute(
            select(MailAccount).where(
                MailAccount.organization_id == email.organization_id,
                MailAccount.status == "active",
                MailAccount.is_default.is_(True),
            )
        )
    ).scalars().first()


async def send_email(email: EmailCreate, session: Optional[AsyncSession] = None) -> EmailSent:
    if email.organization_id is None:
        if email.mail_account_id is not None or email.user_id is not None or email.can_use_any:
            raise ValidationFailedError(
                [
                    {
                        "field": "organization_id",
                        "code": "required",
                        "message": "organization_id is required when mail_account_id, user_id, or can_use_any is set.",
                    }
                ]
            )
        env_address, env_name, env_enabled = _env_sender()
        if not env_enabled or not env_address:
            raise MailNotConfiguredError()
        message_id = await deliver(email, env_config(), env_name, env_address)
        recipients_count = len([*email.to, *email.cc, *email.bcc])
        return EmailSent(message_id=message_id, from_address=env_address, from_name=env_name, recipients=recipients_count)

    if session is None:
        raise RuntimeError("Database session is required when organization_id is provided")

    account = await _resolve_internal_account(session, email)
    if account is not None:
        if not await public_hosts.resolves_to_public(account.host):
            raise MailHostNotAllowedError()
        config = config_for_account(account)
        from_name, from_address, reply_to_default = account.from_name, account.from_address, account.reply_to
    else:
        env_address, env_name, env_enabled = _env_sender()
        if not env_enabled or not env_address:
            raise MailNotConfiguredError()
        config = env_config()
        from_name, from_address, reply_to_default = env_name, env_address, None

    decoded, attachments_meta = decode_attachments(email.attachments)
    recipients_count = len([*email.to, *email.cc, *email.bcc])
    effective_reply_to = email.reply_to or reply_to_default

    try:
        message_id = await deliver(
            email,
            config,
            from_name,
            from_address,
            reply_to_default,
            decoded_attachments=decoded,
        )
    except MailSendFailedError as exc:
        session.add(
            MailMessage(
                organization_id=email.organization_id,
                mail_account_id=account.id if account else None,
                sent_by_user_id=email.user_id,
                source=email.source,
                from_name=from_name,
                from_address=from_address,
                reply_to=effective_reply_to,
                to_addresses=list(email.to),
                cc_addresses=list(email.cc),
                bcc_addresses=list(email.bcc),
                subject=email.subject,
                body_text=email.text,
                body_html=email.html,
                attachments_meta=attachments_meta,
                message_id=None,
                status="failed",
                error_message=exc.reason[:500],
            )
        )
        await session.commit()
        raise

    session.add(
        MailMessage(
            organization_id=email.organization_id,
            mail_account_id=account.id if account else None,
            sent_by_user_id=email.user_id,
            source=email.source,
            from_name=from_name,
            from_address=from_address,
            reply_to=effective_reply_to,
            to_addresses=list(email.to),
            cc_addresses=list(email.cc),
            bcc_addresses=list(email.bcc),
            subject=email.subject,
            body_text=email.text,
            body_html=email.html,
            attachments_meta=attachments_meta,
            message_id=message_id,
            status="sent",
            error_message=None,
        )
    )
    await session.commit()
    return EmailSent(
        message_id=message_id,
        from_address=from_address,
        from_name=from_name,
        recipients=recipients_count,
        mail_account_id=account.id if account else None,
    )
