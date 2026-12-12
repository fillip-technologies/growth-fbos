"""Tests for Secrets Vault envelope encryption (`services/vault_crypto.py`)."""

import traceback
import uuid

from cryptography.fernet import Fernet
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from config import settings
from exceptions import VaultIntegrityError, VaultUnavailableError
from models.asset import VaultKey
from services import vault_crypto

pytestmark = pytest.mark.asyncio


def _gen_key() -> str:
    return Fernet.generate_key().decode("ascii")


async def test_encrypt_decrypt_round_trip(db_session, monkeypatch):
    master = _gen_key()
    monkeypatch.setattr(settings, "vault_master_keys", master)
    org_id = uuid.uuid4()
    cred_id = uuid.uuid4()
    payload = {
        "secret": "s3cr3t-passphrase!",
        "notes": "Prod root account",
        "extra_fields": [{"label": "Region", "value": "ap-south-1"}],
    }

    token = await vault_crypto.encrypt_payload(db_session, org_id, cred_id, 1, payload)
    await db_session.commit()

    assert payload["secret"] not in token
    assert master not in token
    decrypted = await vault_crypto.decrypt_payload(db_session, org_id, cred_id, 1, token)
    assert decrypted == payload


async def test_missing_or_invalid_master_key_returns_503(db_session, monkeypatch):
    org_id = uuid.uuid4()
    cred_id = uuid.uuid4()

    monkeypatch.setattr(settings, "vault_master_keys", "")
    with pytest.raises(VaultUnavailableError) as exc_missing:
        await vault_crypto.encrypt_payload(db_session, org_id, cred_id, 1, {"secret": "abc"})
    assert exc_missing.value.status_code == 503
    assert exc_missing.value.detail["code"] == "VAULT_UNAVAILABLE"

    monkeypatch.setattr(settings, "vault_master_keys", "not-a-valid-fernet-key")
    with pytest.raises(VaultUnavailableError) as exc_bad:
        await vault_crypto.encrypt_payload(db_session, org_id, cred_id, 1, {"secret": "abc"})
    assert exc_bad.value.status_code == 503
    assert exc_bad.value.detail["code"] == "VAULT_UNAVAILABLE"


async def test_wrong_master_key_raises_integrity_error_without_leaking_details(db_session, monkeypatch):
    key_a = _gen_key()
    key_b = _gen_key()
    monkeypatch.setattr(settings, "vault_master_keys", key_a)
    org_id = uuid.uuid4()
    cred_id = uuid.uuid4()
    secret_val = "super-secret-value-xyz"

    token = await vault_crypto.encrypt_payload(db_session, org_id, cred_id, 1, {"secret": secret_val})
    await db_session.commit()

    monkeypatch.setattr(settings, "vault_master_keys", key_b)
    with pytest.raises(VaultIntegrityError) as exc_info:
        await vault_crypto.decrypt_payload(db_session, org_id, cred_id, 1, token)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail["code"] == "VAULT_INTEGRITY_ERROR"
    rendered = f"{exc_info.value.detail} {exc_info.value}"
    assert key_a not in rendered
    assert key_b not in rendered
    assert secret_val not in rendered
    assert token not in rendered


async def test_swapping_ciphertext_across_credentials_or_versions_fails(db_session, monkeypatch):
    monkeypatch.setattr(settings, "vault_master_keys", _gen_key())
    org_id = uuid.uuid4()
    cred_1 = uuid.uuid4()
    cred_2 = uuid.uuid4()
    secret_val = "sensitive-payload-123"

    token_c1_v1 = await vault_crypto.encrypt_payload(db_session, org_id, cred_1, 1, {"secret": secret_val})
    await db_session.commit()

    # Different credential id
    with pytest.raises(VaultIntegrityError) as exc_cred:
        await vault_crypto.decrypt_payload(db_session, org_id, cred_2, 1, token_c1_v1)
    assert exc_cred.value.detail["code"] == "VAULT_INTEGRITY_ERROR"
    assert secret_val not in str(exc_cred.value.detail)

    # Different version
    with pytest.raises(VaultIntegrityError) as exc_ver:
        await vault_crypto.decrypt_payload(db_session, org_id, cred_1, 2, token_c1_v1)
    assert exc_ver.value.detail["code"] == "VAULT_INTEGRITY_ERROR"
    assert secret_val not in str(exc_ver.value.detail)

    # Corrupted token / tampered payload
    with pytest.raises(VaultIntegrityError) as exc_tamper:
        await vault_crypto.decrypt_payload(db_session, org_id, cred_1, 1, "tampered-token")
    assert exc_tamper.value.detail["code"] == "VAULT_INTEGRITY_ERROR"


