"""
The job queue end to end on a real Postgres: a schedule comes due, the
scheduler enqueues its job, and the worker runs it and marks it succeeded.

Skipped unless DURABLE_QUEUE_TEST_URL is set. Every table in that database
is dropped, so point it at a throwaway container, never at Neon:

    docker run -d --name rr-queue-test-pg -e POSTGRES_PASSWORD=pg -p 15432:5432 postgres:16
    $env:DURABLE_QUEUE_TEST_URL = "postgresql://postgres:pg@localhost:15432/postgres"
    python -m pytest tests/test_job_queue_postgres.py -v
"""

import importlib.util
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TEST_URL = os.environ.get("DURABLE_QUEUE_TEST_URL")
pytestmark = pytest.mark.skipif(
    not TEST_URL, reason="set DURABLE_QUEUE_TEST_URL to a throwaway Postgres"
)

QUEUE_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic" / "versions" / "7d1e4c2b9a50_add_durable_queue_tables.py"
)


@pytest.fixture
def pg_sessions(monkeypatch):
    """A fresh database at TEST_URL: the app's tables from the models, the
    queue's from their real migration. Yields a session factory for it."""
    import psycopg
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models  # noqa: F401 — registers all models with Base.metadata
    import app.jobs.catalog as catalog
    import app.jobs.maintenance as maintenance
    import app.jobs.notifications as notifications
    import app.jobs.shows as shows
    from app.db.base import Base

    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")

    engine = create_engine(TEST_URL)
    Base.metadata.create_all(engine)
    spec = importlib.util.spec_from_file_location("queue_migration", QUEUE_MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()

    # Any connection durable-queue opens without an explicit dsn lands here
    # too, never on a database named in a local .env.
    monkeypatch.setenv("DURABLE_QUEUE_DATABASE_URL", TEST_URL)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    for jobs_module in (catalog, maintenance, notifications, shows):
        monkeypatch.setattr(jobs_module, "SessionLocal", sessions)
    yield sessions
    engine.dispose()


def test_scheduled_cleanup_runs_through_the_queue(pg_sessions):
    import psycopg
    from durable_queue import wakeup
    from app.jobs import start_job_queue, stop_job_queue
    from app.models.activity import Activity
    from app.models.user import User

    with pg_sessions() as db:
        db.add(User(id="u1", username="alice", email="alice@test.com"))
        db.flush()
        db.add(Activity(
            user_id="u1", activity_type="watched", content_type="movie", content_id=1,
            created_at=datetime.now(timezone.utc) - timedelta(days=10),
        ))
        db.commit()

    row = None
    runner = start_job_queue(TEST_URL)
    try:
        with psycopg.connect(TEST_URL, autocommit=True) as conn:
            # Registered for the next top of the hour. Pull it into the past,
            # then wake the idle scheduler, which only hears this process.
            conn.execute(
                "UPDATE schedules SET next_run_at = now() - interval '1 minute'"
                " WHERE name = 'activity-cleanup'"
            )
            wakeup.wake()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                row = conn.execute(
                    "SELECT status, attempts, last_error FROM jobs"
                    " WHERE task = 'cleanup_activity'"
                ).fetchone()
                if row and row[0] in ("succeeded", "dead"):
                    break
                time.sleep(0.2)
    finally:
        stop_job_queue(runner)

    assert row is not None and row[0] == "succeeded", row
    with pg_sessions() as db:
        assert db.query(Activity).count() == 0


def test_show_refresh_fans_out_once_per_show(pg_sessions, monkeypatch):
    import psycopg
    from durable_queue import wakeup
    from app.jobs import start_job_queue, stop_job_queue
    from app.jobs.shows import dispatch_show_refreshes
    from app.models.show import Show
    from app.models.user import User
    from app.models.watchlist import Watchlist

    with pg_sessions() as db:
        db.add(User(id="u1", username="alice", email="alice@test.com"))
        db.add_all([
            Show(id=10, name="A", in_production=True, tracking_count=0),
            Show(id=11, name="B", in_production=True, tracking_count=0),
        ])
        db.flush()
        db.add_all([
            Watchlist(user_id="u1", content_type="tv", content_id=10),
            Watchlist(user_id="u1", content_type="tv", content_id=11),
        ])
        db.commit()
    # An empty TMDb answer makes each refresh a quick no-op.
    monkeypatch.setattr("app.services.episode_service.get", lambda path, params=None: {})

    def refresh_jobs(conn):
        return conn.execute(
            "SELECT status FROM jobs WHERE task = 'refresh_show'"
        ).fetchall()

    rows = []
    runner = start_job_queue(TEST_URL)
    try:
        with psycopg.connect(TEST_URL, autocommit=True) as conn:
            conn.execute(
                "UPDATE schedules SET next_run_at = now() - interval '1 minute'"
                " WHERE name = 'show-refresh'"
            )
            wakeup.wake()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                rows = refresh_jobs(conn)
                if len(rows) == 2 and all(r[0] in ("succeeded", "dead") for r in rows):
                    break
                time.sleep(0.2)

            # A second dispatch the same day (a retry, a late catch-up).
            dispatch_show_refreshes()
            again = refresh_jobs(conn)
    finally:
        stop_job_queue(runner)

    assert [r[0] for r in rows] == ["succeeded", "succeeded"], rows
    assert len(again) == 2


def test_episode_alert_jobs_wait_for_their_send_time(pg_sessions, monkeypatch):
    import psycopg
    from datetime import datetime, timedelta, timezone
    from app.jobs import notifications
    from app.services.episode_alert_service import PlannedAlert

    send_at = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
    alert = PlannedAlert(send_at=send_at, user_id="u1", show_id=10, episode_ids=(1,), lead=0)
    monkeypatch.setattr(notifications, "plan_episode_alerts", lambda db, start, end: [alert])

    notifications.dispatch_episode_alerts()

    with psycopg.connect(TEST_URL) as conn:
        rows = conn.execute(
            "SELECT status, run_at FROM jobs WHERE task = 'send_episode_alert'"
        ).fetchall()
    assert rows == [("pending", send_at)]


def test_admin_page_runs_and_retries_a_job(pg_sessions, monkeypatch):
    from app.config import settings
    from app.jobs import catalog, start_job_queue, stop_job_queue
    from app.services import admin_jobs_service as service

    monkeypatch.setattr(settings, "RUN_JOB_QUEUE", True)
    runs = []

    def flaky(db):
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("TMDb is down")

    monkeypatch.setattr(catalog, "daily_refresh", flaky)

    def row():
        with pg_sessions() as db:
            overview = service.overview(db)
        return next(j for j in overview["jobs"] if j["task"] == "sync_collections"), overview["failed"]

    def wait_for(done):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if done(*row()):
                return
            time.sleep(0.2)
        raise AssertionError(row())

    with pg_sessions() as db:
        assert service.run(db, "sync_collections") is True
        assert service.run(db, "sync_collections") is False
        # Out of attempts on the first failure.
        db.execute(service.jobs.update().values(attempts=4))
        db.commit()

    runner = start_job_queue(TEST_URL)
    try:
        wait_for(lambda job, failed: failed)
        job, failed = row()
        assert job["last_run"]["ok"] is False and job["next_run_at"] and "TMDb is down" in failed[0]["error"]
        with pg_sessions() as db:
            assert service.retry(db, failed[0]["id"]) is True
        wait_for(lambda job, failed: not failed and job["last_run"] and job["last_run"]["ok"])
    finally:
        stop_job_queue(runner)


def test_purge_caps_successes_and_keeps_daily_totals(pg_sessions, monkeypatch):
    from sqlalchemy import text
    from app.models.job_daily import JobDaily
    from app.services import job_history_service as history
    from app.services.admin_jobs_service import jobs

    monkeypatch.setattr(history, "KEEP_SUCCEEDED_PER_TASK", 3)
    with pg_sessions() as db:
        for task, status, count, step in [
            ("refresh_title_doc", "succeeded", 10, "1 minute"),  # the latest 3 stay
            ("refresh_title", "succeeded", 5, "1 day"),  # not capped
            ("send_digest", "succeeded", 2, "5 days"),  # the 10-day-old one goes
            ("send_digest", "dead", 4, "10 days"),  # those 30 and 40 days old go
        ]:
            db.execute(text("INSERT INTO jobs (task, status, finished_at) SELECT :task, :status, "
                            "now() - n * CAST(:step AS interval) FROM generate_series(1, :count) n"),
                       {"task": task, "status": status, "count": count, "step": step})
        db.execute(text("INSERT INTO jobs (task) VALUES ('refresh_title_doc')"))
        db.commit()

        before = history.totals(db, jobs)
        assert history.purge(db) == 7 + 1 + 2
        assert history.purge(db) == 0
        left = db.execute(text("SELECT task, status, count(*) FROM jobs GROUP BY 1, 2 ORDER BY 1, 2")).tuples().all()
        assert left == [("refresh_title", "succeeded", 5), ("refresh_title_doc", "pending", 1), ("refresh_title_doc", "succeeded", 3),
                        ("send_digest", "dead", 2), ("send_digest", "succeeded", 1)]
        assert history.totals(db, jobs) == before
        assert sum(d.succeeded for d in db.query(JobDaily)) == 8
