"""drop_vote_update_schedule

The title sync saves ratings now. A schedule taken out of the code keeps its
row, which would go on queueing a job that no longer exists.

Revision ID: e5b8c1d7a263
Revises: d2a6e8f4b159
Create Date: 2026-12-28 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e5b8c1d7a263"
down_revision: Union[str, Sequence[str], None] = "d2a6e8f4b159"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DELETE FROM schedules WHERE name = 'vote-update'")


def downgrade() -> None:
    # The code that has the job registers its schedule again at startup.
    pass
