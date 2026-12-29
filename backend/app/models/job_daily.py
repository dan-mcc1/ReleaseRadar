from sqlalchemy import Column, Date, Integer, String

from app.db.base import Base


class JobDaily(Base):
    """How many of each background job finished on a day (Eastern), counted as
    their rows leave the queue's jobs table. Jobs still in that table aren't
    counted here, so a full total adds the two
    (app/services/job_history_service.py)."""

    __tablename__ = "job_daily"

    day = Column(Date, primary_key=True)
    task = Column(String, primary_key=True)
    succeeded = Column(Integer, nullable=False, default=0, server_default="0")
    failed = Column(Integer, nullable=False, default=0, server_default="0")
