"""
One-off master-key rotation for the Secrets Vault.

Put the new primary Fernet key first in `VAULT_MASTER_KEYS` followed by the older key(s),
run this script to re-wrap every organization's data key with the new primary key, and
only then remove the old key(s) from `VAULT_MASTER_KEYS`:

    python rotate_vault_keys.py              # rewrap all organization vault keys
    python rotate_vault_keys.py --dry-run    # verify all keys decrypt without writing
"""

import argparse
import asyncio

from database.session import AsyncSessionLocal, dispose_engine
from services.vault_crypto import rewrap_all


async def main(dry_run: bool) -> None:
    async with AsyncSessionLocal() as session:
        count = await rewrap_all(session)
        if dry_run:
            await session.rollback()
            print(f"Verified {count} organization vault key(s) (dry run; no changes saved)")
        else:
            await session.commit()
            print(f"Rewrapped {count} organization vault key(s)")
    await dispose_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="verify decryption and rotation without committing")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.dry_run))
