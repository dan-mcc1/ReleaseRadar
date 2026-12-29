from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    BigInteger,
    String,
    ForeignKey,
    DateTime,
    Index,
    UniqueConstraint,
)
from sqlalchemy.sql import func
from app.db.base import Base


class Watchlist(Base):
    __tablename__ = "watchlist"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String, ForeignKey("user.id", ondelete="CASCADE"))
    content_type = Column(String)  # 'movie' or 'tv'
    content_id = Column(Integer)  # movie or show id
    added_at = Column(DateTime(timezone=True), server_default=func.now())
    sort_key = Column(BigInteger, nullable=False, default=0)
    notify = Column(Boolean, default=True, server_default="true", nullable=False)
    # Put back by a show refresh when a finished show returned, not by the
    # person. The admin usage figures skip these.
    added_by_job = Column(Boolean, default=False, server_default="false", nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "user_id", "content_type", "content_id", name="uq_watchlist_user_content"
        ),
        Index("ix_watchlist_content", "content_type", "content_id"),
    )
