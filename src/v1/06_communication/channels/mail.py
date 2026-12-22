import logging
import re
from dataclasses import dataclass
from typing import Optional

from pydantic import ValidationError

from channels.base import ChannelSender, OutboundDelivery, Recipient, Rendered, SendResult
from channels.registry import register
from exceptions import MailSendFailedError
from schemas.emails import EMAIL_PATTERN, EmailContent
import services.mail_service as mail_service
import services.public_hosts as public_hosts

logger = logging.getLogger("communication.channels.email")


@dataclass(frozen=True)
class SmtpAccount:
    """The organization's sending account, read before the network call (the worker passes it as `extra`)."""

    smtp: mail_service.SmtpConfig
    from_name: str
    from_address: str
    reply_to: Optional[str] = None
    # An organization's own mail account is checked to be a public host (it is typed in by the
    # organization). The server's own SMTP settings are set by whoever runs FBOS: trusted, unchecked.
    check_host: bool = True


@register
class EmailSender(ChannelSender):
    """Email through the organization's default mail account (Mail Controller), or the server's own SMTP settings."""

    channel_type = "email"
    label = "Email"
    built_in = True
    sender_identity_label = "Sent from the organization's default mail account"
    bad_address_reason = "bad email address"

    def address_for(self, recipient: Recipient) -> Optional[str]:
        return recipient.email or None

    def normalize_address(self, address: str) -> Optional[str]:
        cleaned = address.strip()
        return cleaned if EMAIL_PATTERN.match(cleaned) else None

    async def send(self, delivery: OutboundDelivery, rendered: Rendered) -> SendResult:
        account = self.config.extra
        if not isinstance(account, SmtpAccount):
            return SendResult(ok=False, error="No email account is set up")
        if account.check_host and not await public_hosts.resolves_to_public(account.smtp.host):
            return SendResult(ok=False, error="The mail server is not a public address")
        try:
            content = EmailContent(
                to=[delivery.address], subject=rendered.subject or delivery.title, text=rendered.text or delivery.title,
                html=rendered.html,
            )
        except ValidationError:
            return SendResult(ok=False, error=self.bad_address_reason)
        try:
            message_id = await mail_service.deliver(
                content, account.smtp, account.from_name, account.from_address, account.reply_to
            )
        except MailSendFailedError as exc:
            return SendResult(ok=False, error=_clean(str(exc)), retryable=True)
        return SendResult(ok=True, provider_message_id=message_id)


def _clean(error: str) -> str:
    return re.sub(r"\s+", " ", error)[:300]
