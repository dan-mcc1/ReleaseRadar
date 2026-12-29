"""add_job_daily

Revision ID: a9d3f6b2c871
Revises: e5b8c1d7a263
Create Date: 2026-12-28 23:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a9d3f6b2c871"
down_revision: Union[str, Sequence[str], None] = "e5b8c1d7a263"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "job_daily",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("task", sa.String(), nullable=False),
        sa.Column("succeeded", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("day", "task"),
    )


def downgrade() -> None:
    op.drop_table("job_daily")
