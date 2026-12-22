"""Hiding a customer's contact details in anything an admin screen shows."""

from typing import Optional


def mask_email(email: str) -> str:
    """asha@example.com -> a***@e***.com"""
    local, _, domain = email.partition("@")
    if not local or not domain:
        return mask_phone(email)
    name, dot, tld = domain.rpartition(".")
    shown_domain = f"{name[:1]}***{dot}{tld}" if name else f"***{dot}{tld}"
    return f"{local[:1]}***@{shown_domain}"


def mask_phone(phone: str) -> str:
    """+919800000001 -> +91********01 (the first three characters and the last two stay)."""
    if len(phone) <= 5:
        return "*" * len(phone)
    return f"{phone[:3]}{'*' * (len(phone) - 5)}{phone[-2:]}"


def mask_address(address: str) -> str:
    return mask_email(address) if "@" in address else mask_phone(address)


def mask_in_text(text: Optional[str], address: str) -> Optional[str]:
    """A provider's error often repeats the address it refused: hide it there too."""
    if not text or not address:
        return text
    return text.replace(address, mask_address(address))
