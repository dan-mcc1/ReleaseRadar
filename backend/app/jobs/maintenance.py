"""Housekeeping jobs: deleting expired rows and lifting expired penalties."""
import logging

from app.db.session import SessionLocal
from app.jobs.base import logged_task
from app.services.activity_service import delete_old_activity, lift_expired_moderation
from app.services.cache_prune_service import prune_stale_cache
from app.services.job_history_service import purge
from app.services.recommendation_service import delete_old_recommendations
from app.services.sync_service import prune_events
from app.services.title_doc_service import prune_unviewed

logger = logging.getLogger(__name__)


@logged_task
def cleanup_activity() -> None:
    """
    Delete activity and recommendations past their cutoffs, and lift
    suspensions and silences that have ended. Each step commits on its own
    and only touches rows past a cutoff, so a retry after a partial run
    just finishes the job.
    """
    db = SessionLocal()
    try:
        deleted_activity = delete_old_activity(db)
        if deleted_activity:
            logger.info(
                "activity cleanup: removed %d old activity entries", deleted_activity
            )
        deleted_recs = delete_old_recommendations(db)
        if deleted_recs:
            logger.info(
                "activity cleanup: removed %d expired recommendations", deleted_recs
            )
        lift_expired_moderation(db)
    finally:
        db.close()


@logged_task
def prune_cache() -> None:
    """Delete stored title pages nobody has viewed for 90 days and title
    events over 60 days old, then stale cached titles nobody references
    (that part is a no-op unless CACHE_PRUNE_ENABLED is on)."""
    db = SessionLocal()
    try:
        deleted_docs = prune_unviewed(db)
        if deleted_docs:
            logger.info("cache prune: removed %d unviewed title page(s)", deleted_docs)
        prune_stale_cache(db)
        deleted_events = prune_events(db)
        if deleted_events:
            logger.info("cache prune: removed %d old title event(s)", deleted_events)
    finally:
        db.close()


@logged_task
def purge_finished_jobs() -> None:
    """Delete finished jobs past the limits in job_history_service, keeping
    daily totals. Deleting and counting commit together, so a retry is
    harmless."""
    db = SessionLocal()
    try:
        deleted = purge(db)
    finally:
        db.close()
    if deleted:
        logger.info("job purge: deleted %d finished job(s)", deleted)
