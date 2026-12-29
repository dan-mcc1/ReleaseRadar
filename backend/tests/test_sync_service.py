"""The title sync engine (shadow): tiers, due times, the change feed, and the
events one refresh records against the last."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

from app.models.title_doc import TitleDoc
from app.models.title_sync import SyncCursor, TitleEvent, TitleSync
from app.services import sync_service

GET = "app.services.sync_service.get"
ENQUEUE = "app.services.sync_service.enqueue_many"
TODAY = date.today()


def _days(n: int) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


def _show(seasons=2, status="Returning Series", providers=(8,), trailers=(), eps=None, **extra):
    """A /tv payload with the last two seasons appended."""
    payload = {
        "id": 1396, "name": "Show", "status": status, "in_production": status == "Returning Series",
        "first_air_date": "2008-01-20", "vote_average": 8.9, "vote_count": 100,
        "seasons": [{"season_number": n, "air_date": f"20{10 + n}-01-01", "id": 100 + n}
                    for n in range(0, seasons + 1)],
        "watch/providers": {"results": {"US": {"flatrate": [
            {"provider_id": p, "provider_name": f"P{p}", "logo_path": "/p.png"} for p in providers]}}},
        "videos": {"results": [{"key": k, "name": k, "type": "Trailer", "official": True,
                                "site": "YouTube"} for k in trailers]},
        "images": {"logos": []},
        **extra,
    }
    eps = eps or {}
    for n in range(max(1, seasons - 1), seasons + 1):
        payload[f"season/{n}"] = {"id": 100 + n, "season_number": n, "episodes": [
            {"season_number": n, "episode_number": e, "air_date": eps.get(f"{n}:{e}", f"20{10 + n}-01-0{e}"),
             "crew": [], "guest_stars": []} for e in (1, 2)]}
    return payload


def _movie(**extra):
    return {"id": 42, "title": "Dune", "status": "Post Production", "release_date": _days(60),
            "vote_average": 0, "vote_count": 0, "images": {"logos": []},
            "watch/providers": {"results": {}}, "videos": {"results": []}, **extra}


def _track(db, kind="tv", cid=1396, table="watchlist"):
    from app.models.currently_watching import CurrentlyWatching
    from app.models.user import User
    from app.models.watched import Watched
    from app.models.watchlist import Watchlist

    if db.get(User, "u1") is None:
        db.add(User(id="u1", username="u1", email="u1@test.com"))
    model = {"watchlist": Watchlist, "watched": Watched, "current": CurrentlyWatching}[table]
    db.add(model(user_id="u1", content_type=kind, content_id=cid))
    db.commit()


def _sync_row(db, kind="tv", tid=1396, tier=sync_service.TIER_A, facts=None):
    db.add(TitleSync(kind=kind, tmdb_id=tid, tier=tier,
                     next_refresh_at=datetime.now(timezone.utc), facts=facts))
    db.commit()


def _refresh(db, payload, kind="tv", tid=1396):
    with patch(GET, return_value=payload):
        return sync_service.refresh_title(db, kind, tid)


def _events(db):
    return [(e.type, e.payload) for e in db.query(TitleEvent).order_by(TitleEvent.id)]


class TestTiers:
    def test_watchlist_is_a_and_finished_watched_is_b(self, db):
        from app.models.show import Show

        db.add(Show(id=1, name="Ended", in_production=False))
        db.add(Show(id=2, name="Airing", in_production=True))
        db.commit()
        _track(db, "movie", 42, "watchlist")
        _track(db, "tv", 1, "watched")
        _track(db, "tv", 2, "watched")
        _track(db, "movie", 7, "watched")
        _track(db, "tv", 3, "current")
        _track(db, "tv", 4, "watched")  # not cached yet: counts as airing
        assert sync_service.tracked_tiers(db) == {
            ("movie", 42): 1, ("tv", 1): 2, ("tv", 2): 1, ("movie", 7): 2, ("tv", 3): 1, ("tv", 4): 1,
        }

    def test_reconcile_adds_retiers_and_drops(self, db):
        from app.models.watchlist import Watchlist

        _track(db, "movie", 42, "watched")
        _track(db, "tv", 9, "watchlist")
        now = datetime.now(timezone.utc)
        assert sync_service.reconcile(db, now) == (2, 0)
        db.commit()
        assert db.get(TitleSync, ("movie", 42)).tier == 2

        later = now + timedelta(days=40)
        db.get(TitleSync, ("movie", 42)).next_refresh_at = later
        _track(db, "movie", 42, "watchlist")
        db.query(Watchlist).filter_by(content_id=9).delete()
        db.commit()
        assert sync_service.reconcile(db, now) == (0, 1)
        db.commit()
        row = db.get(TitleSync, ("movie", 42))
        assert row.tier == 1
        # Moving up to A makes it due within a day.
        assert sync_service._aware(row.next_refresh_at) <= now + timedelta(hours=24, seconds=1)
        assert db.get(TitleSync, ("tv", 9)) is None

    def test_queue_due_queues_a_first_with_daily_keys(self, db):
        now = datetime.now(timezone.utc)
        db.add_all([
            TitleSync(kind="movie", tmdb_id=1, tier=2, next_refresh_at=now - timedelta(hours=5)),
            TitleSync(kind="tv", tmdb_id=2, tier=1, next_refresh_at=now - timedelta(hours=1)),
            TitleSync(kind="tv", tmdb_id=3, tier=1, next_refresh_at=now + timedelta(hours=1)),
        ])
        db.commit()
        with patch(ENQUEUE) as enqueue:
            assert sync_service.queue_due(db, now) == 2
        _, task, args = enqueue.call_args.args
        assert task == "refresh_title"
        assert args == [{"kind": "tv", "tmdb_id": 2}, {"kind": "movie", "tmdb_id": 1}]
        assert enqueue.call_args.kwargs["run_ats"] == [now + sync_service.START_AFTER] * 2
        # Leased: the next run doesn't queue them again.
        assert sync_service._aware(db.get(TitleSync, ("tv", 2)).next_refresh_at) == now + sync_service.LEASE
        with patch(ENQUEUE) as enqueue:
            assert sync_service.queue_due(db, now + timedelta(minutes=30)) == 0
        enqueue.assert_not_called()


class TestRefresh:
    def test_first_refresh_is_a_baseline(self, db):
        _sync_row(db)
        assert _refresh(db, _show(trailers=("t1",))) == []
        row = db.get(TitleSync, ("tv", 1396))
        assert row.facts["providers"] == {"8": "Netflix"}  # canonical names
        assert row.facts["fetched_seasons"] == [1, 2]
        assert _events(db) == []

    def test_one_call_when_the_seasons_are_known(self, db):
        _sync_row(db)
        _refresh(db, _show())
        with patch(GET, return_value=_show()) as get:
            sync_service.refresh_title(db, "tv", 1396)
        get.assert_called_once()
        assert "season/2" in get.call_args.kwargs["params"]["append_to_response"]

    def test_a_new_season_costs_a_second_call(self, db):
        _sync_row(db)
        _refresh(db, _show(seasons=2))
        first = _show(seasons=3)
        first.pop("season/3")
        extra = {"season/3": _show(seasons=3)["season/3"]}
        with patch(GET, side_effect=[first, extra]) as get:
            types = sync_service.refresh_title(db, "tv", 1396)
        assert get.call_count == 2
        assert get.call_args.kwargs["params"]["append_to_response"] == "season/3"
        assert "season_added" in types
        assert db.get(TitleSync, ("tv", 1396)).facts["fetched_seasons"] == [2, 3]

    def test_events(self, db):
        _sync_row(db)
        _refresh(db, _show(providers=(8, 337), trailers=("t1",)))
        later = _show(status="Ended", providers=(8, 384), trailers=("t1", "t2"),
                      eps={"2:2": "2030-05-05"})
        later["season/2"]["episodes"].append(
            {"season_number": 2, "episode_number": 3, "air_date": "2030-05-12"})
        later["seasons"][2]["air_date"] = "2031-01-01"
        _refresh(db, later)
        events = dict(_events(db))
        assert events["status_changed"] == {"from": "Returning Series", "to": "Ended"}
        assert events["providers_changed"] == {
            "added": [{"id": 384, "name": "Max"}], "removed": [{"id": 337, "name": "P337"}]}
        assert events["trailer_added"]["videos"] == [{"key": "t2", "name": "t2"}]
        assert events["trailer_added"]["upcoming"] is False  # ended shows never alert
        assert events["season_air_date_changed"] == {"season": 2, "from": "2012-01-01", "to": "2031-01-01"}
        assert events["episode_added"] == {"season": 2, "episode": 3, "air_date": "2030-05-12"}
        assert events["episode_air_date_changed"] == {
            "season": 2, "episode": 2, "from": "2012-01-02", "to": "2030-05-05"}

    def test_provider_variants_are_not_a_change(self, db):
        _sync_row(db)
        _refresh(db, _show(providers=(8,)))
        _refresh(db, _show(providers=(8, 1796)))  # Netflix with ads → Netflix
        assert _events(db) == []

    def test_movie_events(self, db):
        _sync_row(db, "movie", 42)
        _refresh(db, _movie(), "movie", 42)
        _refresh(db, _movie(release_date=_days(30), videos={"results": [
            {"key": "k", "name": "Trailer 1", "type": "Trailer", "official": True}]}), "movie", 42)
        events = dict(_events(db))
        assert events["release_date_changed"] == {"from": _days(60), "to": _days(30)}
        assert events["trailer_added"]["upcoming"] is True

    def test_unofficial_and_teaser_videos_are_ignored(self, db):
        _sync_row(db, "movie", 42)
        _refresh(db, _movie(), "movie", 42)
        _refresh(db, _movie(videos={"results": [
            {"key": "a", "type": "Teaser", "official": True},
            {"key": "b", "type": "Trailer", "official": False}]}), "movie", 42)
        assert _events(db) == []

    def test_stores_the_pages(self, db):
        _sync_row(db)
        _refresh(db, _show())
        show_doc = db.get(TitleDoc, ("tv", 1396)).doc
        assert not any(k.startswith("season/") for k in show_doc)
        season_doc = db.get(TitleDoc, ("season:2", 1396)).doc
        assert "crew" not in season_doc["episodes"][0]

    def test_change_feed_mark_during_a_refresh_is_kept(self, db):
        _sync_row(db)
        _refresh(db, _show())
        db.get(TitleSync, ("tv", 1396)).next_refresh_at = datetime.now(timezone.utc) + timedelta(hours=6)
        db.commit()

        marked = []

        def fetch_while_marked(path, params):
            marked.append(datetime.now(timezone.utc))
            db.execute(TitleSync.__table__.update().values(next_refresh_at=marked[0]))
            db.commit()
            return _show()

        with patch(GET, side_effect=fetch_while_marked):
            sync_service.refresh_title(db, "tv", 1396)
        row = db.get(TitleSync, ("tv", 1396))
        assert sync_service._aware(row.next_refresh_at) == marked[0]

    def test_ad_tier_listing_is_not_leaving(self, db):
        """As the streaming alerts count it: a service listed only under "ads"
        for a while hasn't left, and its return isn't news."""
        _sync_row(db)
        _refresh(db, _show(providers=(386,)))
        ads_only = _show(providers=())
        ads_only["watch/providers"]["results"]["US"]["ads"] = [
            {"provider_id": 386, "provider_name": "Peacock", "logo_path": "/p.png"}]
        _refresh(db, ads_only)
        _refresh(db, _show(providers=(386,)))
        assert _events(db) == []
        _refresh(db, _show(providers=()))  # gone from both lists
        assert [t for t, _ in _events(db)] == ["providers_changed"]

    def test_specials_and_blank_dates_raise_nothing(self, db):
        _sync_row(db)
        first = _show()
        first["seasons"] = [s for s in first["seasons"] if s["season_number"] > 0]
        first["season/2"]["episodes"][0]["air_date"] = ""
        _refresh(db, first)
        later = _show()  # specials season appears, blank date now null
        later["season/2"]["episodes"][0]["air_date"] = None
        _refresh(db, later)
        assert _events(db) == []

    def test_unchanged_doc_is_not_rewritten(self, db):
        _sync_row(db)
        _refresh(db, _show())
        stored = db.get(TitleDoc, ("tv", 1396))
        changed_at = stored.changed_at
        _refresh(db, _show())
        db.expire_all()
        assert db.get(TitleDoc, ("tv", 1396)).changed_at == changed_at

    def test_does_not_touch_the_old_jobs_tables(self, db):
        from app.models.episode import Episode
        from app.models.provider import ShowProvider
        from app.models.show import Show
        from app.models.show_video import ShowVideo

        _sync_row(db)
        _refresh(db, _show(trailers=("t1",)))
        _refresh(db, _show(providers=(8, 337), trailers=("t1", "t2")))
        assert db.query(Show).count() == db.query(Episode).count() == 0
        assert db.query(ShowProvider).count() == db.query(ShowVideo).count() == 0

    def test_next_due(self, db):
        _sync_row(db)
        _refresh(db, _show())
        row = db.get(TitleSync, ("tv", 1396))
        gap = sync_service._aware(row.next_refresh_at) - sync_service._aware(row.synced_at)
        assert gap == timedelta(hours=24)

        _refresh(db, _show(eps={"2:2": _days(1)}))
        row = db.get(TitleSync, ("tv", 1396))
        gap = sync_service._aware(row.next_refresh_at) - sync_service._aware(row.synced_at)
        assert gap == timedelta(hours=6)

        row.tier = sync_service.TIER_B
        db.commit()
        _refresh(db, _show())
        row = db.get(TitleSync, ("tv", 1396))
        gap = sync_service._aware(row.next_refresh_at) - sync_service._aware(row.synced_at)
        assert timedelta(days=27) <= gap <= timedelta(days=33)

    def test_title_gone_from_tmdb(self, db):
        _sync_row(db, "movie", 42)
        _refresh(db, _movie(), "movie", 42)
        request = httpx.Request("GET", "https://x")
        gone = httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))
        with patch(GET, side_effect=gone):
            assert sync_service.refresh_title(db, "movie", 42) == ["title_removed"]
        assert db.get(TitleSync, ("movie", 42)) is None
        assert _events(db) == [("title_removed", {})]

    def test_other_errors_raise_and_change_nothing(self, db):
        _sync_row(db, "movie", 42)
        with patch(GET, side_effect=httpx.ConnectError("down")):
            with pytest.raises(httpx.ConnectError):
                sync_service.refresh_title(db, "movie", 42)
        assert db.get(TitleSync, ("movie", 42)).facts is None

    def test_untracked_title_is_skipped(self, db):
        with patch(GET) as get:
            assert sync_service.refresh_title(db, "tv", 5) == []
        get.assert_not_called()


class TestChangeFeed:
    def _feed(self, pages):
        def fake(path, params):
            kind = path.split("/")[1]
            day = params["start_date"]
            results = pages.get((kind, day), [])
            page = params["page"]
            return {"results": [{"id": i} for i in results[(page - 1) * 2: page * 2]],
                    "total_pages": (len(results) + 1) // 2}
        return fake

    def test_marks_tracked_changed_titles_due_and_moves_the_cursor(self, db):
        now = datetime.now(timezone.utc)
        later = now + timedelta(days=10)
        db.add_all([
            TitleSync(kind="tv", tmdb_id=1, tier=2, next_refresh_at=later),
            TitleSync(kind="tv", tmdb_id=2, tier=2, next_refresh_at=later),
            TitleSync(kind="movie", tmdb_id=1, tier=2, next_refresh_at=later),
            SyncCursor(name=sync_service.FEED_CURSOR, next_date=TODAY - timedelta(days=2)),
        ])
        db.commit()
        pages = {
            ("tv", (TODAY - timedelta(days=2)).isoformat()): [5, 1, 7],
            ("movie", (TODAY - timedelta(days=1)).isoformat()): [9],
        }
        with patch(GET, side_effect=self._feed(pages)) as get:
            assert sync_service.read_change_feeds(db, TODAY) == 1
        assert sync_service._aware(db.get(TitleSync, ("tv", 1)).next_refresh_at) <= now + timedelta(minutes=1)
        assert sync_service._aware(db.get(TitleSync, ("tv", 2)).next_refresh_at) > now + timedelta(days=9)
        assert sync_service._aware(db.get(TitleSync, ("movie", 1)).next_refresh_at) > now + timedelta(days=9)
        assert db.get(SyncCursor, sync_service.FEED_CURSOR).next_date == TODAY
        # 2 days × 2 kinds, the 3-id day paged twice.
        assert get.call_count == 5

    def test_first_run_reads_yesterday(self, db):
        with patch(GET, return_value={"results": [], "total_pages": 0}) as get:
            sync_service.read_change_feeds(db, TODAY)
        days = {c.kwargs["params"]["start_date"] for c in get.call_args_list}
        assert days == {(TODAY - timedelta(days=1)).isoformat()}

    def test_failed_run_keeps_the_cursor(self, db):
        db.add(SyncCursor(name=sync_service.FEED_CURSOR, next_date=TODAY - timedelta(days=1)))
        db.commit()
        with patch(GET, side_effect=httpx.ConnectError("down")):
            with pytest.raises(httpx.ConnectError):
                sync_service.read_change_feeds(db, TODAY)
        assert db.get(SyncCursor, sync_service.FEED_CURSOR).next_date == TODAY - timedelta(days=1)


class TestJobs:
    def test_jobs_are_scheduled(self):
        from durable_queue.scheduler import daily, hourly

        from app.jobs import SCHEDULES, Schedule

        assert Schedule("title-sync", "sync_titles", {}, hourly(0)) in SCHEDULES
        assert Schedule("change-feeds", "sync_changes", {},
                        daily("03:00", "America/New_York")) in SCHEDULES

    def test_off_switch(self, monkeypatch):
        from app.config import settings
        from app.jobs.catalog import refresh_title, sync_changes, sync_titles

        monkeypatch.setattr(settings, "TITLE_SYNC_ENABLED", False)
        with patch("app.jobs.catalog.sync_service") as service:
            sync_titles()
            sync_changes()
            refresh_title(kind="tv", tmdb_id=1)
        assert service.method_calls == []

    def test_old_events_are_pruned(self, db):
        db.add_all([
            TitleEvent(kind="tv", tmdb_id=1, type="x", payload={},
                       created_at=datetime.now(timezone.utc) - timedelta(days=61)),
            TitleEvent(kind="tv", tmdb_id=1, type="y", payload={}),
        ])
        db.commit()
        assert sync_service.prune_events(db) == 1
        assert [e.type for e in db.query(TitleEvent)] == ["y"]


class TestSavedColumns:
    """The rating, status and US date a refresh writes to the show or movie."""

    def _us(self, *dates):
        return {"results": [{"iso_3166_1": "US", "release_dates": [
            {"type": t, "release_date": f"{d}T00:00:00.000Z"} for t, d in dates]}]}

    def _movie_row(self, db, release_date=TODAY + timedelta(days=60), **kw):
        from app.models.movie import Movie

        db.add(Movie(id=42, title="Dune", status="Post Production", vote_average=7.1,
                     release_date=release_date, **kw))
        db.commit()
        _track(db, "movie", 42)
        _sync_row(db, "movie", 42)

    def _refreshed(self, db, **payload):
        from app.models.movie import Movie

        _refresh(db, _movie(**payload), "movie", 42)
        db.expire_all()
        return db.get(Movie, 42)

    def test_show_status_and_rating_only(self, db):
        from app.models.show import Show

        db.add(Show(id=1396, name="Show", status="Returning Series", in_production=True,
                    number_of_seasons=1, vote_average=7.1))
        db.commit()
        _track(db)
        _sync_row(db)
        _refresh(db, _show(status="Ended", vote_average=8.2))
        db.expire_all()
        show = db.get(Show, 1396)
        assert (show.status, show.vote_average) == ("Ended", 8.2)
        # The nightly show refresh still owns these.
        assert (show.in_production, show.number_of_seasons) == (True, 1)

    def test_movie_gets_the_us_theatrical_date(self, db):
        self._movie_row(db)
        movie = self._refreshed(db, status="Released", vote_average=8.2, release_date=_days(30),
                                release_dates=self._us((1, _days(29)), (3, _days(32))))
        assert (movie.status, movie.vote_average) == ("Released", 8.2)
        assert movie.release_date == TODAY + timedelta(days=32)
        assert db.get(TitleSync, ("movie", 42)).facts["release_date"] == _days(32)

    def test_movie_without_a_us_date_uses_the_main_one(self, db):
        self._movie_row(db)
        assert self._refreshed(db, release_date=_days(30)).release_date == TODAY + timedelta(days=30)

    def test_a_withdrawn_date_is_cleared_and_a_first_one_saved(self, db):
        self._movie_row(db)
        assert self._refreshed(db, release_date="").release_date is None
        assert self._refreshed(db, release_date=_days(90)).release_date == TODAY + timedelta(days=90)

    @pytest.mark.parametrize("days_ago, moves", [(58, True), (62, False)])
    def test_a_movie_long_out_keeps_its_date(self, db, days_ago, moves):
        # TMDb lists a re-release beside the original, in no fixed order.
        stored = TODAY - timedelta(days=days_ago)
        self._movie_row(db, release_date=stored)
        movie = self._refreshed(db, vote_average=8.2, release_dates=self._us((3, _days(10)), (3, stored)))
        assert movie.release_date == (TODAY + timedelta(days=10) if moves else stored)
        assert movie.vote_average == 8.2

    @pytest.mark.parametrize("listed, expected", [
        ([(3, "2023-02-10"), (3, "1997-12-19")], "1997-12-19"),
        ([(3, "2023-02-10"), (2, "2022-10-01")], "2023-02-10"),  # limited, then wide
        ([(3, "1997-12-19")], "2023-02-10"),  # not a date TMDb has: leave it
        ([], "2023-02-10"),  # only the worldwide date is left
    ])
    def test_a_saved_re_release_date_is_repaired(self, db, listed, expected):
        self._movie_row(db, release_date=date(2023, 2, 10))
        movie = self._refreshed(db, release_date="1997-11-01", release_dates=self._us(*listed))
        assert movie.release_date == date.fromisoformat(expected)

    def test_missing_values_keep_the_stored_ones(self, db):
        self._movie_row(db)
        movie = self._refreshed(db, status=None, vote_average=None)
        assert (movie.status, movie.vote_average) == ("Post Production", 7.1)

    def test_a_title_with_no_row_yet_is_left_to_whoever_adds_it(self, db):
        from app.models.movie import Movie

        _track(db, "movie", 42)
        _sync_row(db, "movie", 42)
        _refresh(db, _movie(), "movie", 42)
        assert db.get(Movie, 42) is None
        assert db.get(TitleSync, ("movie", 42)).synced_at is not None

    def test_untracked_during_the_refresh_writes_nothing(self, db):
        from app.models.movie import Movie

        self._movie_row(db)

        def untrack(*args, **kwargs):
            db.query(TitleSync).delete()
            db.commit()
            return _movie(status="Released")

        with patch(GET, side_effect=untrack):
            sync_service.refresh_title(db, "movie", 42)
        db.expire_all()
        assert db.get(Movie, 42).status == "Post Production"
