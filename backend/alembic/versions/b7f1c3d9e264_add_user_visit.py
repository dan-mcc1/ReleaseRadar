"""add_user_visit

Records the days each person uses the app (user_visit), and lets an admin
leave an account out of the usage figures (user.exclude_from_stats).

Revision ID: b7f1c3d9e264
Revises: 61270fbda05a
Create Date: 2026-12-28 19:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b7f1c3d9e264"
down_revision: Union[str, Sequence[str], None] = "61270fbda05a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_visit",
        sa.Column("user_id", sa.String(),
                  sa.ForeignKey("user.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
    )
    op.add_column(
        "user",
        sa.Column("exclude_from_stats", sa.Boolean(), server_default="false", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("user", "exclude_from_stats")
    op.drop_table("user_visit")
