from typing import Optional

from channels.base import ChannelSender, OutboundDelivery, Recipient, Rendered, SendResult
from channels.registry import register


@register
class InAppSender(ChannelSender):
    """The inbox item is the message and is written when the event arrives, so there is nothing to send."""

    channel_type = "in_app"
    label = "In-app"
    built_in = True

    def address_for(self, recipient: Recipient) -> Optional[str]:
        return None  # addressed by user id, not an address

    async def send(self, delivery: OutboundDelivery, rendered: Rendered) -> SendResult:
        return SendResult(ok=True)
