# src/models/episode_watched.py
from sqlalchemy import (
    Column,
    Integer,
    String,
    Text,
    ForeignKey,
    DateTime,
    Float,
    Index,
    UniqueConstraint,
)
from sqlalchemy.sql import func
from app.db.base import Base


class EpisodeWatched(Base):
    __tablename__ = "episode_watched"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String, ForeignKey("user.id", ondelete="CASCADE"))
    show_id = Column(Integer, ForeignKey("show.id", ondelete="CASCADE"))
    episode_id = Column(Integer, ForeignKey("episode.id", ondelete="SET NULL"), nullable=True)
    season_number = Column(Integer)
    episode_number = Column(Integer)
    watched_at = Column(DateTime(timezone=True), server_default=func.now())
    rating = Column(Float, nullable=True)
    notes = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "show_id",
            "season_number",
            "episode_number",
            name="uq_episode_watched_user_episode",
        ),
        Index("ix_episode_watched_show", "show_id"),
        # Deleting an episode nulls this column; without the index each
        # deleted episode scans the table.
        Index("ix_episode_watched_episode_id", "episode_id"),
    )
