"""drop_duplicate_indexes

Drops 30 indexes that another index on the same table already serves: each
one's columns are the leading columns of a unique constraint or a longer
index, so no query loses an index. They cost a write on every insert into the
user's lists and episode history. ix_ew_user_show_covering is one of them:
uq_episode_watched_user_episode already has season_number and episode_number
as key columns, so it serves the same index-only scans.

Adds four indexes:
- collection_movie.movie_id: the key leads on collection_id, so finding the
  collections a movie is in read the whole table (My Collections).
- episode_id on episode_watched, notification and sent_episode_alert:
  deleting an episode (when a show is deleted) checks these foreign keys, and
  without an index each deleted episode scans the table.

Drops use IF EXISTS and creates IF NOT EXISTS, because production was
hand-altered before Alembic and may lack (or already have) one of these.

Revision ID: 61270fbda05a
Revises: f5b8d3e1a742
Create Date: 2026-12-10 21:23:18.042247

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '61270fbda05a'
down_revision: Union[str, Sequence[str], None] = 'f5b8d3e1a742'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# (index, table, columns) for each duplicate; columns are only for downgrade.
DUPLICATES = [
    ('ix_activity_created_at', 'activity', ['created_at']),
    ('ix_activity_user_id', 'activity', ['user_id']),
    ('ix_appeal_user_id', 'appeal', ['user_id']),
    ('ix_block_blocker', 'block', ['blocker_id']),
    ('ix_community_invitation_community_id', 'community_invitation', ['community_id']),
    ('ix_community_media_community', 'community_media', ['community_id']),
    ('ix_currently_watching_user_content', 'currently_watching', ['user_id', 'content_type', 'content_id']),
    ('ix_currently_watching_user_id', 'currently_watching', ['user_id']),
    ('ix_device_token_user_id', 'device_token', ['user_id']),
    ('ix_episode_watched_user_id', 'episode_watched', ['user_id']),
    ('ix_episode_watched_user_show', 'episode_watched', ['user_id', 'show_id']),
    ('ix_favorite_user_id', 'favorite', ['user_id']),
    ('ix_finish_by_user_show', 'finish_by_goal', ['user_id', 'show_id']),
    ('ix_friendship_addressee_id', 'friendship', ['addressee_id']),
    ('ix_friendship_requester_id', 'friendship', ['requester_id']),
    ('ix_household_item_household_id', 'household_item', ['household_id']),
    ('ix_recommendation_recipient_id', 'recommendation', ['recipient_id']),
    ('ix_report_reporter', 'report', ['reporter_id']),
    ('ix_review_user_id', 'review', ['user_id']),
    ('ix_review_like_user_id', 'review_like', ['user_id']),
    ('ix_rewatch_user_id', 'rewatch', ['user_id']),
    ('ix_season_rating_user_id', 'season_rating', ['user_id']),
    ('ix_shelf_items_shelf_id', 'shelf_items', ['shelf_id']),
    ('ix_shelf_items_user_id', 'shelf_items', ['user_id']),
    ('ix_user_collection_ranking_user_id', 'user_collection_ranking', ['user_id']),
    ('ix_watched_user_content', 'watched', ['user_id', 'content_type', 'content_id']),
    ('ix_watched_user_id', 'watched', ['user_id']),
    ('ix_watchlist_user_content', 'watchlist', ['user_id', 'content_type', 'content_id']),
    ('ix_watchlist_user_id', 'watchlist', ['user_id']),
]

ADDED = [
    ('ix_collection_movie_movie_id', 'collection_movie', ['movie_id']),
    ('ix_episode_watched_episode_id', 'episode_watched', ['episode_id']),
    ('ix_notification_episode_id', 'notification', ['episode_id']),
    ('ix_sent_episode_alert_episode_id', 'sent_episode_alert', ['episode_id']),
]


def upgrade() -> None:
    for name, table, _columns in DUPLICATES:
        op.drop_index(name, table_name=table, if_exists=True)
    op.drop_index('ix_ew_user_show_covering', table_name='episode_watched', if_exists=True)
    for name, table, columns in ADDED:
        op.create_index(name, table, columns, if_not_exists=True)


def downgrade() -> None:
    for name, table, _columns in ADDED:
        op.drop_index(name, table_name=table, if_exists=True)
    op.create_index(
        'ix_ew_user_show_covering',
        'episode_watched',
        ['user_id', 'show_id'],
        postgresql_include=['season_number', 'episode_number'],
        if_not_exists=True,
    )
    for name, table, columns in DUPLICATES:
        op.create_index(name, table, columns, if_not_exists=True)
