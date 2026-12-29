"""Admin usage figures: visits, active days, statuses and the endpoints."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.episode_watched import EpisodeWatched
from app.models.movie import Movie
from app.models.show import Show
from app.models.user import User
from app.models.user_visit import UserVisit
from app.models.watched import Watched
from app.models.watchlist import Watchlist
from app.services import usage_service
from tests.conftest import make_client

# Monday 2026-12-28, 3pm Eastern.
NOW = datetime(2026, 12, 28, 20, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 28)


@pytest.fixture(autouse=True)
def fresh_visit_cache():
    usage_service._recent_visits.clear()


@pytest.fixture
def person(db):
    def make(uid="p1", joined_days_ago=30, **fields):
        user = User(id=uid, username=uid, created_at=NOW - timedelta(days=joined_days_ago), **fields)
        db.add(user)
        db.commit()
        return user
    return make


def add_movie(db, uid, at, content_id=1):
    db.add(Watchlist(user_id=uid, content_type="movie", content_id=content_id, added_at=at))
    db.commit()


def usage_of(db, user):
    return usage_service.usage_by_user(db, [user], NOW)[user.id]


class TestRecordVisit:
    def test_one_row_per_day_however_many_requests(self, db, person):
        person()
        usage_service.record_visit("p1")
        usage_service.record_visit("p1")
        usage_service._recent_visits.clear()  # as after a restart
        usage_service.record_visit("p1")
        assert db.query(UserVisit).count() == 1

    def test_failure_is_swallowed(self):
        with patch.object(usage_service.db_session, "SessionLocal", side_effect=RuntimeError("down")):
            usage_service.record_visit("p1")

    @pytest.mark.parametrize("known, visits", [(True, 1), (False, 0)])
    def test_signed_in_request_records_it_once_the_account_exists(self, db, person, known, visits):
        from app.dependencies import auth

        if known:
            person()
        request = SimpleNamespace(state=SimpleNamespace())
        with patch.object(auth, "verify_token", return_value={"uid": "p1"}):
            auth.get_token_claims(request, SimpleNamespace(credentials="t"), db)
        assert db.query(UserVisit).count() == visits

    def test_deleting_the_account_removes_them(self, db, person):
        from app.services.account_service import delete_user_data

        person()
        usage_service.record_visit("p1")
        delete_user_data(db, "p1")
        assert db.query(UserVisit).count() == 0


class TestUsage:
    def test_status_using(self, db, person):
        user = person()
        add_movie(db, "p1", NOW - timedelta(days=20), 1)
        add_movie(db, "p1", NOW - timedelta(days=13), 2)
        u = usage_of(db, user)
        assert (u.status(TODAY), u.actions, len(u.days)) == ("using", 2, 2)

    def test_visits_alone_count(self, db, person):
        user = person()
        db.add_all([UserVisit(user_id="p1", day=TODAY - timedelta(days=d)) for d in (0, 1)])
        db.commit()
        u = usage_of(db, user)
        assert (u.status(TODAY), u.actions, u.last_active) == ("using", 0, TODAY)

    def test_status_new(self, db, person):
        user = person(joined_days_ago=6)
        add_movie(db, "p1", NOW - timedelta(days=6))
        assert usage_of(db, user).status(TODAY) == "new"

    def test_status_never_started(self, db, person):
        user = person()
        assert usage_of(db, user).status(TODAY) == "never_started"
        db.add(UserVisit(user_id="p1", day=TODAY - timedelta(days=30)))  # the day they joined
        db.commit()
        assert usage_of(db, user).status(TODAY) == "never_started"

    @pytest.mark.parametrize("days_ago", [[30], [20, 14]])
    def test_status_quiet(self, db, person, days_ago):
        user = person()
        for i, d in enumerate(days_ago):
            add_movie(db, "p1", NOW - timedelta(days=d), i)
        assert usage_of(db, user).status(TODAY) == "quiet"

    def test_late_evening_counts_on_the_eastern_day(self, db, person):
        user = person()
        add_movie(db, "p1", datetime(2026, 12, 21, 3, 30, tzinfo=timezone.utc))  # 10:30pm on the 20th
        assert usage_of(db, user).days == {date(2026, 12, 20)}

    def test_imported_and_future_dates_are_not_active_days(self, db, person):
        user = person()
        add_movie(db, "p1", NOW - timedelta(days=900), 1)
        add_movie(db, "p1", NOW + timedelta(days=3), 2)
        u = usage_of(db, user)
        assert (u.actions, u.days) == (2, set())

    def test_show_put_back_by_a_refresh_is_not_the_person(self, db, person):
        user = person()
        db.add(Watchlist(user_id="p1", content_type="tv", content_id=5, added_at=NOW, added_by_job=True))
        db.commit()
        assert usage_of(db, user).actions == 0
        assert usage_service.recent_actions(db, "p1") == []
        # At 3am, when the nightly job runs, but added by the person.
        db.add(Watchlist(user_id="p1", content_type="tv", content_id=6,
                         added_at=datetime(2026, 12, 22, 8, 0, 6, tzinfo=timezone.utc)))
        db.commit()
        assert usage_of(db, user).actions == 1

    def test_summary_leaves_out_admins_and_excluded(self, db, person):
        person("p1")
        person("boss", subscription_tier="admin")
        person("dad", exclude_from_stats=True)
        person("lurker")
        for uid in ("p1", "boss", "dad"):
            add_movie(db, uid, NOW - timedelta(days=1))
        assert usage_service.usage_summary(db, NOW) == {
            "real_users": 2, "used_this_week": 1, "came_back": 1, "never_added": 1,
            "visits_since": None,
        }

    def test_action_counts(self, db, person):
        person()
        for i, d in enumerate((1, 20, 60)):
            add_movie(db, "p1", NOW - timedelta(days=d), i)
        assert usage_service.action_counts(db, NOW) == {"total": 3, "last_7d": 1, "last_30d": 2}

    def test_history_groups_a_days_episodes(self, db, person):
        person()
        db.add_all([Show(id=7, name="The Bear"), Movie(id=8, title="Heat")])
        db.flush()
        for n in range(1, 7):
            db.add(EpisodeWatched(user_id="p1", show_id=7, season_number=1, episode_number=n,
                                  watched_at=NOW - timedelta(minutes=n)))
        db.add(EpisodeWatched(user_id="p1", show_id=7, season_number=1, episode_number=9,
                              watched_at=NOW - timedelta(days=2)))
        db.add(Watched(user_id="p1", content_type="movie", content_id=8, watched_at=NOW))
        db.commit()
        got = usage_service.recent_actions(db, "p1")
        assert [(e["kind"], e["title"], e["count"]) for e in got] == [
            ("watched", "Heat", 1), ("episode", "The Bear", 6), ("episode", "The Bear", 1)]
        assert len(usage_service.recent_actions(db, "p1", limit=1)) == 1

    def test_history_reaches_past_a_long_show(self, db, person):
        person()
        db.add(Show(id=7, name="The Simpsons"))
        db.flush()
        db.add_all([EpisodeWatched(user_id="p1", show_id=7, season_number=1, episode_number=n,
                                   watched_at=NOW) for n in range(1, 1201)])
        add_movie(db, "p1", NOW - timedelta(days=1))
        got = usage_service.recent_actions(db, "p1")
        assert [(e["kind"], e["count"]) for e in got] == [("episode", 1200), ("watchlist", 1)]


class TestEndpoints:
    @pytest.fixture
    def admin(self, person):
        person("boss", joined_days_ago=100, subscription_tier="admin")
        return make_client("boss")

    @pytest.mark.parametrize("method, path", [
        ("get", "/admin/usage"), ("get", "/admin/users/x/activity"), ("post", "/admin/users/x/exclude")])
    def test_admins_only(self, client, seed_users, method, path):
        kwargs = {"json": {"excluded": True}} if method == "post" else {}
        assert getattr(client, method)(path, **kwargs).status_code == 403

    def test_sort_by_last_active(self, admin, db, person):
        real_now = datetime.now(timezone.utc)
        for uid, joined, active in (("old", 50, 1), ("recent", 10, None), ("mid", 30, 5)):
            db.add(User(id=uid, username=uid, created_at=real_now - timedelta(days=joined)))
            db.commit()
            if active:
                add_movie(db, uid, real_now - timedelta(days=active))

        def order(sort):
            users = admin.get(f"/admin/users?sort={sort}").json()["users"]
            return [u["id"] for u in users if u["id"] != "boss"]

        assert order("joined") == ["recent", "mid", "old"]
        assert order("last_active") == ["old", "mid", "recent"]
        page = admin.get("/admin/users?sort=last_active&skip=1&limit=1").json()
        assert [u["id"] for u in page["users"]] == ["mid"] and page["total"] == 4

    def test_exclude_and_count_again(self, admin, person):
        person("dad")
        assert admin.get("/admin/usage").json()["real_users"] == 1
        assert admin.post("/admin/users/dad/exclude", json={"excluded": True}).status_code == 200
        assert admin.get("/admin/usage").json()["real_users"] == 0
        users = {u["id"]: u["excluded"] for u in admin.get("/admin/users").json()["users"]}
        assert users == {"dad": True, "boss": True}
        admin.post("/admin/users/dad/exclude", json={"excluded": False})
        assert admin.get("/admin/usage").json()["real_users"] == 1

    def test_activity(self, admin, db, person):
        person()
        db.add(UserVisit(user_id="p1", day=TODAY))
        add_movie(db, "p1", NOW)
        record = SimpleNamespace(email="p@test.com", email_verified=False,
                                 provider_data=[SimpleNamespace(provider_id="google.com")])
        with patch("app.routers.admin.auth.get_user", return_value=record):
            got = admin.get("/admin/users/p1/activity").json()
        assert got["sign_in"] == {"providers": ["google.com"], "email": "p@test.com",
                                  "email_verified": False}
        assert got["visits"] == ["2026-12-28"] and got["actions"][0]["kind"] == "watchlist"

    def test_activity_without_firebase(self, admin, person):
        person()
        with patch("app.routers.admin.auth.get_user", side_effect=RuntimeError("down")):
            r = admin.get("/admin/users/p1/activity")
        assert r.status_code == 200 and r.json()["sign_in"] is None
        assert admin.get("/admin/users/nobody/activity").status_code == 404
