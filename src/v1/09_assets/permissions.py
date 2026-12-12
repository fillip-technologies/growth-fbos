"""
Assets service permission codes, matching identity's catalog naming (`assets.<entity>.<action>`).
"""

ASSET_READ = "assets.asset.read"
ASSET_WRITE = "assets.asset.write"
ASSET_ASSIGN = "assets.asset.assign"
ASSET_MAINTENANCE = "assets.asset.maintain"
ASSET_DISPOSE = "assets.asset.dispose"

SETUP_MANAGE = "assets.setup.manage"

CREDENTIAL_REVEAL = "assets.credential.reveal"

VAULT_READ = "assets.vault.read"
VAULT_WRITE = "assets.vault.write"
VAULT_MANAGE = "assets.vault.manage"

INFRA_READ = "assets.infra.read"
INFRA_REQUEST = "assets.infra.request"
INFRA_WRITE = "assets.infra.write"

# The business summary (CEO Command Center): company-wide software and asset costs, totals only.
SUMMARY_READ = "assets.summary.read"
