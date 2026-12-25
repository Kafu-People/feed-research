"""What the briefs have already told the reader.

Every brief used to start from nothing, so the same event came back for weeks:
Mindrift pausing sign-ups in five countries was on six different days of cards
in December 2026, with four different dates. One row per event, matched by who
and what rather than by date, is what makes "new" mean new to the reader.

Revision ID: c0d1e2f3a4b5
Revises: b9c0d1e2f3a4
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision = "c0d1e2f3a4b5"
down_revision = "b9c0d1e2f3a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "brief_facts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("entity", sa.Text(), nullable=False),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), server_default="", nullable=False),
        sa.Column("event_date", sa.Date()),
        sa.Column("deadline", sa.Date()),
        sa.Column("source", sa.Text(), server_default="", nullable=False),
        sa.Column("url", sa.Text(), server_default="", nullable=False),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.Column("first_seen", sa.Date(), nullable=False),
        sa.Column("last_seen", sa.Date(), nullable=False),
        # NULL: remembered but never shown (already old when first found).
        sa.Column("posted_on", sa.Date()),
        sa.Column("reminded_on", sa.Date()),
    )
    op.create_index("ix_brief_facts_last_seen", "brief_facts", ["last_seen"])


def downgrade() -> None:
    op.drop_table("brief_facts")
