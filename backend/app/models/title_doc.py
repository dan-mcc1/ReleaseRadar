from sqlalchemy import JSON, Column, DateTime, Index, Integer, String

from app.db.base import Base


class TitleDoc(Base):
    """A page's data as TMDb last described it, slimmed to what the page
    shows. The show, movie, season, episode and person pages read this
    instead of calling TMDb; app.services.title_doc_service fills and
    refreshes it.
    """

    __tablename__ = "title_doc"

    # 'tv', 'movie' or 'person', keyed by that id; or 'season:<n>' and
    # 'episode:<s>:<e>', keyed by the show's id.
    kind = Column(String, primary_key=True)
    tmdb_id = Column(Integer, primary_key=True)
    doc = Column(JSON, nullable=False)
    # sha256 of the canonical doc, so a refresh that changes nothing is visible.
    doc_hash = Column(String(64), nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)
    # Last refresh that changed the doc.
    changed_at = Column(DateTime(timezone=True), nullable=False)
    # Touched at most once a day; docs nobody views for 90 days are pruned.
    last_viewed_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_title_doc_last_viewed_at", "last_viewed_at"),)
