"""Jobs that refresh cached TMDb data for titles people track."""
import logging

from app.config import settings
from app.db.session import SessionLocal
from app.jobs.base import logged_task
from app.services.collection_ingest_service import daily_refresh
from app.services.streaming_notification_service import (
    refresh_streaming_providers,
    send_user_streaming_alerts,
)
from app.services.trailer_notification_service import refresh_trailers, send_user_trailer_alerts
from app.services import sync_service
from app.services.air_time_sync_service import sync_air_times as sync_air_times_run
from app.services.title_doc_service import refresh as refresh_doc
from app.services.title_recs_service import refresh_title_recs
from app.services.vote_update_service import update_all_vote_averages

logger = logging.getLogger(__name__)


@logged_task(max_execution_seconds=1800)
def refresh_title_recommendations() -> None:
    """
    Fetch TMDb's recommendations for tracked titles that have none stored or
    whose stored list is a month old, a batch per run, and prune what nobody
    tracks any more. For You is built from these. Upserts, so a retry is
    harmless; a title TMDb couldn't serve is picked up again next run.
    """
    db = SessionLocal()
    try:
        refresh_title_recs(db)
    finally:
        db.close()


@logged_task(max_execution_seconds=1800)
def update_vote_averages() -> None:
    """
    Refresh vote_average for every tracked show and movie in one bulk job.
    The 30-minute ceiling is how long durable-queue keeps its lease alive;
    past the default 5 minutes the job could be recovered and run twice as
    the number of tracked titles grows.
    """
    db = SessionLocal()
    try:
        update_all_vote_averages(db)
    finally:
        db.close()


@logged_task(max_execution_seconds=3600)
def sync_collections() -> None:
    """
    Mirror TMDb's collections: today's id dump (yesterday's if today's isn't
    up yet), then the details of new and changed collections. Upserts, so a
    retry is harmless. Downloading and ingesting can take a while, hence the
    hour-long lease.
    """
    db = SessionLocal()
    try:
        daily_refresh(db)
    finally:
        db.close()


@logged_task(max_execution_seconds=1800)
def refresh_streaming() -> None:
    """
    Refresh US streaming providers for every tracked title and queue
    send_streaming_alerts for each opted-in user affected. The changes and
    the queued jobs commit together, so a retry finds nothing new.
    """
    db = SessionLocal()
    try:
        refresh_streaming_providers(db)
    finally:
        db.close()


@logged_task
def send_streaming_alerts(user_id: str, alerts: list[dict], key: str) -> None:
    """One user's streaming-change email and pushes. The email's Resend key
    is the same on every attempt, so a retry doesn't deliver it twice."""
    db = SessionLocal()
    try:
        send_user_streaming_alerts(db, user_id, alerts, key)
    finally:
        db.close()


@logged_task(max_execution_seconds=1800)
def refresh_trailer_videos() -> None:
    """
    Look for new official trailers and teasers on every tracked title and
    queue send_trailer_alerts for each opted-in user. New videos and the
    queued jobs commit together, so a retry finds nothing new.
    """
    db = SessionLocal()
    try:
        refresh_trailers(db)
    finally:
        db.close()


@logged_task
def send_trailer_alerts(user_id: str, alerts: list[dict], key: str) -> None:
    """One user's new-trailer email and pushes. The email's Resend key is the
    same on every attempt, so a retry doesn't deliver it twice."""
    db = SessionLocal()
    try:
        send_user_trailer_alerts(db, user_id, alerts, key)
    finally:
        db.close()


@logged_task
def refresh_title_doc(kind: str, tmdb_id: int) -> None:
    """
    Re-fetch one stored title page from TMDb. Queued by a page view that
    found the stored copy over a day old. An upsert, so a retry is harmless.
    """
    db = SessionLocal()
    try:
        refresh_doc(db, kind, tmdb_id)
    finally:
        db.close()


@logged_task
def sync_titles() -> None:
    """
    Hourly: bring the title sync in line with what people track, then queue a
    refresh_title job for each title that's due. In shadow: the refreshes
    record title_event rows and send nothing. Off with TITLE_SYNC_ENABLED.
    """
    if not settings.TITLE_SYNC_ENABLED:
        return
    db = SessionLocal()
    try:
        sync_service.plan(db)
    finally:
        db.close()


@logged_task(max_execution_seconds=1800)
def sync_changes() -> None:
    """
    Daily: read TMDb's change feeds for each whole day since the last run and
    mark the tracked titles they list as due. The cursor moves only after
    every day is read, so a failed run reads the same days again.
    """
    if not settings.TITLE_SYNC_ENABLED:
        return
    db = SessionLocal()
    try:
        sync_service.read_change_feeds(db)
    finally:
        db.close()


@logged_task
def refresh_title(kind: str, tmdb_id: int) -> None:
    """
    Refresh one tracked title for the sync engine: one TMDb call, its stored
    pages rewritten, its changes recorded as title_event rows. A retry after
    a failure sees the same old facts, so it records the same events once.
    """
    if not settings.TITLE_SYNC_ENABLED:
        return
    db = SessionLocal()
    try:
        sync_service.refresh_title(db, kind, tmdb_id)
    finally:
        db.close()


@logged_task(max_execution_seconds=1800)
def sync_air_times() -> None:
    """
    Read exact episode air times from TVmaze for tracked shows it changed, or
    that haven't been read yet, a batch per run (app/services/
    air_time_sync_service.py). Writes only episode.air_at and the show's
    TVmaze mapping, so a retry is harmless.
    """
    db = SessionLocal()
    try:
        counts = sync_air_times_run(db)
        logger.info("air times: %s", counts)
    finally:
        db.close()
