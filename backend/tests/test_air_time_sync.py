"""Exact episode air times from TVmaze (app/services/air_time_sync_service.py)
and the readers that prefer them (app/services/air_time.py)."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.models.episode import Episode
from app.models.show import Show
from app.services import air_time_sync_service as sync
from app.services.air_time import episode_air_utc, episode_local_time, exact_air_at_iso
from app.services.tvmaze_service import TVmazeUnavailable

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)
EPISODES = "app.services.tvmaze_service.show_episodes"
UPDATES = "app.services.tvmaze_service.updated_shows"
MATCH = "app.services.tvmaze_service.match_show"
TMDB = "app.services.tmdb_client.get"


def _track(db, show_id, table="watchlist"):
    from app.models.currently_watching import CurrentlyWatching
    from app.models.user import User
    from app.models.watched import Watched
    from app.models.watchlist import Watchlist

    if db.get(User, "u1") is None:
        db.add(User(id="u1", username="u1", email="u1@test.com"))
    model = {"watchlist": Watchlist, "watched": Watched, "current": CurrentlyWatching}[table]
    extra = {"sort_key": show_id} if table == "watchlist" else {}
    db.add(model(user_id="u1", content_type="tv", content_id=show_id, **extra))
    db.commit()


def _show(db, show_id=1, tvmaze_id=None, synced=None, in_production=True, track=True):
    db.add(Show(id=show_id, name=f"Show {show_id}", tracking_count=1, in_production=in_production,
                tvmaze_id=tvmaze_id, air_times_synced_at=synced, air_time="21:00",
                air_timezone="America/New_York", first_air_date=date(2020, 1, 1)))
    db.commit()
    if track:
        _track(db, show_id)


def _episode(db, show_id, s, e, air_date, ep_id=None):
    db.add(Episode(id=ep_id or show_id * 1000 + s * 100 + e, show_id=show_id,
                   season_number=s, episode_number=e, air_date=air_date))
    db.commit()


def _tvmaze_ep(s, e, airdate, airtime, airstamp):
    return {"season": s, "number": e, "airdate": airdate, "airtime": airtime, "airstamp": airstamp}


def _air_at(db, show_id, s, e):
    db.expire_all()
    ep = db.query(Episode).filter_by(show_id=show_id, season_number=s, episode_number=e).one()
    return sync._aware(ep.air_at)


class TestEpisodeTimes:
    def test_keeps_timed_episodes_and_skips_placeholders(self):
        times = sync.episode_times([
            _tvmaze_ep(1, 1, "2026-12-10", "21:30", "2026-12-11T02:30:00+00:00"),
            # Streaming episode with only a date: TVmaze's stamp is a placeholder.
            _tvmaze_ep(1, 2, "2026-12-17", "", "2026-12-17T12:00:00+00:00"),
            _tvmaze_ep(None, None, "2026-12-01", "20:00", "2026-12-02T01:00:00+00:00"),
            _tvmaze_ep(1, 3, None, "21:00", "2026-12-25T02:00:00+00:00"),
        ])
        assert times == {(1, 1): (date(2026, 12, 10), datetime(2026, 12, 11, 2, 30, tzinfo=timezone.utc))}


class TestSyncShow:
    def test_writes_exact_times_matched_by_season_and_number(self, db):
        _show(db, 1, tvmaze_id=50)
        _episode(db, 1, 1, 1, date(2026, 12, 10))
        _episode(db, 1, 1, 2, date(2026, 12, 17))
        _episode(db, 1, 1, 3, date(2026, 12, 24))
        eps = [
            _tvmaze_ep(1, 1, "2026-12-10", "21:30", "2026-12-11T02:30:00+00:00"),
            _tvmaze_ep(1, 2, "2026-12-17", "", "2026-12-17T12:00:00+00:00"),
            # TMDb says the 24th, TVmaze the 31st: numbering or date disagree.
            _tvmaze_ep(1, 3, "2026-12-31", "21:00", "2027-01-01T02:00:00+00:00"),
        ]
        with patch(EPISODES, return_value=eps):
            assert sync.sync_show(db, 1, NOW)
        assert _air_at(db, 1, 1, 1) == datetime(2026, 12, 11, 2, 30, tzinfo=timezone.utc)
        assert _air_at(db, 1, 1, 2) is None
        assert _air_at(db, 1, 1, 3) is None
        assert sync._aware(db.get(Show, 1).air_times_synced_at) == NOW

    def test_a_time_tvmaze_drops_is_cleared(self, db):
        _show(db, 1, tvmaze_id=50)
        _episode(db, 1, 1, 1, date(2026, 12, 10))
        with patch(EPISODES, return_value=[
                _tvmaze_ep(1, 1, "2026-12-10", "21:30", "2026-12-11T02:30:00+00:00")]):
            sync.sync_show(db, 1, NOW)
        with patch(EPISODES, return_value=[]):
            sync.sync_show(db, 1, NOW)
        assert _air_at(db, 1, 1, 1) is None

    def test_unmapped_show_is_matched_first(self, db):
        _show(db, 1)
        _episode(db, 1, 1, 1, date(2026, 12, 10))
        with patch(TMDB, return_value={"tvdb_id": 123, "imdb_id": "tt1"}) as tmdb, \
             patch(MATCH, return_value={"id": 88}) as match, \
             patch(EPISODES, return_value=[
                 _tvmaze_ep(1, 1, "2026-12-10", "20:00", "2026-12-11T01:00:00+00:00")]) as eps:
            sync.sync_show(db, 1, NOW)
        assert tmdb.call_args.args[0] == "/tv/1/external_ids"
        assert match.call_args.args[0]["external_ids"] == {"tvdb_id": 123, "imdb_id": "tt1"}
        eps.assert_called_once_with(88)
        assert db.get(Show, 1).tvmaze_id == 88
        assert _air_at(db, 1, 1, 1) is not None

    def test_no_match_is_still_marked_read(self, db):
        _show(db, 1)
        with patch(TMDB, return_value={}), patch(MATCH, return_value=None), \
             patch(EPISODES) as eps:
            assert sync.sync_show(db, 1, NOW)
        eps.assert_not_called()
        show = db.get(Show, 1)
        assert show.tvmaze_id is None and show.air_times_synced_at is not None

    def test_show_tvmaze_dropped_is_unmapped(self, db):
        _show(db, 1, tvmaze_id=50)
        with patch(EPISODES, return_value=None):
            assert sync.sync_show(db, 1, NOW)
        assert db.get(Show, 1).tvmaze_id is None

    def test_tvmaze_down_while_matching_leaves_it_due(self, db):
        _show(db, 1)
        with patch(TMDB, return_value={"tvdb_id": 123}), \
             patch("app.services.tvmaze_service.requests.get",
                   side_effect=__import__("requests").ConnectionError("down")):
            assert not sync.sync_show(db, 1, NOW)
        show = db.get(Show, 1)
        assert show.air_times_synced_at is None and show.tvmaze_id is None

    def test_tmdb_down_while_matching_leaves_it_due(self, db):
        _show(db, 1)
        with patch(TMDB, side_effect=RuntimeError("TMDb 503")), patch(MATCH) as match:
            assert not sync.sync_show(db, 1, NOW)
        match.assert_not_called()
        assert db.get(Show, 1).air_times_synced_at is None

    def test_tvmaze_failure_leaves_it_due(self, db):
        _show(db, 1, tvmaze_id=50)
        with patch(EPISODES, side_effect=TVmazeUnavailable("503")):
            assert not sync.sync_show(db, 1, NOW)
        show = db.get(Show, 1)
        assert show.air_times_synced_at is None and show.tvmaze_id == 50

    def test_writes_nothing_else(self, db):
        _show(db, 1, tvmaze_id=50)
        _episode(db, 1, 1, 1, date(2026, 12, 10))
        with patch(EPISODES, return_value=[
                _tvmaze_ep(1, 1, "2026-12-10", "23:00", "2026-12-11T04:00:00+00:00")]):
            sync.sync_show(db, 1, NOW)
        db.expire_all()
        ep = db.query(Episode).one()
        assert sync._aware(ep.air_at) == datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc)
        show = db.get(Show, 1)
        assert ep.air_date == date(2026, 12, 10)  # TMDb's date is kept
        assert (show.air_time, show.air_timezone) == ("21:00", "America/New_York")


class TestDueShows:
    def test_order_and_limits(self, db):
        old = NOW - timedelta(days=2)
        _show(db, 1, tvmaze_id=11, synced=old)                       # in the feed, changed
        _show(db, 2, tvmaze_id=12, synced=NOW - timedelta(hours=1))  # in the feed, already read
        _show(db, 3)                                                 # never read, airing
        _show(db, 4, in_production=False)                            # never read, ended
        _show(db, 5, tvmaze_id=15, synced=NOW - timedelta(days=40))  # stale, airing
        _show(db, 6, tvmaze_id=16, synced=NOW - timedelta(days=40), in_production=False)
        _show(db, 7, tvmaze_id=17, synced=old)                       # not in the feed
        _show(db, 8, track=False)                                    # nobody tracks it
        feed = {11: int(NOW.timestamp()) - 3600, 12: int(NOW.timestamp()) - 7200}
        assert sync.due_shows(db, NOW, feed) == [1, 3, 4, 5]

    def test_feed_down_still_reads_new_shows(self, db):
        _show(db, 3)
        assert sync.due_shows(db, NOW, None) == [3]

    def test_busy_feed_leaves_room_for_new_shows(self, db, monkeypatch):
        monkeypatch.setattr(sync, "SYNC_PER_RUN", 4)
        old = NOW - timedelta(days=2)
        for i in range(1, 6):
            _show(db, i, tvmaze_id=10 + i, synced=old)
        _show(db, 9)  # never read
        feed = {10 + i: int(NOW.timestamp()) for i in range(1, 6)}
        assert sync.due_shows(db, NOW, feed) == [1, 2, 3, 9]

    def test_capped_per_run(self, db, monkeypatch):
        monkeypatch.setattr(sync, "SYNC_PER_RUN", 2)
        for i in range(1, 5):
            _show(db, i)
        assert len(sync.due_shows(db, NOW, {})) == 2


class TestRun:
    def test_reads_the_feed_then_due_shows(self, db):
        _show(db, 1, tvmaze_id=11)
        with patch(UPDATES, return_value={}), patch(EPISODES, return_value=[]):
            assert sync.sync_air_times(db, NOW) == {"due": 1, "synced": 1, "failed": 0}

    def test_stops_after_repeated_failures(self, db):
        for i in range(1, 9):
            _show(db, i, tvmaze_id=100 + i)
        with patch(UPDATES, side_effect=TVmazeUnavailable("down")), \
             patch(EPISODES, side_effect=TVmazeUnavailable("down")) as eps:
            counts = sync.sync_air_times(db, NOW)
        assert counts["failed"] == 5 and eps.call_count == 5

    def test_reads_a_week_of_the_feed(self, db):
        with patch(UPDATES, return_value={}) as feed:
            sync.sync_air_times(db, NOW)
        feed.assert_called_once_with("week")

    def test_job_and_schedule(self):
        from app.jobs import SCHEDULES
        from app.jobs.catalog import sync_air_times

        assert any(sch.task == "sync_air_times" for sch in SCHEDULES)
        with patch("app.jobs.catalog.sync_air_times_run", return_value={}) as run:
            sync_air_times()
        run.assert_called_once()


class TestReaders:
    DAY = date(2026, 12, 10)
    EXACT = datetime(2026, 12, 11, 2, 30, tzinfo=timezone.utc)

    def test_exact_time_wins(self):
        assert episode_air_utc(self.EXACT, "21:00", "America/New_York", self.DAY) == self.EXACT

    def test_falls_back_to_the_show_time(self):
        assert episode_air_utc(None, "21:00", "America/New_York", self.DAY) == datetime(
            2026, 12, 11, 2, 0, tzinfo=timezone.utc)
        assert episode_air_utc(None, None, None, self.DAY) is None

    def test_naive_instants_are_utc(self):
        """SQLite hands back naive datetimes."""
        assert episode_air_utc(self.EXACT.replace(tzinfo=None), None, None, self.DAY) == self.EXACT

    @pytest.mark.parametrize("days", [3, -3])
    def test_exact_time_off_its_date_is_ignored(self, days):
        moved = self.EXACT + timedelta(days=days)
        assert exact_air_at_iso(moved, self.DAY) is None

    def test_iso_for_the_api(self):
        assert exact_air_at_iso(self.EXACT, self.DAY) == "2026-12-11T02:30:00Z"

    def test_local_time_for_emails(self):
        assert episode_local_time(self.EXACT, "21:00", "America/New_York", self.DAY) == (
            "21:30", "America/New_York")
        # No zone: shown on Eastern, as everywhere else.
        assert episode_local_time(self.EXACT, None, None, self.DAY) == ("21:30", "America/New_York")
        assert episode_local_time(None, "21:00", "America/New_York", self.DAY) == (
            "21:00", "America/New_York")


class TestCalendarPayload:
    def test_episodes_carry_their_exact_time(self, client, seed_users, seed_show, db):
        db.query(Episode).filter_by(id=62085).update(
            {"air_at": datetime(2008, 1, 21, 3, 0, tzinfo=timezone.utc)})
        db.commit()
        client.post("/watchlist/add", json={"content_type": "tv", "content_id": 1396})
        r = client.get("/calendar?from_date=2008-01-01&to_date=2008-01-31")
        eps = {e["id"]: e for e in r.json()["shows"][0]["episodes"]}
        assert eps[62085]["air_at"] == "2008-01-21T03:00:00Z"
        assert all(e["air_at"] is None for i, e in eps.items() if i != 62085)


class TestDigest:
    def test_upcoming_episode_shows_its_exact_time(self, db):
        from app.services.digest_service import _build_items_for_window

        _show(db, 1)  # schedule 21:00 Eastern
        _episode(db, 1, 1, 1, date(2026, 12, 12))
        _episode(db, 1, 1, 2, date(2026, 12, 12))
        db.query(Episode).filter_by(episode_number=2).update(
            {"air_at": datetime(2026, 12, 13, 2, 30, tzinfo=timezone.utc)})  # 9:30 PM ET
        db.commit()
        items = _build_items_for_window(db, "u1", 7, today=date(2026, 12, 11))
        times = {i["title"].split(" S01")[1][:3]: i["air_time"] for i in items}
        assert times == {"E01": "9 PM ET", "E02": "9:30 PM ET"}


class TestReadAgain:
    """The nightly episode refresh marks a show to be read again when it adds
    episodes or moves an air date."""

    def _season(self, eps):
        return {"episodes": [{"id": 5000 + e, "episode_number": e, "season_number": 1,
                              # SQLite's Date column wants date objects.
                              "air_date": date.fromisoformat(d), "name": f"E{e}"}
                             for e, d in eps]}

    def _refresh(self, db, eps):
        from app.services import episode_service
        from app.models.season import Season

        if not db.get(Season, 77):
            db.add(Season(id=77, show_id=1, season_number=1, name="S1"))
            db.commit()
        with patch("app.services.episode_service.get", return_value=self._season(eps)):
            episode_service.refresh_episodes_for_show(db, 1)

    def test_new_episode_and_moved_date(self, db):
        _show(db, 1, tvmaze_id=50, synced=NOW)
        self._refresh(db, [(1, "2026-12-10")])
        assert db.get(Show, 1).air_times_synced_at is None

        db.get(Show, 1).air_times_synced_at = NOW
        db.commit()
        self._refresh(db, [(1, "2026-12-10")])  # unchanged
        db.expire_all()
        assert db.get(Show, 1).air_times_synced_at is not None

        self._refresh(db, [(1, "2026-12-17")])  # moved a week
        db.expire_all()
        assert db.get(Show, 1).air_times_synced_at is None