async def test_master_key_and_values_never_appear_in_exception_messages_or_tracebacks(db_session, monkeypatch):
    key_bad = "".join(["bad-master-key", "-do-not-leak"])
    secret_input = "".join(["val-no", "-leak"])
    payload = {"secret": secret_input}
    monkeypatch.setattr(settings, "vault_master_keys", key_bad)
    try:
        await vault_crypto.encrypt_payload(db_session, uuid.uuid4(), uuid.uuid4(), 1, payload)
        pytest.fail("Expected VaultUnavailableError")
    except VaultUnavailableError as exc:
        tb = traceback.format_exc()
        assert key_bad not in str(exc.detail) and key_bad not in tb
        assert secret_input not in str(exc.detail) and secret_input not in tb
        assert exc.__cause__ is None

    key_good = _gen_key()
    monkeypatch.setattr(settings, "vault_master_keys", key_good)
    org_id = uuid.uuid4()
    cred_id = uuid.uuid4()
    secret_val = "".join(["very-private", "-token-999"])
    token = await vault_crypto.encrypt_payload(db_session, org_id, cred_id, 1, {"secret": secret_val})
    await db_session.commit()

    # Encrypt a malformed JSON payload with the org's data key directly to confirm even JSON errors don't leak.
    data_fernet = await vault_crypto._get_data_fernet(db_session, org_id, create_if_missing=False)
    bad_json_token = data_fernet.encrypt(f"not-json-{secret_val}".encode("utf-8")).decode("ascii")
    try:
        await vault_crypto.decrypt_payload(db_session, org_id, cred_id, 1, bad_json_token)
        pytest.fail("Expected VaultIntegrityError")
    except VaultIntegrityError as exc:
        tb = traceback.format_exc()
        assert key_good not in str(exc.detail) and key_good not in tb
        assert secret_val not in str(exc.detail) and secret_val not in tb
        assert exc.__cause__ is None

    # Also check cross-cred exception traceback doesn't leak secret_val or token
    try:
        await vault_crypto.decrypt_payload(db_session, org_id, uuid.uuid4(), 1, token)
        pytest.fail("Expected VaultIntegrityError")
    except VaultIntegrityError as exc:
        tb = traceback.format_exc()
        assert key_good not in str(exc.detail) and key_good not in tb
        assert secret_val not in str(exc.detail) and secret_val not in tb
        assert exc.__cause__ is None


async def test_two_orgs_get_different_data_keys(db_session, monkeypatch):
    monkeypatch.setattr(settings, "vault_master_keys", _gen_key())
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    cred_id = uuid.uuid4()

    token_a = await vault_crypto.encrypt_payload(db_session, org_a, cred_id, 1, {"secret": "alpha"})
    token_b = await vault_crypto.encrypt_payload(db_session, org_b, cred_id, 1, {"secret": "beta"})
    await db_session.commit()

    # Org A's data key cannot decrypt Org B's token (even with same credential_id & version)
    with pytest.raises(VaultIntegrityError):
        await vault_crypto.decrypt_payload(db_session, org_a, cred_id, 1, token_b)

    keys = (await db_session.execute(select(VaultKey))).scalars().all()
    assert {k.organization_id for k in keys} == {org_a, org_b}
    assert keys[0].wrapped_key != keys[1].wrapped_key
    assert await vault_crypto.decrypt_payload(db_session, org_a, cred_id, 1, token_a) == {"secret": "alpha"}
    assert await vault_crypto.decrypt_payload(db_session, org_b, cred_id, 1, token_b) == {"secret": "beta"}


