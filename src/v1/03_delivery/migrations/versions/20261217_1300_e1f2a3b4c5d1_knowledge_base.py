"""Add knowledge base tables (kb_categories, kb_articles, revisions, feedback, ticket_links).

Revision ID: e1f2a3b4c5d1
Revises: d0e1f2a3b4c0
Create Date: 2026-12-17 13:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "e1f2a3b4c5d1"
down_revision: Union[str, None] = "d0e1f2a3b4c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _indexes(table: str) -> set[str]:
    return {idx["name"] for idx in _insp().get_indexes(table)}


def upgrade() -> None:
    tables = _tables()

    if "kb_categories" not in tables:
        op.create_table(
            "kb_categories",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("description", sa.String(500), nullable=True),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "name", name="uq_kb_categories_org_name"),
        )
    idx_cat = _indexes("kb_categories")
    if "ix_kb_categories_organization_id" not in idx_cat:
        op.create_index("ix_kb_categories_organization_id", "kb_categories", ["organization_id"])

    if "kb_articles" not in tables:
        op.create_table(
            "kb_articles",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("number", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("summary", sa.String(500), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("category_id", UUID, sa.ForeignKey("kb_categories.id", ondelete="SET NULL"), nullable=True),
            sa.Column("audience", sa.String(20), nullable=False, server_default="internal"),
            sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
            sa.Column("tags", sa.JSON(), nullable=False),
            sa.Column("ticket_categories", sa.JSON(), nullable=False),
            sa.Column("sop_code", sa.String(100), nullable=True),
            sa.Column("owner_user_id", UUID, nullable=False),
            sa.Column("unit_id", UUID, nullable=True),
            sa.Column("review_by", sa.Date(), nullable=True),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("published_by", UUID, nullable=True),
            sa.Column("helpful_yes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("helpful_no", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_by", UUID, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.UniqueConstraint("organization_id", "number", name="uq_kb_articles_org_number"),
        )
    idx_art = _indexes("kb_articles")
    for name, cols in (
        ("ix_kb_articles_organization_id", ["organization_id"]),
        ("ix_kb_articles_number", ["number"]),
        ("ix_kb_articles_category_id", ["category_id"]),
        ("ix_kb_articles_audience", ["audience"]),
        ("ix_kb_articles_status", ["status"]),
        ("ix_kb_articles_owner_user_id", ["owner_user_id"]),
        ("ix_kb_articles_unit_id", ["unit_id"]),
        ("ix_kb_articles_created_by", ["created_by"]),
    ):
        if name not in idx_art:
            op.create_index(name, "kb_articles", cols)

    if "kb_article_revisions" not in tables:
        op.create_table(
            "kb_article_revisions",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("article_id", UUID, sa.ForeignKey("kb_articles.id", ondelete="CASCADE"), nullable=False),
            sa.Column("revision_no", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("summary", sa.String(500), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("edited_by", UUID, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("article_id", "revision_no", name="uq_kb_article_revisions_num"),
        )
    idx_rev = _indexes("kb_article_revisions")
    if "ix_kb_article_revisions_article_id" not in idx_rev:
        op.create_index("ix_kb_article_revisions_article_id", "kb_article_revisions", ["article_id"])

    if "kb_article_feedback" not in tables:
        op.create_table(
            "kb_article_feedback",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("article_id", UUID, sa.ForeignKey("kb_articles.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", UUID, nullable=False),
            sa.Column("helpful", sa.Boolean(), nullable=False),
            sa.Column("comment", sa.String(1000), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("article_id", "user_id", name="uq_kb_article_feedback_user"),
        )
    idx_fb = _indexes("kb_article_feedback")
    for name, cols in (
        ("ix_kb_article_feedback_article_id", ["article_id"]),
        ("ix_kb_article_feedback_user_id", ["user_id"]),
    ):
        if name not in idx_fb:
            op.create_index(name, "kb_article_feedback", cols)

    if "kb_ticket_links" not in tables:
        op.create_table(
            "kb_ticket_links",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("ticket_id", UUID, sa.ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False),
            sa.Column("article_id", UUID, sa.ForeignKey("kb_articles.id", ondelete="CASCADE"), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False, server_default="used"),
            sa.Column("linked_by", UUID, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("ticket_id", "article_id", name="uq_kb_ticket_links_pair"),
        )
    idx_tl = _indexes("kb_ticket_links")
    for name, cols in (
        ("ix_kb_ticket_links_ticket_id", ["ticket_id"]),
        ("ix_kb_ticket_links_article_id", ["article_id"]),
    ):
        if name not in idx_tl:
            op.create_index(name, "kb_ticket_links", cols)


def downgrade() -> None:
    tables = _tables()
    for name in (
        "kb_ticket_links",
        "kb_article_feedback",
        "kb_article_revisions",
        "kb_articles",
        "kb_categories",
    ):
        if name in tables:
            op.drop_table(name)
