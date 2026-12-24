"""
Encryption of the companies' prospecting keys at rest.

A key is encrypted with a Fernet key from `FIELD_ENCRYPTION_KEY`, together with the organization and
provider it belongs to; both are checked when it is read back, so a row copied to another company (or
another provider) is not usable. Nothing here ever puts a key, or the text it was made from, in an error.
"""

from functools import lru_cache
import json
from typing import Optional
import uuid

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


def encrypt_key(org_id: uuid.UUID, provider: str, key: str) -> str:
    """The key sealed together with the organization and provider it is for."""
    payload = json.dumps({"o": str(org_id), "p": provider, "k": key}, separators=(",", ":"))
    return _fernet().encrypt(payload.encode("utf-8")).decode("ascii")


def decrypt_key(org_id: uuid.UUID, provider: str, token: str) -> Optional[str]:
    """
    The key, or None when it cannot be used: encrypted with another server key, damaged, or made for another
    organization or provider. Raises EncryptionUnavailableError only when this server has no valid server key.
    """
    fernet = _fernet()
    try:
        loaded = json.loads(fernet.decrypt(token.encode("ascii")).decode("utf-8"))
    except (InvalidToken, ValueError, UnicodeError):
        return None
    if (
        not isinstance(loaded, dict) or loaded.get("o") != str(org_id) or loaded.get("p") != provider
        or not isinstance(loaded.get("k"), str) or not loaded["k"]
    ):
        return None
    return loaded["k"]
