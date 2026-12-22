"""channel_type -> sender class. A new channel is one class and one import line at the bottom."""

from typing import Optional

from channels.base import ChannelConfig, ChannelSender

_SENDERS: dict[str, type[ChannelSender]] = {}


def register(cls: type[ChannelSender]) -> type[ChannelSender]:
    if cls.channel_type in _SENDERS:
        raise ValueError(f"Channel '{cls.channel_type}' is registered twice")
    _SENDERS[cls.channel_type] = cls
    return cls


def sender_class(channel_type: str) -> Optional[type[ChannelSender]]:
    return _SENDERS.get(channel_type)


def channel_types() -> list[str]:
    return list(_SENDERS)


def build(channel_type: str, config: Optional[ChannelConfig] = None) -> Optional[ChannelSender]:
    cls = _SENDERS.get(channel_type)
    return cls(config) if cls else None


# Each module registers its sender when imported.
from channels import in_app, mail, messaging, webhook  # noqa: E402,F401
