from sqlalchemy import Column, Date, ForeignKey, String
from app.db.base import Base


class UserVisit(Base):
    """A day (Eastern) on which someone used the app while signed in. Only
    the admin usage figures read it."""

    __tablename__ = "user_visit"

    user_id = Column(String, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True)
    day = Column(Date, primary_key=True)
