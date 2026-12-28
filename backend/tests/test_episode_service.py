"""
Tests for app.services.episode_service.

Covers:
- _compute_episode_type derivations
- ensure_show_in_db (existing, TMDb success, TMDb empty/failure)
- sync_season_episodes / sync_show_episodes / maybe_sync_show_episodes
- get_or_create_episode (existing, create, TMDb failure)
- _refresh_show_metadata + refresh_episodes_for_show (new seasons added,
  existing episode update, no-op when nothing needs refresh)
- refresh_episodes_for_active_shows (skips finished shows, runs only on in-production)
- check_and_reactivate_watched_shows (reactivates, no-op when caught up,
  skips users with notifications off)
"""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

import pytest
from sqlalchemy import event


# ── _compute_episode_type ─────────────────────────────────────────────────


class TestComputeEpisodeType:
    def test_show_premiere_for_s1e1(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(1, 1, None, None) == "show_premiere"

    def test_season_premiere_for_other_seasons(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(1, 3, None, None) == "season_premiere"

    def test_finale_for_in_production_is_season_finale(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(10, 2, "finale", True) == "season_finale"

    def test_finale_when_not_in_production_is_series_finale(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(10, 5, "finale", False) == "series_finale"

    def test_earlier_finale_of_ended_show_is_season_finale(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(10, 2, "finale", False, last_season=5) == "season_finale"
        assert _compute_episode_type(10, 5, "finale", False, last_season=5) == "series_finale"

    def test_specials_get_no_tag(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(1, 0, None, None) is None
        assert _compute_episode_type(3, 0, "finale", False, last_season=5) is None

    def test_last_season_number_reads_season_table(self, db):
        """Year-numbered seasons: the top season number, not the season count."""
        from app.models.season import Season
        from app.models.show import Show
        from app.services.episode_service import _last_season_number

        show = Show(id=4100, name="Yearly", number_of_seasons=2)
        db.add(show)
        db.flush()
        db.add_all([
            Season(id=41000, show_id=4100, season_number=0, episode_count=1),
            Season(id=41001, show_id=4100, season_number=2019, episode_count=6),
            Season(id=41002, show_id=4100, season_number=2020, episode_count=6),
        ])
        db.commit()
        assert _last_season_number(db, show) == 2020

    def test_last_season_number_falls_back_to_count(self, db):
        from app.models.show import Show
        from app.services.episode_service import _last_season_number

        show = Show(id=4101, name="No seasons stored", number_of_seasons=3)
        db.add(show)
        db.commit()
        assert _last_season_number(db, show) == 3
        assert _last_season_number(db, None) is None

    def test_mid_season_type(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(8, 1, "mid_season", True) == "mid_season"

    def test_returns_none_for_standard_episode(self):
        from app.services.episode_service import _compute_episode_type
        assert _compute_episode_type(5, 1, "standard", True) is None


# ── ensure_show_in_db ─────────────────────────────────────────────────────


class TestEnsureShowInDb:
    def test_existing_show_returns_true(self, db, seed_show):
        from app.services.episode_service import ensure_show_in_db
        assert ensure_show_in_db(db, 1396) is True

    def test_missing_show_fetched_from_tmdb(self, db):
        from app.services.episode_service import ensure_show_in_db
        from app.models.show import Show
        data = {"id": 9999, "name": "New Show", "in_production": True,
                "number_of_seasons": 1, "number_of_episodes": 10}
        with patch("app.services.episode_service.get", return_value=data):
            assert ensure_show_in_db(db, 9999) is True
        assert db.query(Show).filter_by(id=9999).first() is not None

    def test_tmdb_returns_empty_returns_false(self, db):
        from app.services.episode_service import ensure_show_in_db
        with patch("app.services.episode_service.get", return_value=None):
            assert ensure_show_in_db(db, 9999) is False

    def test_tmdb_returns_no_name_returns_false(self, db):
        from app.services.episode_service import ensure_show_in_db
        with patch("app.services.episode_service.get", return_value={"id": 1}):
            assert ensure_show_in_db(db, 9999) is False

    def test_tmdb_exception_returns_false(self, db):
        from app.services.episode_service import ensure_show_in_db
        with patch("app.services.episode_service.get", side_effect=Exception("boom")):
            assert ensure_show_in_db(db, 9999) is False


# ── sync_season_episodes ─────────────────────────────────────────────────


class TestSyncSeasonEpisodes:
    def test_inserts_new_episodes(self, db, seed_show):
        from app.services.episode_service import sync_season_episodes
        from app.models.episode import Episode
        data = {
            "episodes": [
                {"id": 99001, "episode_number": 3, "name": "E3",
                 "air_date": date(2008, 2, 3)},
                {"id": 99002, "episode_number": 4, "name": "E4",
                 "air_date": date(2008, 2, 10)},
            ]
        }
        with patch("app.services.episode_service.get", return_value=data):
            sync_season_episodes(db, 1396, 1)
        eps = db.query(Episode).filter_by(show_id=1396).all()
        ep_nums = {e.episode_number for e in eps}
        assert {3, 4}.issubset(ep_nums)

    def test_skips_existing_episodes(self, db, seed_show):
        from app.services.episode_service import sync_season_episodes
        from app.models.episode import Episode
        # Pretend TMDb returns the existing ep1 (id 62085)
        data = {"episodes": [{"id": 62085, "episode_number": 1, "name": "Pilot-updated"}]}
        with patch("app.services.episode_service.get", return_value=data):
            sync_season_episodes(db, 1396, 1)
        ep1 = db.query(Episode).filter_by(id=62085).first()
        # Existing episode should NOT be overwritten by sync_season_episodes
        assert ep1.name == "Pilot"

    def test_skips_episodes_with_no_id(self, db, seed_show):
        from app.services.episode_service import sync_season_episodes
        from app.models.episode import Episode
        data = {"episodes": [{"episode_number": 99, "name": "noid"}]}
        with patch("app.services.episode_service.get", return_value=data):
            sync_season_episodes(db, 1396, 1)
        # No new ep added
        assert db.query(Episode).filter_by(episode_number=99).first() is None

    def test_show_missing_and_tmdb_fail_is_noop(self, db):
        from app.services.episode_service import sync_season_episodes
        with patch("app.services.episode_service.get", return_value=None):
            # ensure_show_in_db returns False → early return, no exception
            sync_season_episodes(db, 12345, 1)

    def test_tmdb_exception_handled(self, db, seed_show):
        from app.services.episode_service import sync_season_episodes
        # First call (ensure_show_in_db check) sees the show — no TMDb needed
        # Second call (season fetch) throws
        with patch("app.services.episode_service.get", side_effect=Exception("api down")):
            sync_season_episodes(db, 1396, 1)  # Should not raise


# ── sync_show_episodes + maybe_sync_show_episodes ────────────────────────


class TestSyncShowEpisodes:
    def test_uses_season_table_when_populated(self, db, seed_show):
        from app.services.episode_service import sync_show_episodes
        from app.models.episode import Episode

        # seed_show has 1 season row (number 1). TMDb returns one new episode.
        data = {"episodes": [{"id": 70001, "episode_number": 5, "name": "newep"}]}
        with patch("app.services.episode_service.get", return_value=data):
            sync_show_episodes(db, 1396)
        assert db.query(Episode).filter_by(id=70001).first() is not None

    def test_falls_back_to_number_of_seasons(self, db):
        from app.models.show import Show
        from app.services.episode_service import sync_show_episodes
        from app.models.episode import Episode

        s = Show(id=500, name="NoSeasons", number_of_seasons=2,
                 number_of_episodes=4, tracking_count=0)
        db.add(s)
        db.commit()
        data = {"episodes": [{"id": 70100, "episode_number": 1, "name": "x"}]}
        with patch("app.services.episode_service.get", return_value=data):
            sync_show_episodes(db, 500)
        assert db.query(Episode).filter_by(show_id=500).count() >= 1

    def test_show_missing_tmdb_fail_is_noop(self, db):
        from app.services.episode_service import sync_show_episodes
        with patch("app.services.episode_service.get", return_value=None):
            sync_show_episodes(db, 9999)  # Returns silently

    def test_show_with_zero_seasons_is_noop(self, db):
        from app.models.show import Show
        from app.services.episode_service import sync_show_episodes
        from app.models.episode import Episode

        s = Show(id=501, name="Empty", number_of_seasons=0, tracking_count=0)
        db.add(s)
        db.commit()
        # No HTTP needed — no seasons to fetch
        sync_show_episodes(db, 501)
        assert db.query(Episode).filter_by(show_id=501).count() == 0

    def test_handles_failed_season_fetch(self, db, seed_show):
        from app.services.episode_service import sync_show_episodes
        # Exception raised inside thread executor; should be swallowed
        with patch("app.services.episode_service.get", side_effect=Exception("nope")):
            sync_show_episodes(db, 1396)  # Should not raise


class TestMaybeSyncShowEpisodes:
    def test_no_op_when_episodes_exist(self, db, seed_show):
        from app.services.episode_service import maybe_sync_show_episodes
        mock_get = MagicMock()
        with patch("app.services.episode_service.get", mock_get):
            maybe_sync_show_episodes(db, 1396)
        mock_get.assert_not_called()

    def test_syncs_when_no_episodes(self, db):
        from app.models.show import Show
        from app.services.episode_service import maybe_sync_show_episodes
        s = Show(id=600, name="NoEps", number_of_seasons=1, tracking_count=0)
        db.add(s)
        db.commit()
        data = {"episodes": [{"id": 80001, "episode_number": 1, "name": "ep"}]}
        with patch("app.services.episode_service.get", return_value=data):
            maybe_sync_show_episodes(db, 600)
        from app.models.episode import Episode
        assert db.query(Episode).filter_by(show_id=600).count() == 1


# ── get_or_create_episode ────────────────────────────────────────────────


class TestGetOrCreateEpisode:
    def test_returns_existing_episode(self, db, seed_show):
        from app.services.episode_service import get_or_create_episode
        ep = get_or_create_episode(db, 1396, 1, 1)
        assert ep is not None
        assert ep.id == 62085

    def test_creates_episode_from_tmdb(self, db, seed_show):
        from app.services.episode_service import get_or_create_episode
        data = {"id": 90001, "name": "From TMDb", "episode_number": 99,
                "air_date": date(2008, 4, 1)}
        with patch("app.services.episode_service.get", return_value=data):
            ep = get_or_create_episode(db, 1396, 1, 99)
        assert ep is not None
        assert ep.id == 90001
        assert ep.name == "From TMDb"

    def test_tmdb_returns_no_id_returns_none(self, db, seed_show):
        from app.services.episode_service import get_or_create_episode
        with patch("app.services.episode_service.get", return_value={"name": "x"}):
            ep = get_or_create_episode(db, 1396, 2, 1)
        assert ep is None

    def test_tmdb_exception_returns_none(self, db, seed_show):
        from app.services.episode_service import get_or_create_episode
        with patch("app.services.episode_service.get", side_effect=Exception("err")):
            ep = get_or_create_episode(db, 1396, 2, 5)
        assert ep is None

    # It used to call db.close() before its TMDb fetch, which detached
    # everything the caller had loaded and threw away unsaved changes.
    def test_callers_loaded_objects_stay_attached(self, db, seed_show):
        from app.models.show import Show
        from app.services.episode_service import get_or_create_episode

        show = db.query(Show).filter_by(id=1396).one()
        with patch("app.services.episode_service.get",
                   return_value={"id": 90002, "name": "New", "air_date": None}):
            get_or_create_episode(db, 1396, 1, 3)

        assert show in db

    def test_callers_pending_changes_are_kept(self, db, seed_show, seed_users):
        from app.models.watchlist import Watchlist
        from app.services.episode_service import get_or_create_episode

        db.add(Watchlist(user_id="test-uid-1", content_type="tv", content_id=1396))
        with patch("app.services.episode_service.get",
                   return_value={"id": 90003, "name": "New", "air_date": None}):
            get_or_create_episode(db, 1396, 1, 4)
        db.commit()

        assert db.query(Watchlist).filter_by(user_id="test-uid-1").count() == 1


# ── _refresh_show_metadata + refresh_episodes_for_show ───────────────────


class TestRefreshShowMetadata:
    def test_updates_number_of_seasons_and_adds_season_row(self, db, seed_show):
        from app.services.episode_service import _refresh_show_metadata
        from app.models.show import Show
        from app.models.season import Season

        show = db.query(Show).filter_by(id=1396).first()
        data = {
            "number_of_seasons": 6,
            "in_production": True,
            "seasons": [
                # existing s1 → skip
                {"id": 3572, "season_number": 1, "name": "S1",
                 "episode_count": 7},
                # new s6 → insert
                {"id": 9999, "season_number": 6, "name": "S6",
                 "episode_count": 8, "air_date": date(2026, 1, 1)},
                # s0 (specials) → skip
                {"id": 1111, "season_number": 0, "name": "Specials"},
                # missing id → skip
                {"season_number": 7, "name": "S7"},
            ],
        }
        with patch("app.services.episode_service.get", return_value=data):
            _refresh_show_metadata(db, show)
        db.expire_all()
        s = db.query(Show).filter_by(id=1396).first()
        assert s.number_of_seasons == 6
        assert s.in_production is True
        # New season row added
        assert db.query(Season).filter_by(id=9999).first() is not None
        # Specials and missing-id skipped
        assert db.query(Season).filter_by(id=1111).first() is None

    def test_no_changes_when_metadata_matches(self, db, seed_show):
        from app.services.episode_service import _refresh_show_metadata
        from app.models.show import Show
        show = db.query(Show).filter_by(id=1396).first()
        # match existing show
        data = {"number_of_seasons": show.number_of_seasons, "seasons": []}
        with patch("app.services.episode_service.get", return_value=data):
            _refresh_show_metadata(db, show)

    def test_tmdb_failure_is_noop(self, db, seed_show):
        from app.services.episode_service import _refresh_show_metadata
        from app.models.show import Show
        show = db.query(Show).filter_by(id=1396).first()
        with patch("app.services.episode_service.get", side_effect=Exception("nope")):
            _refresh_show_metadata(db, show)  # Doesn't raise

    def test_empty_data_is_noop(self, db, seed_show):
        from app.services.episode_service import _refresh_show_metadata
        from app.models.show import Show
        show = db.query(Show).filter_by(id=1396).first()
        with patch("app.services.episode_service.get", return_value=None):
            _refresh_show_metadata(db, show)

    @staticmethod
    def _rookie_with_seasons(db, *season_rows):
        """Show 79744 with the given (season id, season number) rows stored."""
        from app.models.season import Season
        from app.models.show import Show

        show = Show(id=79744, name="The Rookie", number_of_seasons=9,
                    in_production=True, tracking_count=0)
        db.add(show)
        db.flush()
        for season_id, number in season_rows:
            db.add(Season(id=season_id, show_id=79744, season_number=number, episode_count=0))
        db.commit()
        return show

    @staticmethod
    def _stored_seasons(db):
        from app.models.season import Season

        db.expire_all()
        return sorted(
            (s.season_number, s.id) for s in db.query(Season).filter_by(show_id=79744)
        )

    def test_reissued_season_id_replaces_the_stale_row(self, db):
        """TMDb recreated season 9 under a new id: keep one row, TMDb's."""
        from app.services.episode_service import _refresh_show_metadata

        show = self._rookie_with_seasons(db, (512798, 9))
        data = {"number_of_seasons": 9, "in_production": True,
                "seasons": [{"id": 514233, "season_number": 9, "name": "Season 9"}]}
        with patch("app.services.episode_service.get", return_value=data):
            _refresh_show_metadata(db, show)

        assert self._stored_seasons(db) == [(9, 514233)]

    def test_duplicate_season_rows_collapse_to_tmdbs_id(self, db):
        """Rows already duplicated by an earlier reissue heal on the next refresh."""
        from app.services.episode_service import _refresh_show_metadata

        show = self._rookie_with_seasons(db, (512798, 9), (514233, 9))
        data = {"number_of_seasons": 9, "in_production": True,
                "seasons": [{"id": 514233, "season_number": 9, "name": "Season 9"}]}
        with patch("app.services.episode_service.get", return_value=data):
            _refresh_show_metadata(db, show)

        assert self._stored_seasons(db) == [(9, 514233)]

    def test_seasons_tmdb_no_longer_lists_are_kept(self, db):
        from app.services.episode_service import _refresh_show_metadata

        show = self._rookie_with_seasons(db, (427613, 7), (455290, 8))
        data = {"number_of_seasons": 9, "in_production": True,
                "seasons": [{"id": 427613, "season_number": 7}]}
        with patch("app.services.episode_service.get", return_value=data):
            _refresh_show_metadata(db, show)

        assert self._stored_seasons(db) == [(7, 427613), (8, 455290)]


class TestRefreshEpisodesForShow:
    def test_missing_show_is_noop(self, db):
        from app.services.episode_service import refresh_episodes_for_show
        refresh_episodes_for_show(db, 99999)

    def test_show_with_no_seasons_returns_early(self, db):
        from app.models.show import Show
        from app.services.episode_service import refresh_episodes_for_show
        s = Show(id=700, name="NoSeasons", number_of_seasons=0, tracking_count=0)
        db.add(s)
        db.commit()
        refresh_episodes_for_show(db, 700)

    def test_updates_existing_episode_metadata(self, db):
        """Episode with missing name triggers refresh and gets updated."""
        from app.models.show import Show
        from app.models.season import Season
        from app.models.episode import Episode
        from app.services.episode_service import refresh_episodes_for_show

        s = Show(id=800, name="X", number_of_seasons=1, in_production=True,
                 tracking_count=0)
        db.add(s)
        db.flush()
        db.add(Season(id=8000, show_id=800, season_number=1, episode_count=2))
        db.add(Episode(id=80001, show_id=800, season_number=1, episode_number=1,
                       name=None, air_date=None))
        db.commit()

        data = {
            "episodes": [
                {"id": 80001, "episode_number": 1, "name": "Updated",
                 "air_date": date(2024, 3, 1), "overview": "ovr", "runtime": 30,
                 "still_path": "/s.jpg", "vote_average": 8.0},
                {"id": 80002, "episode_number": 2, "name": "New Ep",
                 "air_date": date(2024, 3, 8)},
            ]
        }
        with patch("app.services.episode_service.get", return_value=data):
            refresh_episodes_for_show(db, 800)

        db.expire_all()
        ep1 = db.query(Episode).filter_by(id=80001).first()
        assert ep1.name == "Updated"
        ep2 = db.query(Episode).filter_by(id=80002).first()
        assert ep2 is not None

    def test_no_active_seasons_returns_early(self, db):
        """All episodes have name+still+date in the past → nothing to refresh."""
        from app.models.show import Show
        from app.models.season import Season
        from app.models.episode import Episode
        from app.services.episode_service import refresh_episodes_for_show

        past = date.today() - timedelta(days=365)
        s = Show(id=801, name="Done", number_of_seasons=1, tracking_count=0)
        db.add(s)
        db.flush()
        db.add(Season(id=8010, show_id=801, season_number=1, episode_count=1))
        db.add(Episode(id=80100, show_id=801, season_number=1, episode_number=1,
                       name="Already filled", still_path="/x.jpg", air_date=past))
        db.commit()

        # The "always include latest season" rule re-adds season 1 to refresh.
        # Confirm refresh proceeds but make TMDb a no-op so nothing inserted.
        # Returns season w/ no new episode list ⇒ no change.
        data = {"episodes": [
            {"id": 80100, "episode_number": 1, "name": "Already filled",
             "air_date": past, "still_path": "/x.jpg",
             "overview": None, "runtime": None, "vote_average": None,
             "episode_type": None},
        ]}
        with patch("app.services.episode_service.get", return_value=data):
            refresh_episodes_for_show(db, 801)

    def test_failed_fetch_handled(self, db):
        from app.models.show import Show
        from app.models.season import Season
        from app.models.episode import Episode
        from app.services.episode_service import refresh_episodes_for_show

        s = Show(id=802, name="X", number_of_seasons=1, tracking_count=0)
        db.add(s)
        db.flush()
        db.add(Season(id=8020, show_id=802, season_number=1, episode_count=1))
        db.add(Episode(id=80200, show_id=802, season_number=1, episode_number=1,
                       name=None, air_date=None))
        db.commit()

        with patch("app.services.episode_service.get", side_effect=Exception("err")):
            refresh_episodes_for_show(db, 802)  # Should not raise

    def test_season_stored_twice_adds_each_new_episode_once(self, db):
        """TMDb reissued a season under a new id, so the show has two Season
        rows with the same number (seen for The Rookie's season 9). The refresh
        walks that season twice; a new episode must still be inserted once."""
        from app.models.show import Show
        from app.models.season import Season
        from app.models.episode import Episode
        from app.services.episode_service import refresh_episodes_for_show

        db.add(Show(id=803, name="Reissued", number_of_seasons=9, in_production=True,
                    tracking_count=0))
        db.flush()
        db.add(Season(id=512798, show_id=803, season_number=9, episode_count=0))
        db.add(Season(id=514233, show_id=803, season_number=9, episode_count=0))
        db.commit()

        data = {"episodes": [{"id": 7708032, "episode_number": 1, "name": "Episode 1",
                              "air_date": date(2027, 1, 1)}]}
        with patch("app.services.episode_service.get", return_value=data):
            refresh_episodes_for_show(db, 803)

        db.expire_all()
        assert [e.id for e in db.query(Episode).filter_by(show_id=803).all()] == [7708032]


class TestRefreshRenumbersEpisodes:
    """TMDb reorders episodes: an id keeps its name and date but gets a new number."""

    def _refresh(self, db, stored, tmdb):
        """stored and tmdb: {episode id: number} for season 1 of show 810.
        Returns {id: number} after the refresh."""
        from app.models.episode import Episode
        from app.models.season import Season
        from app.models.show import Show
        from app.services.episode_service import refresh_episodes_for_show

        db.add(Show(id=810, name="Reordered", number_of_seasons=1, in_production=True,
                    tracking_count=0))
        db.flush()
        db.add(Season(id=8100, show_id=810, season_number=1, episode_count=len(tmdb)))
        db.add_all([
            Episode(id=i, show_id=810, season_number=1, episode_number=n, name=f"Ep {i}",
                    air_date=date(2027, 1, 1))
            for i, n in stored.items()
        ])
        db.commit()
        data = {"episodes": [
            {"id": i, "episode_number": n, "name": f"Ep {i}", "air_date": date(2027, 1, 1)}
            for i, n in tmdb.items()
        ]}
        with patch("app.services.episode_service.get", return_value=data):
            refresh_episodes_for_show(db, 810)
        db.expire_all()
        return {e.id: e.episode_number for e in db.query(Episode).filter_by(show_id=810)}

    def test_two_swapped(self, db):
        tmdb = {1: 1, 2: 3, 3: 2}
        assert self._refresh(db, {1: 1, 2: 2, 3: 3}, tmdb) == tmdb

    def test_one_moved_to_the_end(self, db):
        # Abbott Elementary season 6: episode 7 became 9; 8 and 9 moved up.
        tmdb = {17: 9, 18: 7, 19: 8}
        assert self._refresh(db, {17: 7, 18: 8, 19: 9}, tmdb) == tmdb

    def test_new_episode_pushes_the_rest_back(self, db):
        tmdb = {1: 1, 9: 2, 2: 3, 3: 4}
        assert self._refresh(db, {1: 1, 2: 2, 3: 3}, tmdb) == tmdb

    def test_episode_tmdb_dropped_moves_out_of_the_way(self, db):
        # 2 is gone from TMDb and 3 took its number. Rows are never deleted.
        assert self._refresh(db, {1: 1, 2: 2, 3: 3}, {1: 1, 3: 2}) == {1: 1, 3: 2, 2: 3}

    def test_dropped_episode_stays_put_when_nothing_needs_its_number(self, db):
        assert self._refresh(db, {1: 1, 2: 2}, {1: 1}) == {1: 1, 2: 2}

    def test_reissued_id_keeps_the_stored_row(self, db):
        assert self._refresh(db, {1: 1, 2: 2}, {1: 1, 99: 2}) == {1: 1, 2: 2}

    def test_moved_from_a_season_not_being_refreshed(self, db):
        """Season 1 is finished, so only season 2 is fetched, and one of its
        episodes is a row stored under season 1."""
        from app.models.episode import Episode
        from app.models.season import Season
        from app.models.show import Show
        from app.services.episode_service import refresh_episodes_for_show

        db.add(Show(id=812, name="Moved", number_of_seasons=2, in_production=True))
        db.flush()
        seasons = [Season(id=8120 + n, show_id=812, season_number=n, episode_count=2) for n in (1, 2)]
        db.add_all(seasons)
        db.add_all([
            Episode(id=i, show_id=812, season_number=1, episode_number=i, name=f"Ep {i}",
                    still_path="/s.jpg", air_date=date(2020, 1, i))
            for i in (1, 2)
        ])
        db.commit()
        data = {"episodes": [
            {"id": 2, "episode_number": 1, "name": "Ep 2", "air_date": date(2020, 1, 2)},
            {"id": 3, "episode_number": 2, "name": "Ep 3", "air_date": date(2027, 1, 1)},
        ]}
        with patch("app.services.episode_service.get", return_value=data) as get:
            refresh_episodes_for_show(db, 812)
        get.assert_called_once_with("/tv/812/season/2")
        db.expire_all()
        rows = db.query(Episode).filter_by(show_id=812)
        assert {e.id: (e.season_number, e.episode_number) for e in rows} == {
            1: (1, 1), 2: (2, 1), 3: (2, 2)}

    def test_reads_exact_air_times_again(self, db):
        with patch("app.services.episode_service._air_times_due") as due:
            self._refresh(db, {1: 1, 2: 2}, {1: 2, 2: 1})
        assert due.call_args.kwargs["moved"] is True

    def test_watch_history_keeps_its_numbers(self, db, seed_users):
        from app.models.episode_watched import EpisodeWatched
        from app.services import episode_service

        real = episode_service._renumber_episodes

        def watched_first(session, *args):
            # Watched before the refresh, once the helper has made the show.
            session.add(EpisodeWatched(user_id="test-uid-1", show_id=810, episode_id=1,
                                       season_number=1, episode_number=1))
            session.flush()
            return real(session, *args)

        with patch.object(episode_service, "_renumber_episodes", watched_first):
            assert self._refresh(db, {1: 1, 2: 2}, {1: 2, 2: 1}) == {1: 2, 2: 1}
        assert db.query(EpisodeWatched).one().episode_number == 1


# ── refresh_episodes_for_active_shows ────────────────────────────────────


class TestRefreshActiveShows:
    def test_no_tracked_shows_is_noop(self, db, seed_users):
        from app.services.episode_service import refresh_episodes_for_active_shows
        # No watchlist/cw/watched entries → early return
        refresh_episodes_for_active_shows(db)

    @staticmethod
    def _pin_today(day):
        """Make episode_service's date.today() return day."""
        class _Pinned(date):
            @classmethod
            def today(cls):
                return day
        return patch("app.services.episode_service.date", _Pinned)

    def _watch_ended_show(self, db):
        from app.models.watchlist import Watchlist

        db.add(Watchlist(user_id="test-uid-1", content_type="tv", content_id=1396,
                         added_at=datetime.now(timezone.utc)))
        db.commit()

    def test_skips_ended_show_except_on_its_day(self, db, seed_users, seed_show):
        """seed_show (id 1396, in_production False) is due only when
        weekday == 1396 % 7 == 3 (Thursday); every other day it is skipped."""
        from app.services.episode_service import refresh_episodes_for_active_shows

        self._watch_ended_show(db)
        monday = date(2026, 10, 12)
        for day in (monday + timedelta(days=i) for i in range(7)):
            with (
                self._pin_today(day),
                patch("app.services.episode_service._refresh_one_show") as mock_one,
            ):
                refresh_episodes_for_active_shows(db)
            if day.weekday() == 1396 % 7:
                assert [c.args for c in mock_one.call_args_list] == [(1396, seed_show.name)]
            else:
                mock_one.assert_not_called()

    def test_refreshes_each_active_show(self, db, seed_users):
        from app.models.show import Show
        from app.models.watchlist import Watchlist
        from app.services.episode_service import refresh_episodes_for_active_shows

        db.add_all([
            Show(id=40, name="A", in_production=True, tracking_count=0),
            Show(id=41, name="B", in_production=True, tracking_count=0),
        ])
        db.add_all([
            Watchlist(user_id="test-uid-1", content_type="tv", content_id=40),
            Watchlist(user_id="test-uid-1", content_type="tv", content_id=41),
        ])
        db.commit()

        with patch("app.services.episode_service._refresh_one_show") as mock_one:
            refresh_episodes_for_active_shows(db)

        assert sorted(c.args for c in mock_one.call_args_list) == [(40, "A"), (41, "B")]


def _null_in_production(db, *show_ids):
    """The column's insert default turns an explicit None into False, so a
    NULL (unknown) status has to be written afterwards."""
    from app.models.show import Show

    db.query(Show).filter(Show.id.in_(show_ids)).update(
        {Show.in_production: None}, synchronize_session=False
    )
    db.commit()


class TestActiveShowIds:
    # 2026-10-12 is a Monday (weekday 0); the seven dates below cover each weekday.
    WEEK = [date(2026, 10, 12) + timedelta(days=i) for i in range(7)]

    def test_tracked_in_production_shows_once_each(self, db, seed_users):
        from app.models.currently_watching import CurrentlyWatching
        from app.models.show import Show
        from app.models.watched import Watched
        from app.models.watchlist import Watchlist
        from app.services.episode_service import active_show_ids

        db.add_all([
            Show(id=20, name="On Watchlist and Watched", in_production=True, tracking_count=0),
            Show(id=10, name="Currently watching", in_production=True, tracking_count=0),
        ])
        db.add_all([
            Watchlist(user_id="test-uid-1", content_type="tv", content_id=20),
            Watched(user_id="test-uid-2", content_type="tv", content_id=20),
            CurrentlyWatching(user_id="test-uid-1", content_type="tv", content_id=10),
        ])
        db.commit()

        for day in self.WEEK:
            assert active_show_ids(db, day) == [10, 20]

    def test_unknown_production_status_is_returned_every_day(self, db, seed_users):
        from app.models.show import Show
        from app.models.watchlist import Watchlist
        from app.services.episode_service import active_show_ids

        db.add(Show(id=33, name="Unknown", tracking_count=0))
        db.add(Watchlist(user_id="test-uid-1", content_type="tv", content_id=33))
        db.commit()
        _null_in_production(db, 33)

        for day in self.WEEK:
            assert active_show_ids(db, day) == [33]

    def test_ended_show_is_returned_on_exactly_one_day_a_week(self, db, seed_users):
        from app.models.show import Show
        from app.models.watched import Watched
        from app.services.episode_service import ENDED_SHOW_REFRESH_DAYS, active_show_ids

        assert ENDED_SHOW_REFRESH_DAYS == 7
        db.add(Show(id=31, name="Ended", in_production=False, tracking_count=0))
        db.add(Watched(user_id="test-uid-1", content_type="tv", content_id=31))
        db.commit()

        days = [d for d in self.WEEK if active_show_ids(db, d) == [31]]
        assert days == [d for d in self.WEEK if d.weekday() == 31 % 7]

    def test_ended_shows_are_spread_across_the_week(self, db, seed_users):
        from app.models.show import Show
        from app.models.watchlist import Watchlist
        from app.services.episode_service import active_show_ids

        db.add_all([Show(id=i, name=f"Ended {i}", in_production=False, tracking_count=0)
                    for i in range(1, 15)])
        db.add_all([Watchlist(user_id="test-uid-1", content_type="tv", content_id=i)
                    for i in range(1, 15)])
        db.commit()

        assert [len(active_show_ids(db, d)) for d in self.WEEK] == [2] * 7

    def test_each_kind_of_tracking_counts(self, db, seed_users):
        from app.models.currently_watching import CurrentlyWatching
        from app.models.show import Show
        from app.models.watched import Watched
        from app.models.watchlist import Watchlist
        from app.services.episode_service import active_show_ids

        db.add_all([Show(id=i, name=f"S{i}", tracking_count=0) for i in (1, 2, 3)])
        db.add_all([
            Watched(user_id="test-uid-1", content_type="tv", content_id=1),
            Watchlist(user_id="test-uid-1", content_type="tv", content_id=2),
            CurrentlyWatching(user_id="test-uid-1", content_type="tv", content_id=3),
        ])
        db.commit()
        _null_in_production(db, 1, 2, 3)

        assert active_show_ids(db, self.WEEK[0]) == [1, 2, 3]

    def test_excludes_untracked_and_movie_ids_whatever_the_flag(self, db, seed_users):
        from app.models.show import Show
        from app.models.watchlist import Watchlist
        from app.services.episode_service import active_show_ids

        db.add_all([
            Show(id=30, name="Untracked", in_production=True, tracking_count=0),
            Show(id=31, name="Untracked ended", in_production=False, tracking_count=0),
            Show(id=34, name="Untracked unknown", tracking_count=0),
            Show(id=32, name="Shares a movie's id", in_production=True, tracking_count=0),
        ])
        db.add(Watchlist(user_id="test-uid-1", content_type="movie", content_id=32))
        db.commit()
        _null_in_production(db, 34)

        for day in self.WEEK:
            assert active_show_ids(db, day) == []


# ── check_and_reactivate_watched_shows ───────────────────────────────────


class TestReactivateWatchedShows:
    def test_no_watched_rows_is_noop(self, db, seed_users):
        from app.services.episode_service import check_and_reactivate_watched_shows
        check_and_reactivate_watched_shows(db)

    def test_reactivates_show_with_new_unwatched_episodes(
        self, db, seed_users, seed_show
    ):
        """User watched all S1 eps; new S2E1 is now in DB → move back to Watchlist."""
        from app.models.watched import Watched
        from app.models.watchlist import Watchlist
        from app.models.episode import Episode
        from app.models.episode_watched import EpisodeWatched
        from app.models.show import Show
        from app.services.episode_service import check_and_reactivate_watched_shows

        # Mark show in production
        show = db.query(Show).filter_by(id=1396).first()
        show.in_production = True
        # Enable email notifications on user
        from app.models.user import User
        user = db.query(User).filter_by(id="test-uid-1").first()
        user.email_notifications = True

        # User has watched the 2 existing S1 episodes
        for ep_num in (1, 2):
            db.add(EpisodeWatched(
                user_id="test-uid-1", show_id=1396, season_number=1,
                episode_number=ep_num, watched_at=datetime.now(timezone.utc),
            ))
        # User has show on Watched list
        db.add(Watched(user_id="test-uid-1", content_type="tv", content_id=1396))
        # Newly-added S2E1
        past = date.today() - timedelta(days=1)
        db.add(Episode(id=99500, show_id=1396, season_number=2, episode_number=1,
                       name="S2E1", air_date=past))
        db.commit()

        with patch("app.services.episode_service.send_new_season_available_email") as mock_email:
            check_and_reactivate_watched_shows(db)

        db.expire_all()
        # Show moved off Watched onto Watchlist
        assert db.query(Watched).filter_by(
            user_id="test-uid-1", content_type="tv", content_id=1396
        ).first() is None
        assert db.query(Watchlist).filter_by(
            user_id="test-uid-1", content_type="tv", content_id=1396
        ).first() is not None
        # Email sent because notifications + email set
        assert mock_email.called

    def test_no_reactivation_when_no_new_episodes(
        self, db, seed_users, seed_show
    ):
        from app.models.watched import Watched
        from app.models.watchlist import Watchlist
        from app.models.show import Show
        from app.services.episode_service import check_and_reactivate_watched_shows

        # Show in production with NO new episodes beyond what user watched
        show = db.query(Show).filter_by(id=1396).first()
        show.in_production = True

        db.add(Watched(user_id="test-uid-1", content_type="tv", content_id=1396))
        # Note: no episode_watched rows → max_watched_season=0 → both existing
        # eps look like "new" since seasons > 0. Use a higher max instead:
        from app.models.episode_watched import EpisodeWatched
        for ep_num in (1, 2):
            db.add(EpisodeWatched(
                user_id="test-uid-1", show_id=1396, season_number=1,
                episode_number=ep_num, watched_at=datetime.now(timezone.utc),
            ))
        db.commit()

        with patch("app.services.episode_service.send_new_season_available_email") as mock_email:
            check_and_reactivate_watched_shows(db)

        db.expire_all()
        # Still on Watched
        assert db.query(Watched).filter_by(content_id=1396).first() is not None
        assert db.query(Watchlist).filter_by(content_id=1396).first() is None
        mock_email.assert_not_called()

    def test_skips_email_when_user_disabled_notifications(
        self, db, seed_users, seed_show
    ):
        from app.models.watched import Watched
        from app.models.episode import Episode
        from app.models.episode_watched import EpisodeWatched
        from app.models.show import Show
        from app.models.user import User
        from app.services.episode_service import check_and_reactivate_watched_shows

        show = db.query(Show).filter_by(id=1396).first()
        show.in_production = True
        user = db.query(User).filter_by(id="test-uid-1").first()
        user.email_notifications = False

        for ep_num in (1, 2):
            db.add(EpisodeWatched(
                user_id="test-uid-1", show_id=1396, season_number=1,
                episode_number=ep_num, watched_at=datetime.now(timezone.utc),
            ))
        db.add(Watched(user_id="test-uid-1", content_type="tv", content_id=1396))
        past = date.today() - timedelta(days=1)
        db.add(Episode(id=99501, show_id=1396, season_number=2, episode_number=1,
                       name="x", air_date=past))
        db.commit()

        with patch("app.services.episode_service.send_new_season_available_email") as mock_email:
            check_and_reactivate_watched_shows(db)

        mock_email.assert_not_called()

    def test_email_exception_does_not_break_reactivation(
        self, db, seed_users, seed_show
    ):
        from app.models.watched import Watched
        from app.models.episode import Episode
        from app.models.episode_watched import EpisodeWatched
        from app.models.show import Show
        from app.models.user import User
        from app.services.episode_service import check_and_reactivate_watched_shows

        show = db.query(Show).filter_by(id=1396).first()
        show.in_production = True
        user = db.query(User).filter_by(id="test-uid-1").first()
        user.email_notifications = True

        for ep_num in (1, 2):
            db.add(EpisodeWatched(
                user_id="test-uid-1", show_id=1396, season_number=1,
                episode_number=ep_num, watched_at=datetime.now(timezone.utc),
            ))
        db.add(Watched(user_id="test-uid-1", content_type="tv", content_id=1396))
        past = date.today() - timedelta(days=1)
        db.add(Episode(id=99502, show_id=1396, season_number=2, episode_number=1,
                       name="x", air_date=past))
        db.commit()

        with patch(
            "app.services.episode_service.send_new_season_available_email",
            side_effect=Exception("smtp down"),
        ):
            # Should not raise
            check_and_reactivate_watched_shows(db)

    def test_show_id_limits_reactivation_to_that_show(self, db, seed_users):
        from app.models.episode import Episode
        from app.models.show import Show
        from app.models.watched import Watched
        from app.models.watchlist import Watchlist
        from app.services.episode_service import check_and_reactivate_watched_shows

        past = date.today() - timedelta(days=1)
        for show_id in (50, 51):
            db.add(Show(id=show_id, name=f"S{show_id}", in_production=True, tracking_count=0))
            db.flush()
            db.add(Episode(id=show_id * 100, show_id=show_id, season_number=1,
                           episode_number=1, name="Pilot", air_date=past))
            db.add(Watched(
                user_id="test-uid-1", content_type="tv", content_id=show_id,
                watched_at=datetime.now(timezone.utc) - timedelta(days=10),
            ))
        db.commit()

        with patch("app.services.episode_service.send_new_season_available_email"):
            check_and_reactivate_watched_shows(db, show_id=50)

        db.expire_all()
        assert db.query(Watchlist).filter_by(content_id=50).first() is not None
        assert db.query(Watched).filter_by(content_id=50).first() is None
        assert db.query(Watched).filter_by(content_id=51).first() is not None
        assert db.query(Watchlist).filter_by(content_id=51).first() is None


class TestReactivationDetails:
    """Which season and premiere date a reactivation reports, the unaired
    edge cases, and that the check doesn't load episodes into memory."""

    def _watched_s1(self, db):
        from app.models.episode_watched import EpisodeWatched
        from app.models.show import Show
        from app.models.user import User
        from app.models.watched import Watched

        db.query(Show).filter_by(id=1396).first().in_production = True
        db.query(User).filter_by(id="test-uid-1").first().email_notifications = True
        for ep_num in (1, 2):
            db.add(EpisodeWatched(
                user_id="test-uid-1", show_id=1396, season_number=1,
                episode_number=ep_num, watched_at=datetime.now(timezone.utc),
            ))
        db.add(Watched(user_id="test-uid-1", content_type="tv", content_id=1396))

    def _run(self, db):
        from app.services.episode_service import check_and_reactivate_watched_shows
        with patch("app.services.episode_service.send_new_season_available_email") as mock_email:
            check_and_reactivate_watched_shows(db)
        return mock_email

    def _still_watched(self, db):
        from app.models.watched import Watched
        db.expire_all()
        return db.query(Watched).filter_by(content_id=1396).first() is not None

    def test_email_names_first_new_season_and_its_premiere(self, db, seed_users, seed_show):
        from app.models.episode import Episode
        self._watched_s1(db)
        s2e1 = date.today() - timedelta(days=3)
        db.add_all([
            Episode(id=99601, show_id=1396, season_number=2, episode_number=2,
                    air_date=date.today() - timedelta(days=1)),
            Episode(id=99602, show_id=1396, season_number=2, episode_number=1, air_date=s2e1),
            Episode(id=99603, show_id=1396, season_number=3, episode_number=1,
                    air_date=date.today() + timedelta(days=200)),
        ])
        db.commit()

        mock_email = self._run(db)

        shows = mock_email.call_args.kwargs["shows"]
        assert [(s["show_id"], s["season_number"], s["premiere_date"]) for s in shows] == [
            (1396, 2, str(s2e1)),
        ]

    def test_unaired_episode_in_a_watched_season_does_not_reactivate(
        self, db, seed_users, seed_show
    ):
        from app.models.episode import Episode
        self._watched_s1(db)
        db.add_all([
            Episode(id=99611, show_id=1396, season_number=1, episode_number=3,
                    air_date=date.today() + timedelta(days=5)),
            Episode(id=99612, show_id=1396, season_number=1, episode_number=4, air_date=None),
        ])
        db.commit()

        mock_email = self._run(db)

        assert self._still_watched(db)
        mock_email.assert_not_called()

    def test_announced_future_season_reactivates_with_its_date(self, db, seed_users, seed_show):
        from app.models.episode import Episode
        self._watched_s1(db)
        premiere = date.today() + timedelta(days=30)
        db.add(Episode(id=99621, show_id=1396, season_number=2, episode_number=1, air_date=premiere))
        db.commit()

        mock_email = self._run(db)

        assert not self._still_watched(db)
        assert mock_email.call_args.kwargs["shows"][0]["premiere_date"] == str(premiere)

    def test_does_not_load_episodes_into_memory(self, db, seed_users, seed_show):
        """It used to load every episode of every in-production watched show,
        plus every episode_watched row, into Python on each nightly run."""
        from app.models.episode import Episode
        from app.models.episode_watched import EpisodeWatched
        self._watched_s1(db)
        db.add(Episode(id=99631, show_id=1396, season_number=2, episode_number=1,
                       air_date=date.today() - timedelta(days=1)))
        db.commit()
        db.expunge_all()
        loaded = []

        def _count(target, _context):
            loaded.append(type(target).__name__)

        event.listen(Episode, "load", _count)
        event.listen(EpisodeWatched, "load", _count)
        try:
            self._run(db)
        finally:
            event.remove(Episode, "load", _count)
            event.remove(EpisodeWatched, "load", _count)

        assert loaded == []
        assert not self._still_watched(db)


class TestReactivationBaseline:
    """An already-aired episode only counts as new if it aired on or after the
    day the show entered the user's Watched list, so un-ticking an old episode
    or importing a show with no episode history doesn't bring it back."""

    WATCHED_DAY = date.today() - timedelta(days=30)

    def _setup(self, db, *, watched_at="default", marked=(1, 2)):
        from app.models.episode_watched import EpisodeWatched
        from app.models.show import Show
        from app.models.user import User
        from app.models.watched import Watched

        if watched_at == "default":
            watched_at = datetime.combine(
                self.WATCHED_DAY, datetime.min.time(), tzinfo=timezone.utc
            ) + timedelta(hours=15)
        db.query(Show).filter_by(id=1396).first().in_production = True
        db.query(User).filter_by(id="test-uid-1").first().email_notifications = True
        for ep_num in marked:
            db.add(EpisodeWatched(
                user_id="test-uid-1", show_id=1396, season_number=1,
                episode_number=ep_num, watched_at=datetime.now(timezone.utc),
            ))
        db.add(Watched(
            user_id="test-uid-1", content_type="tv", content_id=1396,
            watched_at=watched_at,
        ))

    def _candidates(self, db):
        from app.services.episode_service import _reactivation_candidates
        db.commit()
        return _reactivation_candidates(db, date.today())

    def _add_episode(self, db, eid, season, number, air_date):
        from app.models.episode import Episode
        db.add(Episode(id=eid, show_id=1396, season_number=season,
                       episode_number=number, air_date=air_date))

    def test_unmarking_an_episode_that_aired_before_watching_is_not_new(
        self, db, seed_users, seed_show
    ):
        """S1E2 aired in 2008; un-ticking it must not bring the show back."""
        from app.models.watched import Watched
        from app.models.watchlist import Watchlist
        from app.services.episode_service import check_and_reactivate_watched_shows

        self._setup(db, marked=(1,))  # S1E2 is the un-ticked one
        db.commit()

        with patch("app.services.episode_service.send_new_season_available_email") as mock_email:
            check_and_reactivate_watched_shows(db)

        db.expire_all()
        assert db.query(Watched).filter_by(content_id=1396).first() is not None
        assert db.query(Watchlist).filter_by(content_id=1396).first() is None
        mock_email.assert_not_called()

    def test_episode_aired_after_watching_is_new(self, db, seed_users, seed_show):
        self._setup(db)
        self._add_episode(db, 99701, 1, 3, self.WATCHED_DAY + timedelta(days=5))

        assert [(c.season_number, c.air_date) for c in self._candidates(db)] == [
            (1, self.WATCHED_DAY + timedelta(days=5))
        ]

    def test_episode_aired_on_the_day_of_watching_is_new(self, db, seed_users, seed_show):
        """watched_at carries a time of day; only the date is compared."""
        self._setup(db)
        self._add_episode(db, 99702, 1, 3, self.WATCHED_DAY)

        assert len(self._candidates(db)) == 1

    def test_episode_aired_the_day_before_watching_is_not_new(self, db, seed_users, seed_show):
        self._setup(db)
        self._add_episode(db, 99703, 1, 3, self.WATCHED_DAY - timedelta(days=1))

        assert self._candidates(db) == []

    def test_unaired_episode_in_a_later_season_is_new(self, db, seed_users, seed_show):
        self._setup(db)
        premiere = date.today() + timedelta(days=60)
        self._add_episode(db, 99704, 2, 1, premiere)

        assert [(c.season_number, c.air_date) for c in self._candidates(db)] == [(2, premiere)]

    def test_no_marked_episodes_and_everything_aired_before_watching_is_not_new(
        self, db, seed_users, seed_show
    ):
        """A show added to Watched with no episode history (e.g. an import)."""
        self._setup(db, marked=())

        assert self._candidates(db) == []

    def test_no_marked_episodes_future_season_does_not_count_as_a_new_season(
        self, db, seed_users, seed_show
    ):
        """With nothing marked there's no latest season to be past; only the
        baseline rule applies, and an unaired episode never meets it."""
        self._setup(db, marked=())
        self._add_episode(db, 99705, 2, 1, date.today() + timedelta(days=60))

        assert self._candidates(db) == []

    def test_no_marked_episodes_episode_aired_after_watching_is_new(
        self, db, seed_users, seed_show
    ):
        self._setup(db, marked=())
        self._add_episode(db, 99706, 2, 1, self.WATCHED_DAY + timedelta(days=3))

        assert [c.season_number for c in self._candidates(db)] == [2]

    def test_null_watched_at_keeps_the_old_rule(self, db, seed_users, seed_show):
        from app.models.watched import Watched

        self._setup(db)
        db.commit()
        db.query(Watched).update({Watched.watched_at: None})
        self._add_episode(db, 99707, 1, 3, date(2010, 1, 1))

        assert [(c.season_number, c.air_date) for c in self._candidates(db)] == [
            (1, date(2010, 1, 1))
        ]


class TestSyncHandlesReissuedEpisodeIds:
    """TMDb sometimes reissues an episode under a new id while keeping its
    (season, episode) position. Inserting it again broke the
    uq_show_season_episode constraint and failed the whole sync."""

    def _season_payload(self, episodes):
        return {"episodes": [
            {"id": eid, "episode_number": num, "name": f"E{num}", "air_date": None}
            for eid, num in episodes
        ]}

    def _positions(self, db):
        from app.models.episode import Episode

        db.expire_all()
        return sorted(
            (e.season_number, e.episode_number)
            for e in db.query(Episode).filter_by(show_id=1396)
        )

    def test_full_show_sync(self, db, seed_show):
        from app.services.episode_service import sync_show_episodes

        # S1E1 comes back under a new id; S1E3 is genuinely new.
        payload = self._season_payload([(999001, 1), (62086, 2), (999003, 3)])
        with patch("app.services.episode_service.get", return_value=payload):
            sync_show_episodes(db, 1396)

        assert self._positions(db) == [(1, 1), (1, 2), (1, 3)]

    def test_single_season_sync(self, db, seed_show):
        from app.services.episode_service import sync_season_episodes

        payload = self._season_payload([(999001, 1), (62086, 2), (999003, 3)])
        with patch("app.services.episode_service.get", return_value=payload):
            sync_season_episodes(db, 1396, 1)

        assert self._positions(db) == [(1, 1), (1, 2), (1, 3)]


class TestSeasonSyncQueryCount:
    def test_new_episodes_are_not_looked_up_one_by_one(self, db, seed_show, count_queries):
        from app.services.episode_service import sync_season_episodes

        payload = {"episodes": [
            {"id": 800000 + n, "episode_number": n, "name": f"E{n}", "air_date": None}
            for n in range(3, 23)  # 20 episodes not stored yet
        ]}
        with patch("app.services.episode_service.get", return_value=payload), \
             count_queries() as q:
            sync_season_episodes(db, 1396, 1)

        # Was one SELECT per episode on top of the fixed queries.
        assert q.value < 15, f"{q.value} queries for a 20-episode season"
