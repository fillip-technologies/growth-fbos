"""
Encryption of Mail Controller SMTP passwords at rest.

Passwords are encrypted with a Fernet key from `FIELD_ENCRYPTION_KEY`. With no valid key the
service keeps running; saving or using an account password answers 503 instead.
"""

import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from config import settings
from exceptions import EncryptionUnavailableError


@lru_cache
def _fernet_for(key: str) -> Fernet:
    return Fernet(key.encode("ascii"))


def _fernet() -> Fernet:
    if not settings.field_encryption_key:
        raise EncryptionUnavailableError()
    try:
        return _fernet_for(settings.field_encryption_key)
    except (ValueError, UnicodeEncodeError):
        raise EncryptionUnavailableError() from None


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        # Encrypted with another key: treat like a missing key rather than leaking a 500.
        raise EncryptionUnavailableError() from None


def dump_json(value: dict[str, str]) -> str:
    """Encrypts a small dict of strings (a channel's provider credentials)."""
    return encrypt(json.dumps(value, separators=(",", ":")))


def load_json(token: str) -> dict[str, str]:
    try:
        loaded = json.loads(decrypt(token))
    except ValueError:
        raise EncryptionUnavailableError() from None
    return loaded if isinstance(loaded, dict) else {}
