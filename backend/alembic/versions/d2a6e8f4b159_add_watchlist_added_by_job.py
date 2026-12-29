"""add_watchlist_added_by_job

Marks watchlist rows a show refresh added, so the admin usage figures don't
take them for something the person did. Existing ones are recognised by their
time: until now only the 3am Eastern job made them.

Revision ID: d2a6e8f4b159
Revises: b7f1c3d9e264
Create Date: 2026-12-28 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d2a6e8f4b159"
down_revision: Union[str, Sequence[str], None] = "b7f1c3d9e264"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "watchlist",
        sa.Column("added_by_job", sa.Boolean(), server_default="false", nullable=False),
    )
    op.execute("""
        UPDATE watchlist SET added_by_job = true
        WHERE content_type = 'tv'
          AND EXTRACT(HOUR FROM added_at AT TIME ZONE 'America/New_York') = 3
    """)


def downgrade() -> None:
    op.drop_column("watchlist", "added_by_job")
