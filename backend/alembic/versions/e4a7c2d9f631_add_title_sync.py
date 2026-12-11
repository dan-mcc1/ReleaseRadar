"""add_title_sync

The title sync engine, in shadow: title_sync (each tracked title's tier, due
time and last-seen facts), title_event (what changed) and sync_cursor (how far
TMDb's change feeds have been read).

Revision ID: e4a7c2d9f631
Revises: d8f3b1c5e927
Create Date: 2026-12-11 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e4a7c2d9f631"
down_revision: Union[str, Sequence[str], None] = "d8f3b1c5e927"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "title_sync",
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("tmdb_id", sa.Integer(), primary_key=True),
        sa.Column("tier", sa.SmallInteger(), nullable=False),
        sa.Column("next_refresh_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("facts", sa.JSON(), nullable=True),
    )
    op.create_index("ix_title_sync_next_refresh_at", "title_sync", ["next_refresh_at"])
    op.create_table(
        "title_event",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("tmdb_id", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_title_event_created_at", "title_event", ["created_at"])
    op.create_index("ix_title_event_title", "title_event", ["kind", "tmdb_id"])
    op.create_table(
        "sync_cursor",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("next_date", sa.Date(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("sync_cursor")
    op.drop_index("ix_title_event_title", table_name="title_event")
    op.drop_index("ix_title_event_created_at", table_name="title_event")
    op.drop_table("title_event")
    op.drop_index("ix_title_sync_next_refresh_at", table_name="title_sync")
    op.drop_table("title_sync")
