from typing import Optional
import uuid

from channels.base import ChannelSender, OutboundDelivery, Recipient, Rendered, SendResult
from channels.registry import register
import services.webhook_service as webhook_service


@register
class WebhookSender(ChannelSender):
    """
    A signed JSON POST to the URL the organization gave (the channel's sender identity). One post per
    delivery: an event for three people posts three times, each naming its recipient.
    """

    channel_type = "webhook"
    label = "Webhook"
    providers = {"signed_post": ("secret",)}
    sender_identity_label = "Webhook URL"
    bad_address_reason = "bad webhook url"

    def address_for(self, recipient: Recipient) -> Optional[str]:
        return self.config.sender_identity or None

    async def send(self, delivery: OutboundDelivery, rendered: Rendered) -> SendResult:
        secret = self.config.credentials.get("secret")
        if not secret:
            return SendResult(ok=False, error="The webhook has no signing secret")
        target = webhook_service.WebhookTarget(
            id=self.config.channel_id or uuid.uuid4(),
            organization_id=delivery.organization_id,
            url=delivery.address,
            secret=secret,
        )
        payload = {
            "notification_id": str(delivery.notification_id),
            "title": delivery.title,
            "body": delivery.body,
            "action_url": delivery.action_url,
            "recipient": {"type": delivery.recipient_type, "user_id": str(delivery.user_id) if delivery.user_id else None},
            "data": dict(delivery.data),
        }
        result = await webhook_service._send_to_subscription(target, delivery.event_type, payload)
        if result.delivered:
            return SendResult(ok=True, provider_message_id=str(result.delivery_id), response={"status": result.status_code})
        busy = result.status_code is None or result.status_code == 429 or result.status_code >= 500
        return SendResult(
            ok=False, error=result.error or "The webhook was not accepted", retryable=busy,
            response={"status": result.status_code},
        )
