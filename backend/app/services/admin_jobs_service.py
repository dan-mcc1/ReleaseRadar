"""
Running background jobs by hand and seeing how they went, for the admin Jobs
page. Reads durable-queue's own tables (jobs, schedules).
"""
import os
from datetime import datetime, timezone
from typing import NamedTuple

from durable_queue import wakeup
from durable_queue.sqlalchemy import enqueue
from sqlalchemy import (
    JSON, BigInteger, Column, DateTime, Integer, MetaData, String, Table, and_, func, or_, select, text, update,
)
from sqlalchemy.orm import Session

from app.config import settings
from app.models.movie import Movie
from app.models.show import Show
from app.models.user import User
from app.services import job_history_service
from app.services.episode_service import tracked_show_ids

STARTED_AT = datetime.now(timezone.utc)

# The columns read here. In their own MetaData, because the queue's migration
# owns these tables, not the app's models.
_queue = MetaData()
jobs = Table(
    "jobs", _queue,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True),
    Column("task", String, nullable=False),
    Column("args", JSON, nullable=False),
    Column("status", String, nullable=False),
    Column("run_at", DateTime(timezone=True), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("recoveries", Integer, nullable=False),
    Column("last_error", String),
    Column("finished_at", DateTime(timezone=True)),
)
schedules = Table(
    "schedules", _queue,
    Column("name", String, primary_key=True),
    Column("task", String, nullable=False),
    Column("next_run_at", DateTime(timezone=True), nullable=False),
)
ACTIVE = ("pending", "running")


class Button(NamedTuple):
    label: str
    description: str
    # What it might send. Set means the page asks before running it.
    warning: str | None = None
    # The jobs this one queues, counted as "still to go".
    queues: str | None = None


BUTTONS = {
    "refresh_show": Button(
        "Refresh one show", "Get its latest seasons, episodes and dates from TMDb.",
        "This can email people who finished this show, if it has a new season."),
    "dispatch_show_refreshes": Button(
        "Refresh all shows due tonight", "The 3am refresh, now: every show still in production.",
        "This can email people whose finished show has a new season.", "refresh_show"),
    "refresh_streaming": Button(
        "Check streaming changes", "See which services have each tracked title.",
        "This can email and notify people about titles that joined or left a service.",
        "send_streaming_alerts"),
    "refresh_trailer_videos": Button(
        "Check trailers", "Look for new official trailers.",
        "This can email and notify people about new trailers.", "send_trailer_alerts"),
    "sync_titles": Button(
        "Sync due titles", "Ratings, statuses and movie dates for the titles that are due.",
        queues="refresh_title"),
    "sync_changes": Button("Read TMDb's change feed", "Mark the titles TMDb changed as due for a sync."),
    "sync_air_times": Button("Update air times", "Exact episode times from TVmaze, a batch at a time."),
    "refresh_title_recommendations": Button(
        "Update recommendations", "The lists For You is built from, a batch at a time."),
    "sync_collections": Button("Sync collections", "TMDb's movie collections."),
}
TITLE_SYNC_TASKS = ("sync_titles", "sync_changes")
# Other jobs known to send nothing. Retrying anything else asks first.
SILENT_TASKS = {
    "refresh_title", "refresh_title_doc", "cleanup_activity", "prune_cache", "purge_finished_jobs",
    "reconcile_subscriptions",
} | {task for task, b in BUTTONS.items() if not b.warning}


class JobRefused(Exception):
    """The job can't be run or retried now; the message is for the admin."""


def _check_queue_on() -> None:
    if not settings.RUN_JOB_QUEUE:
        raise JobRefused("The job queue is off on this server, so nothing would run.")


def _is_off(task: str) -> bool:
    return task in TITLE_SYNC_TASKS and not settings.TITLE_SYNC_ENABLED


def _already_going(db: Session, task: str, args: dict) -> bool:
    """Whether this job is waiting or running: any run of a button's job, but
    for a job about one show, title or person, only the same one. The nightly
    refresh also counts as going while shows it queued are left."""
    if db.get_bind().dialect.name == "postgresql":
        # Two clicks at once: the second waits here until the first commits,
        # then finds its job.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('admin-run-job'))"))
    tasks = [task, "refresh_show"] if task == "dispatch_show_refreshes" else [task]
    active = db.execute(
        select(jobs.c.args).where(jobs.c.status.in_(ACTIVE), jobs.c.task.in_(tasks))
    ).scalars().all()
    if task in BUTTONS and task != "refresh_show":
        return bool(active)
    return args in active


def run(db: Session, task: str, show_id: int | None = None) -> bool:
    """
    Queue a job from BUTTONS. False if it's already waiting or running (for
    refresh_show, that show; for the nightly refresh, any show it queued).
    Commits.
    """
    button = BUTTONS.get(task)
    if button is None:
        raise JobRefused("That job can't be run from here.")
    _check_queue_on()
    if _is_off(task):
        raise JobRefused("The title sync is turned off (TITLE_SYNC_ENABLED).")
    args: dict = {}
    if task == "refresh_show":
        if show_id is None or db.get(Show, show_id) is None:
            raise JobRefused("Pick a show first.")
        args = {"show_id": show_id}
    elif task == "dispatch_show_refreshes":
        args = {"run": datetime.now(timezone.utc).strftime("%H%M%S%f")}

    if _already_going(db, task, args):
        db.rollback()
        return False
    enqueue(db, task, args)
    db.commit()
    return True


