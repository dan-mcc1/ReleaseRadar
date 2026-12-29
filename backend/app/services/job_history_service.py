"""How long finished jobs stay in the queue's jobs table, and the daily totals
that outlive them.

Refreshes queued by page views can finish by the thousand each day, so each
kind of job keeps only its latest successes. Failures, which are what gets
looked into, stay longer and aren't capped.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import case, delete, func, select, text, union_all
from sqlalchemy.orm import Session

from app.models.job_daily import JobDaily

EASTERN = ZoneInfo("America/New_York")

# A finished job's idempotency key goes with its row. That's safe: the longest
# window any key needs is a day, only refreshes a second run of which is
# harmless ever reach the cap, and a page refresh's key changes once it works.
KEEP_SUCCEEDED_FOR = timedelta(days=7)
KEEP_SUCCEEDED_PER_TASK = 5000
# Not capped: scripts/sync_shadow_report.py reads a full week of it.
UNCAPPED_TASK = "refresh_title"
KEEP_FAILED_FOR = timedelta(days=30)
KEEP_TOTALS_FOR = timedelta(days=365)

# One statement, so a job is counted exactly when it's deleted. The outer
# status check spares a failed job someone retries meanwhile.
_PURGE = text("""
    WITH ranked AS (
        SELECT id, task, status, finished_at,
               row_number() OVER (PARTITION BY task, status ORDER BY finished_at DESC, id DESC) AS n
        FROM jobs WHERE status IN ('succeeded', 'dead')
    ), gone AS (
        DELETE FROM jobs WHERE status IN ('succeeded', 'dead') AND id IN (
            SELECT id FROM ranked
            WHERE (status = 'succeeded' AND ((n > :per_task AND task <> :uncapped) OR finished_at < now() - :succeeded_for))
               OR (status = 'dead' AND finished_at < now() - :failed_for)
        )
        RETURNING task, status, finished_at
    ), counted AS (
        INSERT INTO job_daily (day, task, succeeded, failed)
        SELECT (finished_at AT TIME ZONE 'America/New_York')::date, task,
               count(*) FILTER (WHERE status = 'succeeded'), count(*) FILTER (WHERE status = 'dead')
        FROM gone GROUP BY 1, 2
        ON CONFLICT (day, task) DO UPDATE
        SET succeeded = job_daily.succeeded + EXCLUDED.succeeded,
            failed = job_daily.failed + EXCLUDED.failed
    )
    SELECT count(*) FROM gone
""")


def purge(db: Session) -> int:
    """Delete finished jobs past the limits above, adding them to the daily
    totals, and totals over a year old. Returns how many jobs. Commits."""
    deleted = db.execute(_PURGE, {
        "per_task": KEEP_SUCCEEDED_PER_TASK,
        "uncapped": UNCAPPED_TASK,
        "succeeded_for": KEEP_SUCCEEDED_FOR,
        "failed_for": KEEP_FAILED_FOR,
    }).scalar_one()
    db.execute(delete(JobDaily).where(JobDaily.day < datetime.now(EASTERN).date() - KEEP_TOTALS_FOR))
    db.commit()
    return deleted


def totals(db: Session, jobs, now: datetime | None = None) -> list[dict]:
    """Per kind of job, how many succeeded today, in 7 and in 30 days, and
    failed in 30 (days are Eastern and include today): the daily totals plus
    the rows still in jobs, the queue's table. Most first."""
    today = (now or datetime.now(EASTERN)).astimezone(EASTERN).date()
    since = {"today": today, "week": today - timedelta(days=6), "month": today - timedelta(days=29)}
    starts = {k: datetime.combine(d, time(), EASTERN) for k, d in since.items()}

    def tally(value, ok, column, bounds):
        return [func.sum(case((ok & (column >= bounds[k]), value), else_=0)) for k in since]

    live = select(
        jobs.c.task,
        *tally(1, jobs.c.status == "succeeded", jobs.c.finished_at, starts),
        func.sum(case((jobs.c.status == "dead", 1), else_=0)),
    ).where(jobs.c.status.in_(("succeeded", "dead")), jobs.c.finished_at >= starts["month"]).group_by(jobs.c.task)
    past = select(
        JobDaily.task,
        *tally(JobDaily.succeeded, JobDaily.task.isnot(None), JobDaily.day, since),
        func.sum(JobDaily.failed),
    ).where(JobDaily.day >= since["month"]).group_by(JobDaily.task)

    out: dict[str, list[int]] = {}
    # One statement, so a purge moving rows between the two isn't seen halfway.
    for task, *counts in db.execute(union_all(live, past)).tuples():
        out[task] = [a + b for a, b in zip(out.get(task, [0] * 4), counts)]
    return [
        {"task": task, "today": today_n, "week": week, "month": month, "failed": failed}
        for task, (today_n, week, month, failed) in sorted(out.items(), key=lambda x: (-x[1][2], x[0]))
    ]
