"""add_title_doc

The show and movie pages' TMDb payloads, slimmed and stored, so a page load
reads the database instead of calling TMDb (title_doc).

Revision ID: d8f3b1c5e927
Revises: c7e2a9d4f158
Create Date: 2026-12-10 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d8f3b1c5e927"
down_revision: Union[str, Sequence[str], None] = "c7e2a9d4f158"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "title_doc",
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("tmdb_id", sa.Integer(), primary_key=True),
        sa.Column("doc", sa.JSON(), nullable=False),
        sa.Column("doc_hash", sa.String(length=64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_viewed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_title_doc_last_viewed_at", "title_doc", ["last_viewed_at"])


def downgrade() -> None:
    op.drop_index("ix_title_doc_last_viewed_at", table_name="title_doc")
    op.drop_table("title_doc")
