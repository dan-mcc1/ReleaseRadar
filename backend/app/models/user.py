# src/models/user.py
from sqlalchemy import Column, String, DateTime, Date, Boolean, Text, Integer
from sqlalchemy.sql import func
from app.db.base import Base


class User(Base):
    __tablename__ = "user"

    id = Column(String, primary_key=True)  # Firebase UID
    email = Column(String, nullable=True)
    username = Column(String, unique=True, nullable=True)
    display_name = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    email_notifications = Column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    notification_frequency = Column(
        String, default="daily", nullable=False, server_default="daily"
    )
    profile_visibility = Column(
        String, default="friends_only", nullable=False, server_default="friends_only"
    )
    avatar_key = Column(String, nullable=True)
    bio = Column(Text, nullable=True)
    subscription_tier = Column(String, default="free", server_default="free", nullable=False)
    notify_new_seasons = Column(Boolean, default=True, server_default="true", nullable=False)
    notify_streaming_changes = Column(Boolean, default=True, server_default="true", nullable=False)
    notify_trailers = Column(Boolean, default=True, server_default="true", nullable=False)
    digest_hour = Column(Integer, default=9, server_default="9", nullable=False)
    digest_timezone = Column(String, default="America/New_York", server_default="America/New_York", nullable=False)
    hide_spoilers = Column(Boolean, default=True, server_default="true", nullable=False)
    onboarding_completed = Column(Boolean, default=False, server_default="false", nullable=False)
    letterboxd_prompted = Column(Boolean, default=False, server_default="false", nullable=False)
    is_suspended = Column(Boolean, default=False, server_default="false", nullable=False)
    suspended_until = Column(DateTime(timezone=True), nullable=True)
    suspension_reason = Column(Text, nullable=True)
    warning_count = Column(Integer, default=0, server_default="0", nullable=False)
    has_unread_warning = Column(Boolean, default=False, server_default="false", nullable=False)
    is_banned = Column(Boolean, default=False, server_default="false", nullable=False)
    ban_reason = Column(Text, nullable=True)
    is_silenced = Column(Boolean, default=False, server_default="false", nullable=False)
    silenced_until = Column(DateTime(timezone=True), nullable=True)
    ical_token_version = Column(Integer, default=1, server_default="1", nullable=False)
    sync_token_version = Column(Integer, default=0, server_default="0", nullable=False)
    last_digest_sent_at = Column(Date, nullable=True)
    # When this account agreed to the Terms of Service and Privacy Policy, and
    # which version (app.config.legal.TERMS_VERSION). Set once, at sign-up.
    terms_accepted_at = Column(DateTime(timezone=True), nullable=True)
    terms_version = Column(String, nullable=True)

    # Left out of the admin usage figures (family and test accounts).
    exclude_from_stats = Column(Boolean, default=False, server_default="false", nullable=False)

    # Push notifications (iOS APNs via FCM)
    push_notifications_enabled = Column(
        Boolean, default=False, server_default="false", nullable=False
    )
    push_notify_new_seasons = Column(
        Boolean, default=True, server_default="true", nullable=False
    )
    push_notify_streaming_changes = Column(
        Boolean, default=True, server_default="true", nullable=False
    )
    push_notify_trailers = Column(
        Boolean, default=True, server_default="true", nullable=False
    )
    push_notify_episode_air = Column(
        Boolean, default=True, server_default="true", nullable=False
    )
    # Minutes before air time to send the episode push (0..60, 5-minute increments).
    episode_alert_lead_minutes = Column(
        Integer, default=0, server_default="0", nullable=False
    )