def retry(db: Session, job_id: int) -> bool:
    """Give a failed job a fresh set of attempts, as durable-queue's
    retry_job does. False if it isn't failed (any more), or the same job is
    already waiting or running. Commits."""
    _check_queue_on()
    job = db.execute(select(jobs.c.task, jobs.c.args).where(jobs.c.id == job_id)).first()
    if job is None or _already_going(db, job.task, job.args):
        db.rollback()
        return False
    done = db.execute(
        update(jobs).where(jobs.c.id == job_id, jobs.c.status == "dead")
        .values(status="pending", attempts=0, recoveries=0, run_at=func.now(), finished_at=None)
    ).rowcount > 0
    db.commit()
    if done:
        wakeup.wake()
    return done


def _label(task: str) -> str:
    return BUTTONS[task].label if task in BUTTONS else task.replace("_", " ").capitalize()


def overview(db: Session) -> dict:
    """Everything the Jobs page shows."""
    last = select(
        jobs.c.task, jobs.c.status, jobs.c.finished_at,
        func.row_number().over(partition_by=jobs.c.task, order_by=jobs.c.finished_at.desc()).label("n"),
    ).where(jobs.c.finished_at.isnot(None), jobs.c.task.in_(BUTTONS)).subquery()
    last_runs = {r.task: r for r in db.execute(select(last).where(last.c.n == 1))}
    next_runs = dict(db.execute(
        select(schedules.c.task, func.min(schedules.c.next_run_at)).group_by(schedules.c.task)
    ).tuples().all())
    watched_tasks = set(BUTTONS) | {b.queues for b in BUTTONS.values() if b.queues}
    active = dict(db.execute(
        select(jobs.c.task, func.count())
        .where(jobs.c.status.in_(ACTIVE), jobs.c.task.in_(watched_tasks)).group_by(jobs.c.task)
    ).tuples().all())
    # When the jobs a button queued are all held for later: the first's start.
    held = dict(db.execute(
        select(jobs.c.task, func.min(jobs.c.run_at))
        .where(jobs.c.status.in_(ACTIVE), jobs.c.task.in_(watched_tasks)).group_by(jobs.c.task)
        .having(func.max(jobs.c.status) == "pending", func.min(jobs.c.run_at) > func.now())
    ).tuples().all())
    # Not jobs held for later, such as tonight's episode pushes: the page
    # polls while this is true, and polling keeps the database awake.
    due = db.execute(select(jobs.c.id).where(or_(
        jobs.c.status == "running", and_(jobs.c.status == "pending", jobs.c.run_at <= func.now())
    )).limit(1)).first()
    return {
        "version": os.environ.get("RENDER_GIT_COMMIT"),
        "started_at": STARTED_AT,
        "queue_on": settings.RUN_JOB_QUEUE,
        # With the queue off, waiting jobs stay waiting: nothing to watch.
        "busy": settings.RUN_JOB_QUEUE and bool(due or active),
        "jobs": [
            {
                "task": task,
                "label": b.label,
                "description": b.description,
                "warning": b.warning,
                "off": _is_off(task),
                "active": active.get(task, 0),
                "queued_left": active.get(b.queues, 0) if b.queues else 0,
                "starts_at": held.get(b.queues) if b.queues else None,
                "last_run": {"ok": last_runs[task].status == "succeeded",
                             "finished_at": last_runs[task].finished_at} if task in last_runs else None,
                "next_run_at": next_runs.get(task),
            }
            for task, b in BUTTONS.items()
        ],
        "failed": _failed(db),
        "totals": [{"label": _label(t["task"]), **t} for t in job_history_service.totals(db, jobs)],
    }


def _failed(db: Session, limit: int = 50) -> list[dict]:
    rows = db.execute(
        select(jobs.c.id, jobs.c.task, jobs.c.args, jobs.c.last_error, jobs.c.finished_at)
        .where(jobs.c.status == "dead").order_by(jobs.c.finished_at.desc()).limit(limit)
    ).all()

    def names(model, column, ids):
        return dict(db.query(model.id, column).filter(model.id.in_(ids)).tuples().all()) if ids else {}

    def title_ids(kind):
        return {r.args.get("tmdb_id") for r in rows if r.args.get("kind") == kind} - {None}

    show_ids = {r.args.get("show_id") for r in rows} - {None}
    shows = names(Show, Show.name, show_ids | title_ids("tv"))
    movies = names(Movie, Movie.title, title_ids("movie"))
    users = names(User, User.username, {r.args.get("user_id") for r in rows} - {None})

    def about(args: dict) -> str | None:
        """Who or what the job was for."""
        parts = []
        if uid := args.get("user_id"):
            parts.append(f"@{users[uid]}" if users.get(uid) else uid)
        if sid := args.get("show_id"):
            parts.append(shows.get(sid) or f"show {sid}")
        if tid := args.get("tmdb_id"):
            kind = args.get("kind")
            parts.append((movies if kind == "movie" else shows).get(tid) or f"{kind} {tid}")
        return " · ".join(parts) or None

    return [
        {
            "id": r.id,
            "label": _label(r.task),
            "about": about(r.args),
            "error": (r.last_error or "")[:500],
            "finished_at": r.finished_at,
            "may_send": r.task not in SILENT_TASKS,
        }
        for r in rows
    ]


def search_shows(db: Session, name: str, limit: int = 8) -> list[dict]:
    """Shows someone tracks whose name contains this."""
    tracked = tracked_show_ids()
    rows = (
        db.query(Show.id, Show.name, Show.first_air_date)
        .filter(Show.id.in_(select(tracked.c.content_id)), Show.name.icontains(name, autoescape=True))
        .order_by(func.length(Show.name), Show.name).limit(limit)
    )
    return [{"id": i, "name": n, "year": d.year if d else None} for i, n, d in rows]
