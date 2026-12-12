"""
Envelope encryption for the Secrets Vault.

Each organization has one Fernet data key stored in `vault_keys.wrapped_key`, encrypted with
a `MultiFernet` built from `VAULT_MASTER_KEYS` (first key is primary; trailing keys remain valid
for decryption during rotation). Secret payloads bind `(credential_id, version)` inside the
authenticated ciphertext so database rows cannot be swapped across secrets or versions.
"""

from datetime import datetime, timezone
import hashlib
import json
from typing import Any
import uuid

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import event as sa_event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from config import settings
from exceptions import VaultIntegrityError, VaultUnavailableError
from models.asset import VaultKey

_DATA_KEYS_CACHE_KEY = "_vault_data_keys"


def _clear_session_cache(sync_session: Session, transaction: Any) -> None:
    if transaction.parent is None:
        sync_session.info.pop(_DATA_KEYS_CACHE_KEY, None)


if not sa_event.contains(Session, "after_transaction_end", _clear_session_cache):
    sa_event.listen(Session, "after_transaction_end", _clear_session_cache)


def _session_cache(session: AsyncSession) -> dict[tuple[uuid.UUID, bytes], Fernet]:
    sync = getattr(session, "sync_session", session)
    return sync.info.setdefault(_DATA_KEYS_CACHE_KEY, {})


def _master_fernet() -> tuple[MultiFernet, bytes]:
    raw_keys = [part.strip() for part in settings.vault_master_keys.split(",") if part.strip()]
    if not raw_keys:
        raise VaultUnavailableError()
    fernets: list[Fernet] = []
    for key in raw_keys:
        try:
            fernets.append(Fernet(key.encode("ascii")))
        except (ValueError, UnicodeEncodeError):
            raise VaultUnavailableError() from None
    digest = hashlib.sha256(",".join(raw_keys).encode("ascii")).digest()
    return MultiFernet(fernets), digest


async def _get_data_fernet(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    create_if_missing: bool,
) -> Fernet:
    master, digest = _master_fernet()
    cache = _session_cache(session)
    cache_key = (org_id, digest)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    row = (
        await session.execute(select(VaultKey).where(VaultKey.organization_id == org_id))
    ).scalar_one_or_none()
    if row is None:
        if not create_if_missing:
            raise VaultIntegrityError()
        raw_data_key = Fernet.generate_key()
        wrapped = master.encrypt(raw_data_key).decode("ascii")
        new_row = VaultKey(organization_id=org_id, wrapped_key=wrapped)
        try:
            async with session.begin_nested():
                session.add(new_row)
                await session.flush()
            row = new_row
        except IntegrityError:
            row = (
                await session.execute(
                    select(VaultKey).where(VaultKey.organization_id == org_id).with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                raise VaultUnavailableError() from None

    try:
        raw_data_key = master.decrypt(row.wrapped_key.encode("ascii"))
    except (InvalidToken, UnicodeEncodeError):
        # Wrong or rotated-out master key in VAULT_MASTER_KEYS is a configuration issue (503).
        raise VaultUnavailableError() from None
    try:
        data_fernet = Fernet(raw_data_key)
    except ValueError:
        raise VaultIntegrityError() from None

    cache[cache_key] = data_fernet
    return data_fernet


async def encrypt_payload(
    session: AsyncSession,
    org_id: uuid.UUID,
    credential_id: uuid.UUID,
    version: int,
    payload: dict[str, Any],
) -> str:
    data_fernet = await _get_data_fernet(session, org_id, create_if_missing=True)
    envelope = json.dumps(
        {"cid": str(credential_id), "v": version, "data": payload},
        separators=(",", ":"),
    )
    return data_fernet.encrypt(envelope.encode("utf-8")).decode("ascii")


async def decrypt_payload(
    session: AsyncSession,
    org_id: uuid.UUID,
    credential_id: uuid.UUID,
    version: int,
    token: str,
) -> dict[str, Any]:
    data_fernet = await _get_data_fernet(session, org_id, create_if_missing=False)
    try:
        plaintext = data_fernet.decrypt(token.encode("ascii")).decode("utf-8")
        envelope = json.loads(plaintext)
    except (InvalidToken, ValueError, UnicodeDecodeError, UnicodeEncodeError):
        raise VaultIntegrityError() from None

    if (
        not isinstance(envelope, dict)
        or envelope.get("cid") != str(credential_id)
        or type(envelope.get("v")) is not int
        or envelope.get("v") != version
        or not isinstance(envelope.get("data"), dict)
    ):
        raise VaultIntegrityError()
    return envelope["data"]


async def rewrap_all(session: AsyncSession) -> int:
    """Re-encrypt every organization's wrapped data key using the primary master key."""
    master, _ = _master_fernet()
    rows = (await session.execute(select(VaultKey).order_by(VaultKey.created_at, VaultKey.id))).scalars().all()
    now = datetime.now(timezone.utc)
    count = 0
    for row in rows:
        try:
            rotated = master.rotate(row.wrapped_key.encode("ascii")).decode("ascii")
        except (InvalidToken, UnicodeEncodeError):
            raise VaultUnavailableError() from None
        row.wrapped_key = rotated
        row.rotated_at = now
        count += 1
    await session.flush()
    _session_cache(session).clear()
    return count
