"""The admin Jobs page: what it lists, runs, retries and refuses. The queue's
tables are made here on SQLite; test_job_queue_postgres.py runs and retries a
job through the real queue."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, select

from app.config import settings
from app.models.show import Show
from app.models.user import User
from app.models.watchlist import Watchlist
from app.services import admin_jobs_service as service
from tests.conftest import engine, make_client

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def queue(monkeypatch):
    service._queue.create_all(engine)
    monkeypatch.setattr(settings, "RUN_JOB_QUEUE", True)
    monkeypatch.setattr(settings, "TITLE_SYNC_ENABLED", True)
    monkeypatch.setattr(service, "enqueue", lambda db, task, args: add_job(db, task, args))
    yield
    service._queue.drop_all(engine)


def add_job(db, task, args=None, status="pending", **fields):
    values = {"task": task, "args": args or {}, "status": status, "run_at": NOW - timedelta(minutes=1),
              "attempts": 0, "recoveries": 0, **fields}
    job_id = db.execute(insert(service.jobs).values(**values)).inserted_primary_key[0]
    db.commit()
    return job_id


@pytest.fixture
def admin(db):
    db.add(User(id="boss", username="boss", subscription_tier="admin"))
    db.add_all([Show(id=7, name="The Bear", first_air_date=date(2022, 6, 23)),
                Show(id=8, name="Bear 100%"), Show(id=9, name="Bearly Tracked")])
    db.flush()
    db.add_all([Watchlist(user_id="boss", content_type="tv", content_id=i) for i in (7, 8)])
    db.commit()
    return make_client("boss")


def queued(db):
    return [tuple(r) for r in db.execute(select(service.jobs.c.task, service.jobs.c.args))]


def run(admin, task, **body):
    return admin.post("/admin/jobs/run", json={"task": task, **body})


@pytest.mark.parametrize("method, path", [
    ("get", "/admin/jobs"), ("get", "/admin/jobs/shows?search=a"),
    ("post", "/admin/jobs/run"), ("post", "/admin/jobs/1/retry")])
def test_admins_only(client, seed_users, method, path):
    kwargs = {"json": {"task": "sync_titles"}} if method == "post" else {}
    assert getattr(client, method)(path, **kwargs).status_code == 403


def test_every_button_is_a_real_job():
    import app.jobs  # noqa: F401 - registers the tasks
    from durable_queue.registry import get_task

    for task in {*service.BUTTONS, *service.SILENT_TASKS,
                 *(b.queues for b in service.BUTTONS.values() if b.queues)}:
        assert get_task(task)


def test_runs_once_while_active(admin, db):
    assert run(admin, "refresh_title_recommendations").json() == {"queued": True}
    assert run(admin, "refresh_title_recommendations").json() == {"queued": False}
    assert queued(db) == [("refresh_title_recommendations", {})]


def test_one_show_at_a_time(admin, db):
    assert run(admin, "refresh_show", show_id=7).json()["queued"]
    assert not run(admin, "refresh_show", show_id=7).json()["queued"]
    assert run(admin, "refresh_show", show_id=8).json()["queued"]
    assert run(admin, "refresh_show").status_code == 409
    assert run(admin, "refresh_show", show_id=404).status_code == 409


def test_refresh_all_waits_for_the_last_one_to_finish(admin, db):
    job = add_job(db, "refresh_show", {"show_id": 7}, status="running")
    assert not run(admin, "dispatch_show_refreshes").json()["queued"]
    db.execute(service.jobs.update().where(service.jobs.c.id == job).values(status="succeeded"))
    db.commit()
    assert run(admin, "dispatch_show_refreshes").json()["queued"]
    assert queued(db)[-1][1]["run"]


@pytest.mark.parametrize("task", ["send_digest", "prune_cache", "nonsense"])
def test_other_jobs_are_refused(admin, db, task):
    assert run(admin, task).status_code == 409
    assert queued(db) == []


def test_queue_off(admin, db, monkeypatch):
    monkeypatch.setattr(settings, "RUN_JOB_QUEUE", False)
    job = add_job(db, "sync_titles", status="dead", finished_at=NOW)
    add_job(db, "refresh_streaming")
    got = admin.get("/admin/jobs").json()
    assert (got["queue_on"], got["busy"]) == (False, False)
    assert run(admin, "refresh_title_recommendations").status_code == 409
    assert admin.post(f"/admin/jobs/{job}/retry").status_code == 409


def test_title_sync_off(admin, monkeypatch):
    monkeypatch.setattr(settings, "TITLE_SYNC_ENABLED", False)
    off = {j["task"] for j in admin.get("/admin/jobs").json()["jobs"] if j["off"]}
    assert off == {"sync_titles", "sync_changes"}
    assert run(admin, "sync_titles").status_code == 409


def test_overview(admin, db, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abc123")
    add_job(db, "sync_collections", status="dead", finished_at=NOW - timedelta(days=2))
    add_job(db, "sync_collections", status="succeeded", finished_at=NOW - timedelta(days=1))
    add_job(db, "refresh_show", {"show_id": 7}, status="running")
    db.execute(insert(service.schedules).values(
        name="collections-sync", task="sync_collections", next_run_at=NOW + timedelta(hours=3)))
    db.commit()
    got = admin.get("/admin/jobs").json()
    by_task = {j["task"]: j for j in got["jobs"]}
    assert (got["version"], got["queue_on"], got["busy"]) == ("abc123", True, True)
    assert by_task["sync_collections"]["last_run"]["ok"] is True
    assert by_task["sync_collections"]["next_run_at"]
    assert by_task["refresh_title_recommendations"]["last_run"] is None
    assert by_task["refresh_show"]["active"] == by_task["dispatch_show_refreshes"]["queued_left"] == 1


def test_queued_jobs_waiting_to_start_say_when(admin, db):
    def row():
        got = admin.get("/admin/jobs").json()
        return got["busy"], next(j for j in got["jobs"] if j["task"] == "sync_titles")

    assert row()[1]["starts_at"] is None
    start = NOW + timedelta(minutes=5)
    for i in range(2):
        add_job(db, "refresh_title", {"kind": "tv", "tmdb_id": i}, run_at=start + timedelta(minutes=i))
    busy, job = row()
    # Still busy, so the page keeps checking until they start.
    assert busy and job["queued_left"] == 2
    assert datetime.fromisoformat(job["starts_at"]).replace(tzinfo=None) == start.replace(tzinfo=None)
    add_job(db, "refresh_title", {"kind": "tv", "tmdb_id": 9}, status="running")
    assert row()[1]["starts_at"] is None


def test_totals_add_kept_jobs_to_the_daily_counts(admin, db):
    from app.models.job_daily import JobDaily
    from app.services.job_history_service import EASTERN, totals

    now = datetime(2026, 12, 20, 12, tzinfo=EASTERN)
    for days, status in [(0, "succeeded"), (6, "succeeded"), (7, "succeeded"), (29, "dead"), (30, "succeeded")]:
        add_job(db, "refresh_title_doc", status=status, finished_at=now - timedelta(days=days))
    add_job(db, "refresh_title_doc")
    db.add_all([JobDaily(day=(now - timedelta(days=d)).date(), task=t, succeeded=n, failed=1) for d, t, n in [
        (0, "refresh_title_doc", 100), (6, "refresh_title_doc", 1000), (30, "refresh_title_doc", 5), (8, "send_digest", 4)]])
    db.commit()
    assert totals(db, service.jobs, now) == [
        {"task": "refresh_title_doc", "today": 101, "week": 1102, "month": 1103, "failed": 3},
        {"task": "send_digest", "today": 0, "week": 0, "month": 4, "failed": 1},
    ]
    assert admin.get("/admin/jobs").json()["totals"] is not None


def test_a_push_held_for_tonight_is_not_busy(admin, db):
    add_job(db, "send_episode_alert", run_at=NOW + timedelta(hours=5))
    assert admin.get("/admin/jobs").json()["busy"] is False


def test_failed_jobs_say_what_they_were_for(admin, db):
    for i, (task, args) in enumerate([
        ("refresh_show", {"show_id": 7}),
        ("send_digest", {"user_id": "boss", "digest_date": "2026-12-28"}),
        ("refresh_title", {"kind": "movie", "tmdb_id": 55}),
        ("prune_cache", {}),
    ]):
        add_job(db, task, args, status="dead", last_error="boom", finished_at=NOW - timedelta(hours=i))
    failed = admin.get("/admin/jobs").json()["failed"]
    assert [(f["label"], f["about"], f["may_send"]) for f in failed] == [
        ("Refresh one show", "The Bear", True), ("Send digest", "@boss", True),
        ("Refresh title", "movie 55", False), ("Prune cache", None, False)]


def test_retry(admin, db):
    job = add_job(db, "refresh_show", {"show_id": 7}, status="dead", attempts=5, finished_at=NOW)
    assert admin.post(f"/admin/jobs/{job}/retry").json() == {"queued": True}
    row = db.execute(select(service.jobs).where(service.jobs.c.id == job)).one()
    assert (row.status, row.attempts, row.finished_at) == ("pending", 0, None)
    assert admin.post(f"/admin/jobs/{job}/retry").json() == {"queued": False}


@pytest.mark.parametrize("task, args, other_args, queued", [
    ("refresh_streaming", {}, {}, False),
    ("refresh_show", {"show_id": 7}, {"show_id": 7}, False),
    ("refresh_show", {"show_id": 7}, {"show_id": 8}, True),
    ("send_digest", {"user_id": "a"}, {"user_id": "b"}, True),
])
def test_retry_waits_for_the_same_job(admin, db, task, args, other_args, queued):
    job = add_job(db, task, args, status="dead", finished_at=NOW)
    add_job(db, task, other_args)
    assert admin.post(f"/admin/jobs/{job}/retry").json() == {"queued": queued}


def test_show_search_finds_tracked_shows_only(admin):
    def names(q):
        return [s["name"] for s in admin.get("/admin/jobs/shows", params={"search": q}).json()]

    assert names("bear") == ["The Bear", "Bear 100%"]
    assert names("0%") == ["Bear 100%"]
    assert names("e%r") == []
