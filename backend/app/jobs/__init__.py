"""
Background jobs, run by durable-queue (github.com/dan-mcc1/durable-queue).

Every task module is imported here so its @logged_task functions are
registered before a worker looks one up by name.
"""
import logging
from typing import NamedTuple

from durable_queue.db import get_connection
from durable_queue.runner import Runner
from durable_queue.scheduler import Clock, daily, hourly, register_schedule
from psycopg.errors import UndefinedTable

from app.jobs import billing, catalog, maintenance, notifications, shows  # noqa: F401

logger = logging.getLogger(__name__)


class Schedule(NamedTuple):
    """
    A recurring job. Registered on every startup: re-registering updates its
    task, args and timing but leaves its next run alone, so a deploy neither
    skips nor repeats one. A run missed while the app was down happens once
    when it's back, unless it would start more than max_lateness_seconds
    after its time, in which case it's skipped until the next one.
    """

    name: str
    task: str
    args: dict
    when: int | Clock
    max_lateness_seconds: int | None = None


SCHEDULES = [
    # On the hour, with the digest and episode-alert planning, so Neon
    # wakes once an hour for all three.
    Schedule("activity-cleanup", "cleanup_activity", {}, hourly(0)),
    # A user's digest goes out at the first hour inside their window (their
    # digest_hour to 6 hours after); the job's key stops a second that day.
    Schedule("digests", "dispatch_digests", {}, hourly(0)),
    Schedule("premiere-alerts", "dispatch_premiere_alerts", {}, hourly(0)),
    # Paused services with something from the user's list premiering soon.
    Schedule("resume-reminders", "dispatch_resume_reminders", {}, hourly(0)),
    # Plans the hour's episode pushes; each is a job held until its send time.
    Schedule("episode-alerts", "dispatch_episode_alerts", {}, hourly(0)),
    # Hourly rather than nightly so a title tracked today feeds For You today.
    Schedule("title-recs", "refresh_title_recommendations", {}, hourly(0)),
    # The title sync engine (shadow): queue the titles due this hour.
    Schedule("title-sync", "sync_titles", {}, hourly(0)),
    # Exact episode air times from TVmaze, for shows it changed or not read yet.
    Schedule("air-times", "sync_air_times", {}, hourly(0)),
    # Nightly. All at 3am Eastern so Neon wakes once; none depends on another.
    Schedule("show-refresh", "dispatch_show_refreshes", {}, daily("03:00", "America/New_York")),
    Schedule("vote-update", "update_vote_averages", {}, daily("03:00", "America/New_York")),
    Schedule("cache-prune", "prune_cache", {}, daily("03:00", "America/New_York")),
    Schedule("job-purge", "purge_finished_jobs", {}, daily("03:00", "America/New_York")),
    # Yesterday's TMDb change feeds (UTC days), for the title sync.
    Schedule("change-feeds", "sync_changes", {}, daily("03:00", "America/New_York")),
    # Daily, at the times their old loops used.
    Schedule("stripe-reconcile", "reconcile_subscriptions", {}, daily("04:00", "America/New_York")),
    Schedule("collections-sync", "sync_collections", {}, daily("08:30", "UTC")),
    # These alert users, and an alert in the middle of the night because the
    # run was missed is worse than none: more than 6 hours late, skip it.
    Schedule("streaming-refresh", "refresh_streaming", {},
             daily("11:00", "America/New_York"), max_lateness_seconds=6 * 3600),
    Schedule("trailer-refresh", "refresh_trailer_videos", {},
             daily("12:00", "America/New_York"), max_lateness_seconds=6 * 3600),
]


def start_job_queue(dsn: str | None = None) -> Runner:
    """
    Register SCHEDULES, then start a worker and a scheduler on background
    threads in this process. dsn defaults to DURABLE_QUEUE_DATABASE_URL,
    then DATABASE_URL, which durable-queue reads from the environment.

    Raises if the database can't be reached or the queue's tables are
    missing, so the app fails at startup instead of running without jobs.
    """
    conn = get_connection(dsn)
    try:
        for schedule in SCHEDULES:
            register_schedule(
                conn, schedule.name, schedule.task, schedule.args, schedule.when,
                max_lateness_seconds=schedule.max_lateness_seconds,
            )
    except UndefinedTable as exc:
        raise RuntimeError(
            "durable-queue's tables are missing; run `alembic upgrade head`"
        ) from exc
    finally:
        conn.close()

    # Jobs mostly wait on TMDb and Resend, so 4 threads keep up while
    # staying light on memory.
    runner = Runner(concurrency=4, dsn=dsn)
    runner.start()
    logger.info("job queue started with %d schedule(s)", len(SCHEDULES))
    return runner


def stop_job_queue(runner: Runner) -> None:
    """Stop the worker and scheduler, letting running jobs finish for up to
    the worker's 30 s shutdown_timeout. Blocks; call via asyncio.to_thread."""
    runner.stop()
