"""add_episode_air_at

Exact per-episode air times from TVmaze: episode.air_at, plus show.tvmaze_id
and show.air_times_synced_at for the hourly air-time sync. All nullable and
empty to start; readers fall back to the show's air_time until they're filled.

Revision ID: f5b8d3e1a742
Revises: e4a7c2d9f631
Create Date: 2026-12-11 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f5b8d3e1a742"
down_revision: Union[str, Sequence[str], None] = "e4a7c2d9f631"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("episode", sa.Column("air_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_episode_air_at", "episode", ["air_at"])
    op.add_column("show", sa.Column("tvmaze_id", sa.Integer(), nullable=True))
    op.create_index(op.f("ix_show_tvmaze_id"), "show", ["tvmaze_id"])
    op.add_column("show", sa.Column("air_times_synced_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("show", "air_times_synced_at")
    op.drop_index(op.f("ix_show_tvmaze_id"), table_name="show")
    op.drop_column("show", "tvmaze_id")
    op.drop_index("ix_episode_air_at", table_name="episode")
    op.drop_column("episode", "air_at")
