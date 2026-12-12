"""secrets vault

Revision ID: 1c49a176622d
Revises: a3c5e7b9d1f2
Create Date: 2026-12-12 05:55:41.368667+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

import database.types

revision: str = "1c49a176622d"
down_revision: Union[str, None] = "a3c5e7b9d1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {idx["name"] for idx in sa.inspect(op.get_bind()).get_indexes(table)}


def _uniques(table: str) -> set[str]:
    return {uq["name"] for uq in sa.inspect(op.get_bind()).get_unique_constraints(table) if uq.get("name")}


def upgrade() -> None:
    tables = _tables()

    if "credentials" in tables:
        cols = _columns("credentials")
        indexes = _indexes("credentials")
        with op.batch_alter_table("credentials") as batch:
            if "scope" not in cols:
                batch.add_column(sa.Column("scope", sa.String(length=20), nullable=False, server_default="company"))
            if "client_id" not in cols:
                batch.add_column(sa.Column("client_id", UUID, nullable=True))
            if "work_unit_id" not in cols:
                batch.add_column(sa.Column("work_unit_id", UUID, nullable=True))
            if "username" not in cols:
                batch.add_column(sa.Column("username", sa.String(length=255), nullable=True))
            if "url" not in cols:
                batch.add_column(sa.Column("url", sa.String(length=500), nullable=True))
            if "description" not in cols:
                batch.add_column(sa.Column("description", sa.String(length=500), nullable=True))
            if "current_version" not in cols:
                batch.add_column(sa.Column("current_version", sa.Integer(), nullable=True))
            if "created_by" not in cols:
                batch.add_column(sa.Column("created_by", UUID, nullable=True))
            if "updated_by" not in cols:
                batch.add_column(sa.Column("updated_by", UUID, nullable=True))
            if "created_at" not in cols:
                batch.add_column(
                    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
                )
            if "updated_at" not in cols:
                batch.add_column(
                    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
                )
            if "archived_at" not in cols:
                batch.add_column(sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
            batch.alter_column("secret_ref", existing_type=sa.String(length=255), nullable=True)
            if "ix_credentials_scope" not in indexes:
                batch.create_index("ix_credentials_scope", ["scope"], unique=False)
            if "ix_credentials_client_id" not in indexes:
                batch.create_index("ix_credentials_client_id", ["client_id"], unique=False)
            if "ix_credentials_work_unit_id" not in indexes:
                batch.create_index("ix_credentials_work_unit_id", ["work_unit_id"], unique=False)

    if "credential_grants" in tables:
        cols = _columns("credential_grants")
        uniques = _uniques("credential_grants")
        with op.batch_alter_table("credential_grants") as batch:
            if "created_at" not in cols:
                batch.add_column(
                    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
                )
            if "uq_credential_grants_cred_principal" not in uniques:
                batch.create_unique_constraint(
                    "uq_credential_grants_cred_principal",
                    ["credential_id", "principal_type", "principal_id"],
                )

    if "credential_versions" not in tables:
        op.create_table(
            "credential_versions",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("credential_id", UUID, nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("ciphertext", sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"), nullable=False),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["credential_id"], ["credentials.id"], ondelete="CASCADE"),
            sa.UniqueConstraint("credential_id", "version", name="uq_credential_versions_cred_ver"),
        )
        op.create_index(
            "ix_credential_versions_credential_id", "credential_versions", ["credential_id"], unique=False
        )

    if "vault_keys" not in tables:
        op.create_table(
            "vault_keys",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("wrapped_key", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_vault_keys_organization_id", "vault_keys", ["organization_id"], unique=True)

    if "credential_access_events" not in tables:
        op.create_table(
            "credential_access_events",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("credential_id", UUID, nullable=False),
            sa.Column("user_id", UUID, nullable=False),
            sa.Column("action", sa.String(length=40), nullable=False),
            sa.Column("version", sa.Integer(), nullable=True),
            sa.Column("reason", sa.String(length=500), nullable=True),
            sa.Column("detail", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["credential_id"], ["credentials.id"], ondelete="CASCADE"),
        )
        op.create_index(
            "ix_credential_access_events_organization_id",
            "credential_access_events",
            ["organization_id"],
            unique=False,
        )
        op.create_index(
            "ix_credential_access_events_credential_id",
            "credential_access_events",
            ["credential_id"],
            unique=False,
        )
        op.create_index(
            "ix_credential_access_events_user_id",
            "credential_access_events",
            ["user_id"],
            unique=False,
        )
        op.create_index(
            "ix_credential_access_events_created_at",
            "credential_access_events",
            ["created_at"],
            unique=False,
        )


def downgrade() -> None:
    tables = _tables()

    if "credential_access_events" in tables:
        op.drop_index("ix_credential_access_events_created_at", table_name="credential_access_events")
        op.drop_index("ix_credential_access_events_user_id", table_name="credential_access_events")
        op.drop_index("ix_credential_access_events_credential_id", table_name="credential_access_events")
        op.drop_index("ix_credential_access_events_organization_id", table_name="credential_access_events")
        op.drop_table("credential_access_events")

    if "vault_keys" in tables:
        op.drop_index("ix_vault_keys_organization_id", table_name="vault_keys")
        op.drop_table("vault_keys")

    if "credential_versions" in tables:
        op.drop_index("ix_credential_versions_credential_id", table_name="credential_versions")
        op.drop_table("credential_versions")

    if "credential_grants" in tables:
        cols = _columns("credential_grants")
        uniques = _uniques("credential_grants")
        with op.batch_alter_table("credential_grants") as batch:
            if "uq_credential_grants_cred_principal" in uniques:
                batch.drop_constraint("uq_credential_grants_cred_principal", type_="unique")
            if "created_at" in cols:
                batch.drop_column("created_at")

    if "credentials" in tables:
        op.get_bind().execute(sa.text("UPDATE credentials SET secret_ref = '' WHERE secret_ref IS NULL"))
        cols = _columns("credentials")
        indexes = _indexes("credentials")
        with op.batch_alter_table("credentials") as batch:
            for idx_name in (
                "ix_credentials_work_unit_id",
                "ix_credentials_client_id",
                "ix_credentials_scope",
            ):
                if idx_name in indexes:
                    batch.drop_index(idx_name)
            batch.alter_column("secret_ref", existing_type=sa.String(length=255), nullable=False)
            for col_name in (
                "archived_at",
                "updated_at",
                "created_at",
                "updated_by",
                "created_by",
                "current_version",
                "description",
                "url",
                "username",
                "work_unit_id",
                "client_id",
                "scope",
            ):
                if col_name in cols:
                    batch.drop_column(col_name)