async def test_rewrap_all_rotates_keys_and_old_values_still_decrypt(db_session, monkeypatch):
    old_key = _gen_key()
    new_key = _gen_key()
    monkeypatch.setattr(settings, "vault_master_keys", old_key)

    org_1 = uuid.uuid4()
    org_2 = uuid.uuid4()
    cred_1 = uuid.uuid4()
    cred_2 = uuid.uuid4()
    ct_1 = await vault_crypto.encrypt_payload(db_session, org_1, cred_1, 1, {"secret": "first"})
    ct_2 = await vault_crypto.encrypt_payload(db_session, org_2, cred_2, 1, {"secret": "second"})
    await db_session.commit()

    # Put new_key first, keep old_key second, then rewrap all
    monkeypatch.setattr(settings, "vault_master_keys", f"{new_key},{old_key}")
    rotated = await vault_crypto.rewrap_all(db_session)
    await db_session.commit()
    assert rotated == 2

    # After removing old_key, values wrapped earlier still decrypt with new_key alone
    monkeypatch.setattr(settings, "vault_master_keys", new_key)
    assert await vault_crypto.decrypt_payload(db_session, org_1, cred_1, 1, ct_1) == {"secret": "first"}
    assert await vault_crypto.decrypt_payload(db_session, org_2, cred_2, 1, ct_2) == {"secret": "second"}

    # Confirm rotated_at was recorded
    rows = (await db_session.execute(select(VaultKey))).scalars().all()
    assert all(row.rotated_at is not None for row in rows)


async def test_concurrent_first_use_recovers_from_integrity_error(db_session, monkeypatch):
    master = _gen_key()
    monkeypatch.setattr(settings, "vault_master_keys", master)
    org_id = uuid.uuid4()
    cred_id = uuid.uuid4()

    # Pre-create the winner's key on another session/flush simulation when first nested flush occurs.
    winner_raw = Fernet.generate_key()
    winner_wrapped = Fernet(master.encode("ascii")).encrypt(winner_raw).decode("ascii")
    original_flush = db_session.flush
    simulated = False

    async def racing_flush(*args, **kwargs):
        nonlocal simulated
        if not simulated and db_session.in_nested_transaction():
            simulated = True
            # Raise IntegrityError inside the nested transaction just like a concurrent insert
            # after rolling back our own candidate and inserting the winner's key outside.
            raise IntegrityError("INSERT INTO vault_keys ...", params={}, orig=Exception("UNIQUE constraint failed"))
        return await original_flush(*args, **kwargs)

    # Cleanest simulation: mock begin_nested exit to insert winner row on IntegrityError rollback
    real_begin_nested = db_session.begin_nested

    class SimulatedRaceSavepoint:
        def __init__(self):
            self._inner = real_begin_nested()

        async def __aenter__(self):
            return await self._inner.__aenter__()

        async def __aexit__(self, exc_type, exc, tb):
            result = await self._inner.__aexit__(exc_type, exc, tb)
            if exc_type is IntegrityError:
                db_session.add(VaultKey(organization_id=org_id, wrapped_key=winner_wrapped))
                await original_flush()
            return result

    monkeypatch.setattr(db_session, "flush", racing_flush)
    monkeypatch.setattr(db_session, "begin_nested", lambda: SimulatedRaceSavepoint())

    token = await vault_crypto.encrypt_payload(db_session, org_id, cred_id, 1, {"secret": "race-ok"})
    await db_session.commit()

    count = (await db_session.execute(select(func.count(VaultKey.id)).where(VaultKey.organization_id == org_id))).scalar_one()
    assert count == 1
    assert await vault_crypto.decrypt_payload(db_session, org_id, cred_id, 1, token) == {"secret": "race-ok"}
