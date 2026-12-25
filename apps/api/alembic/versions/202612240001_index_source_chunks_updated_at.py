"""index source_chunks.updated_at for the per-retrieval corpus fingerprint

Revision ID: 202612240001
Revises: 202607240001
Create Date: 2026-12-24
"""
from __future__ import annotations

from alembic import op


revision = "202612240001"
down_revision = "202607240001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_source_chunks_updated_at", "source_chunks", ["updated_at"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_source_chunks_updated_at", table_name="source_chunks", if_exists=True)
