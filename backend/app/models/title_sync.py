from sqlalchemy import JSON, BigInteger, Column, Date, DateTime, Index, Integer, SmallInteger, String
from sqlalchemy.sql import func

from app.db.base import Base


class TitleSync(Base):
    """One tracked title's place in the sync engine (app.services.sync_service):
    its tier, when it's next due, and the facts its last refresh saw, which
    the next refresh diffs against to raise title_event rows."""

    __tablename__ = "title_sync"

    kind = Column(String, primary_key=True)  # 'tv' or 'movie'
    tmdb_id = Column(Integer, primary_key=True)
    # 1 (A): on a watchlist or currently watching, or a tracked show still in
    # production. 2 (B): every other tracked title.
    tier = Column(SmallInteger, nullable=False)
    next_refresh_at = Column(DateTime(timezone=True), nullable=False)
    synced_at = Column(DateTime(timezone=True))
    # What the last refresh saw (status, seasons, episodes, providers,
    # trailers, votes). NULL until the first refresh, which raises no events.
    facts = Column(JSON)

    __table_args__ = (Index("ix_title_sync_next_refresh_at", "next_refresh_at"),)


class TitleEvent(Base):
    """Something the sync engine saw change on a tracked title: a new episode
    or season, a moved air date, a status change, a streaming service arriving
    or leaving, a new trailer, or the title leaving TMDb."""

    __tablename__ = "title_event"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    kind = Column(String, nullable=False)
    tmdb_id = Column(Integer, nullable=False)
    type = Column(String, nullable=False)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_title_event_created_at", "created_at"),
        Index("ix_title_event_title", "kind", "tmdb_id"),
    )


class SyncCursor(Base):
    """How far a sync feed has been read. For TMDb's change feeds, the next
    UTC date to fetch."""

    __tablename__ = "sync_cursor"

    name = Column(String, primary_key=True)
    next_date = Column(Date, nullable=False)
