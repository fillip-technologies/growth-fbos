"""SSRF host safety checks shared by webhooks and Mail Controller SMTP hosts."""

import asyncio
import ipaddress
import socket
from typing import Optional

_BLOCKED_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"}


def ip_literal(host: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def looks_public(host: str) -> bool:
    """
    What can be told without a lookup: an address must be a public one, and a name must have a dot
    (a bare name like `identity` is another service on the internal network).
    """
    if not host or host in _BLOCKED_HOSTS or host.endswith(".localhost") or host.endswith(".internal"):
        return False
    ip = ip_literal(host)
    if ip is not None:
        return ip.is_global
    return "." in host.strip(".")


async def resolves_to_public(host: str) -> bool:
    """Every address the name points to right now is a public one (checked again at each send)."""
    if not looks_public(host):
        return False
    if ip_literal(host) is not None:
        return True
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all((ip_literal(a) or ipaddress.ip_address("0.0.0.0")).is_global for a in addresses)
