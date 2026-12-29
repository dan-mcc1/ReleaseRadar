"""Stored title pages (title_doc): the show and movie pages read TMDb's data
from the database, refresh it in the background, and keep only what the
pages show."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

from app.models.title_doc import TitleDoc
from app.services import title_doc_service

TMDB_GET = "app.services.title_doc_service.get"
ENQUEUE = "app.services.title_doc_service.enqueue"


def _movie(**extra):
    return {"id": 42, "title": "Dune", "budget": 165_000_000, "images": {"logos": []}, **extra}


def _age(db, kind, tmdb_id, **ages):
    row = db.get(TitleDoc, (kind, tmdb_id))
    for column, delta in ages.items():
        setattr(row, column, datetime.now(timezone.utc) - delta)
    db.commit()


def _not_found():
    request = httpx.Request("GET", "https://api.themoviedb.org/3/movie/42")
    return httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))


class TestReadPath:
    def test_first_view_fetches_and_stores(self, client, db):
        with patch(TMDB_GET, return_value=_movie()) as tmdb:
            r = client.get("/movies/42/info")
        assert r.status_code == 200
        assert r.json()["title"] == "Dune"
        tmdb.assert_called_once()
        assert tmdb.call_args.kwargs["params"]["append_to_response"] == title_doc_service.APPEND["movie"]
        assert db.get(TitleDoc, ("movie", 42)).doc["budget"] == 165_000_000

    def test_fresh_copy_is_served_without_tmdb(self, client):
        with patch(TMDB_GET, return_value=_movie()):
            client.get("/movies/42/info")
        with patch(TMDB_GET) as tmdb, patch(ENQUEUE) as enqueue:
            r = client.get("/movies/42/info")
        assert r.json()["title"] == "Dune"
        tmdb.assert_not_called()
        enqueue.assert_not_called()

    def test_stale_copy_is_served_and_one_refresh_queued(self, client, db):
        with patch(TMDB_GET, return_value=_movie()):
            client.get("/movies/42/info")
        _age(db, "movie", 42, fetched_at=timedelta(days=6, hours=1))

        with patch(TMDB_GET) as tmdb, patch(ENQUEUE) as enqueue:
            first = client.get("/movies/42/info")
            second = client.get("/movies/42/info")

        assert first.json()["title"] == second.json()["title"] == "Dune"
        tmdb.assert_not_called()
        assert enqueue.call_count == 2
        _, task, args = enqueue.call_args_list[0].args
        assert task == "refresh_title_doc"
        assert args == {"kind": "movie", "tmdb_id": 42}
        # Same key both times, so the queue holds one job however many view it.
        keys = {c.kwargs["idempotency_key"] for c in enqueue.call_args_list}
        assert len(keys) == 1

    def test_stale_copy_still_served_when_queueing_fails(self, client, db):
        with patch(TMDB_GET, return_value=_movie()):
            client.get("/movies/42/info")
        _age(db, "movie", 42, fetched_at=timedelta(days=6, hours=1))
        with patch(ENQUEUE, side_effect=RuntimeError("queue down")):
            r = client.get("/movies/42/info")
        assert r.status_code == 200

    def test_show_page_merges_db_season_end_dates(self, client, db, seed_show):
        from app.models.season import Season

        db.add(Season(id=99001, show_id=1396, season_number=1, end_date=datetime(2008, 3, 9).date()))
        db.commit()
        payload = {"id": 1396, "name": "Breaking Bad", "images": {"logos": []},
                   "seasons": [{"id": 99001, "season_number": 1}]}
        with patch(TMDB_GET, return_value=payload):
            r = client.get("/tv/1396/full")
        assert r.json()["seasons"][0]["end_date"] == "2008-03-09"
        # The merge is per request; the stored doc stays TMDb's.
        assert "end_date" not in db.get(TitleDoc, ("tv", 1396)).doc["seasons"][0]

    def test_unknown_title_is_a_404_and_not_stored(self, client, db):
        with patch(TMDB_GET, side_effect=_not_found()):
            r = client.get("/movies/42/info")
        assert r.status_code == 404
        assert db.get(TitleDoc, ("movie", 42)) is None


class TestStaleCap:
    def test_week_old_copy_is_fetched_again_first(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.get_doc(db, "movie", 42)
        _age(db, "movie", 42, fetched_at=timedelta(days=8))
        with patch(TMDB_GET, return_value=_movie(budget=1)) as tmdb, patch(ENQUEUE) as enqueue:
            doc = title_doc_service.get_doc(db, "movie", 42)
        assert doc["budget"] == 1
        tmdb.assert_called_once()
        enqueue.assert_not_called()

    def test_week_old_copy_served_when_tmdb_fails(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.get_doc(db, "movie", 42)
        _age(db, "movie", 42, fetched_at=timedelta(days=8))
        with patch(TMDB_GET, side_effect=httpx.ConnectError("down")), patch(ENQUEUE) as enqueue:
            doc = title_doc_service.get_doc(db, "movie", 42)
        assert doc["budget"] == 165_000_000
        enqueue.assert_called_once()

    def test_week_old_copy_of_a_deleted_title_is_a_404(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.get_doc(db, "movie", 42)
        _age(db, "movie", 42, fetched_at=timedelta(days=8))
        with patch(TMDB_GET, side_effect=_not_found()):
            with pytest.raises(httpx.HTTPStatusError):
                title_doc_service.get_doc(db, "movie", 42)


class TestConnectionUse:
    def test_no_transaction_is_open_during_the_tmdb_call(self, db):
        db.get(TitleDoc, ("movie", 1))  # the route's session has begun one
        seen = []

        def tmdb(path, **_):
            seen.append(db.in_transaction())
            return _movie()

        with patch(TMDB_GET, side_effect=tmdb):
            title_doc_service.get_doc(db, "movie", 42)
        assert seen == [False]

    def test_refresh_key_changes_daily(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.get_doc(db, "movie", 42)
        _age(db, "movie", 42, fetched_at=timedelta(days=6, hours=1))
        with patch(ENQUEUE) as enqueue:
            title_doc_service.get_doc(db, "movie", 42)
        today = datetime.now(timezone.utc).date().isoformat()
        assert enqueue.call_args.kwargs["idempotency_key"].endswith(today)

    def test_returned_doc_is_a_copy(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.get_doc(db, "movie", 42)
        title_doc_service.get_doc(db, "movie", 42)["title"] = "changed"
        assert title_doc_service.get_doc(db, "movie", 42)["title"] == "Dune"


class TestLastViewed:
    def test_touched_at_most_once_a_day(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.get_doc(db, "movie", 42)
        _age(db, "movie", 42, last_viewed_at=timedelta(hours=2))
        before = db.get(TitleDoc, ("movie", 42)).last_viewed_at
        title_doc_service.get_doc(db, "movie", 42)
        db.expire_all()
        assert db.get(TitleDoc, ("movie", 42)).last_viewed_at == before

        _age(db, "movie", 42, last_viewed_at=timedelta(days=2))
        title_doc_service.get_doc(db, "movie", 42)
        db.expire_all()
        touched = db.get(TitleDoc, ("movie", 42)).last_viewed_at.replace(tzinfo=timezone.utc)
        assert datetime.now(timezone.utc) - touched < timedelta(minutes=1)


class TestRefresh:
    def test_unchanged_content_keeps_changed_at(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.fetch_and_store(db, "movie", 42)
        _age(db, "movie", 42, changed_at=timedelta(days=5), fetched_at=timedelta(days=5))
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.refresh(db, "movie", 42)
        db.expire_all()
        row = db.get(TitleDoc, ("movie", 42))
        now = datetime.now(timezone.utc)
        assert now - row.changed_at.replace(tzinfo=timezone.utc) > timedelta(days=4)
        assert now - row.fetched_at.replace(tzinfo=timezone.utc) < timedelta(minutes=1)

    def test_changed_content_moves_changed_at(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.fetch_and_store(db, "movie", 42)
        _age(db, "movie", 42, changed_at=timedelta(days=5))
        with patch(TMDB_GET, return_value=_movie(budget=1)):
            title_doc_service.refresh(db, "movie", 42)
        db.expire_all()
        row = db.get(TitleDoc, ("movie", 42))
        assert row.doc["budget"] == 1
        assert datetime.now(timezone.utc) - row.changed_at.replace(tzinfo=timezone.utc) < timedelta(minutes=1)

    def test_title_gone_from_tmdb_loses_its_doc(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.fetch_and_store(db, "movie", 42)
        with patch(TMDB_GET, side_effect=_not_found()):
            title_doc_service.refresh(db, "movie", 42)
        assert db.get(TitleDoc, ("movie", 42)) is None

    def test_other_errors_raise_so_the_job_retries(self, db):
        with patch(TMDB_GET, return_value=_movie()):
            title_doc_service.fetch_and_store(db, "movie", 42)
        with patch(TMDB_GET, side_effect=httpx.ConnectError("down")):
            with pytest.raises(httpx.ConnectError):
                title_doc_service.refresh(db, "movie", 42)
        assert db.get(TitleDoc, ("movie", 42)) is not None

    def test_job_runs_the_refresh(self):
        from app.jobs.catalog import refresh_title_doc

        with patch("app.jobs.catalog.refresh_doc") as refresh:
            refresh_title_doc(kind="tv", tmdb_id=7)
        assert refresh.call_args.args[1:] == ("tv", 7)


class TestPrune:
    def test_deletes_only_docs_unviewed_for_90_days(self, db):
        with patch(TMDB_GET, side_effect=lambda path, **_: {"id": int(path.rsplit("/", 1)[1])}):
            title_doc_service.fetch_and_store(db, "movie", 1)
            title_doc_service.fetch_and_store(db, "movie", 2)
        _age(db, "movie", 1, last_viewed_at=timedelta(days=91))
        _age(db, "movie", 2, last_viewed_at=timedelta(days=89))

        assert title_doc_service.prune_unviewed(db) == 1
        assert db.get(TitleDoc, ("movie", 1)) is None
        assert db.get(TitleDoc, ("movie", 2)) is not None


class TestSlim:
    PAYLOAD = {
        "id": 1, "name": "X", "budget": 5, "seasons": [{"id": 9, "season_number": 1}],
        "homepage": "https://x.example",
        "images": {
            "logos": [{"iso_639_1": "fr", "file_path": "/fr.png"},
                      {"iso_639_1": "en", "file_path": "/en.png"}],
            "backdrops": [{"file_path": "/b.jpg"}] * 50,
        },
        "credits": {
            "cast": [{"id": i, "name": f"A{i}", "character": "C", "profile_path": "/p.jpg",
                      "order": i, "known_for_department": "Acting", "popularity": 3.2,
                      "credit_id": "abc", "adult": False} for i in range(60)],
            "crew": [{"id": 1, "name": "Dir", "job": "Director", "department": "Directing"},
                     {"id": 2, "name": "Grip", "job": "Key Grip", "department": "Crew"}],
        },
        "videos": {"results": [
            {"id": "v1", "key": "abc", "name": "Trailer", "site": "YouTube", "type": "Trailer",
             "official": True, "iso_639_1": "en", "size": 1080},
            {"id": "v2", "key": "zzz", "name": "Clip", "site": "Vimeo", "type": "Clip", "official": False},
        ]},
        "recommendations": {"results": [
            {"id": 5, "name": "Y", "poster_path": "/y.jpg", "genre_ids": [18],
             "overview": "long text " * 50, "original_language": "en", "popularity": 9.0},
        ]},
        "watch/providers": {"results": {
            "US": {"link": "https://tmdb/watch", "flatrate": [
                {"provider_id": 8, "provider_name": "Netflix", "logo_path": "/n.png"}]},
            "GB": {"flatrate": [{"provider_id": 8, "provider_name": "Netflix"}]},
        }},
        "content_ratings": {"results": [{"iso_3166_1": "US", "rating": "TV-MA"},
                                        {"iso_3166_1": "DE", "rating": "16"}]},
    }

    def _slim(self, db):
        import copy
        return title_doc_service.slim(copy.deepcopy(self.PAYLOAD), db)

    def test_keeps_page_fields_untouched(self, db):
        doc = self._slim(db)
        assert doc["budget"] == 5
        assert doc["homepage"] == "https://x.example"
        assert doc["seasons"] == [{"id": 9, "season_number": 1}]

    def test_images_go_after_the_english_logo_is_picked(self, db):
        doc = self._slim(db)
        assert "images" not in doc
        assert doc["logo_path"] == "/en.png"

    def test_full_cast_kept_with_card_fields_only(self, db):
        cast = self._slim(db)["credits"]["cast"]
        assert len(cast) == 60  # the Cast tab lists everyone
        assert set(cast[0]) == {"id", "name", "character", "profile_path", "order"}

    def test_crew_keeps_directors(self, db):
        assert self._slim(db)["credits"]["crew"] == [{"id": 1, "name": "Dir", "job": "Director"}]

    def test_youtube_videos_only(self, db):
        videos = self._slim(db)["videos"]["results"]
        assert [v["key"] for v in videos] == ["abc"]
        assert set(videos[0]) >= {"id", "key", "name", "site", "type", "official"}

    def test_recommendations_keep_card_fields(self, db):
        rec = self._slim(db)["recommendations"]["results"][0]
        assert rec == {"id": 5, "name": "Y", "poster_path": "/y.jpg", "genre_ids": [18]}

    def test_us_only_providers_and_ratings(self, db):
        doc = self._slim(db)
        assert list(doc["watch/providers"]["results"]) == ["US"]
        assert doc["watch/providers"]["results"]["US"]["flatrate"][0]["provider_id"] == 8
        assert doc["content_ratings"]["results"] == [{"iso_3166_1": "US", "rating": "TV-MA"}]

    def test_much_smaller(self, db):
        import json
        assert len(json.dumps(self._slim(db))) < len(json.dumps(self.PAYLOAD)) / 2


class TestOtherKinds:
    def test_sources(self):
        src = title_doc_service._source
        assert src("person", 5)[:2] == ("/person/5", {"append_to_response": title_doc_service.PERSON_APPEND})
        assert src("season:3", 1396)[:2] == ("/tv/1396/season/3", {})
        assert src("episode:3:7", 1396)[:2] == (
            "/tv/1396/season/3/episode/7", {"append_to_response": title_doc_service.EPISODE_APPEND})
        with pytest.raises(ValueError):
            src("season", 1)

    def test_season_page_is_stored_and_reused(self, client, db):
        payload = {"id": 3572, "name": "Season 1", "season_number": 1, "episodes": [
            {"id": 62085, "episode_number": 1, "name": "Pilot", "still_path": "/s.jpg",
             "runtime": 58, "air_date": "2008-01-20", "overview": "o",
             "crew": [{"id": 1, "job": "Director"}] * 20,
             "guest_stars": [{"id": 2, "name": "G"}] * 30},
        ]}
        with patch(TMDB_GET, return_value=payload) as tmdb:
            first = client.get("/tv/1396/season/1/info").json()
            second = client.get("/tv/1396/season/1/info").json()
        tmdb.assert_called_once()
        assert first == second
        ep = first["episodes"][0]
        assert "crew" not in ep and "guest_stars" not in ep
        assert ep["name"] == "Pilot" and ep["still_path"] == "/s.jpg" and ep["runtime"] == 58
        assert db.get(TitleDoc, ("season:1", 1396)) is not None

    def test_episode_page_keeps_card_fields(self, client):
        payload = {"id": 62085, "name": "Pilot", "vote_average": 8.2, "episode_type": "standard",
                   "images": {"stills": [{"file_path": "/x.jpg"}] * 10},
                   "credits": {
                       "cast": [{"id": 1, "name": "W", "character": "Walt", "profile_path": "/w.jpg",
                                 "popularity": 9, "credit_id": "x", "adult": False}],
                       "crew": [{"id": 2, "name": "V", "job": "Director", "profile_path": None,
                                 "department": "Directing", "credit_id": "y"}],
                       "guest_stars": [{"id": 3, "name": "G", "character": "Guest", "profile_path": None}],
                   },
                   "videos": {"results": [{"id": "v", "key": "k", "site": "YouTube", "type": "Clip",
                                           "official": True, "name": "n"}]}}
        with patch(TMDB_GET, return_value=payload):
            body = client.get("/tv/1396/season/1/episode/1").json()
        assert body["show_id"] == 1396
        assert body["vote_average"] == 8.2
        assert "images" not in body
        assert body["credits"]["cast"] == [
            {"id": 1, "name": "W", "character": "Walt", "profile_path": "/w.jpg"}]
        assert body["credits"]["crew"][0]["job"] == "Director"
        assert body["credits"]["guest_stars"][0]["character"] == "Guest"
        assert body["videos"]["results"][0]["key"] == "k"

    def test_person_credits_slimmed_and_sorted(self, client):
        payload = {"id": 5, "name": "Brad Pitt", "biography": "b", "birthday": "1963-12-18",
                   "external_ids": {"imdb_id": "nm0000093"},
                   "movie_credits": {"cast": [
                       {"id": 1, "title": "A", "popularity": 1.0, "overview": "long " * 100,
                        "character": "X", "release_date": "2000-01-01", "order": 0},
                       {"id": 2, "title": "B", "popularity": 9.0, "overview": "long " * 100},
                   ], "crew": []},
                   "tv_credits": {"cast": [{"id": 3, "name": "C", "episode_count": 4,
                                            "first_credit_air_date": "2001-01-01"}], "crew": []}}
        with patch(TMDB_GET, return_value=payload):
            body = client.get("/person/5/info").json()
        assert body["biography"] == "b"
        assert body["external_ids"] == {"imdb_id": "nm0000093"}
        cast = body["movie_credits"]["cast"]
        assert [c["id"] for c in cast] == [2, 1]
        assert "overview" not in cast[0]
        assert cast[1]["character"] == "X" and cast[1]["order"] == 0
        assert body["tv_credits"]["cast"][0]["episode_count"] == 4


class TestFreshnessByKind:
    def test_windows(self):
        f = title_doc_service.fresh_for
        assert f("movie") == f("person") == timedelta(days=6) < title_doc_service.SERVE_STALE_FOR
        assert f("tv") == timedelta(hours=6)
        assert f("season:2") == f("episode:2:3") == timedelta(hours=3)

    def test_a_four_hour_old_season_is_refreshed(self, db):
        with patch(TMDB_GET, return_value={"id": 1, "episodes": []}):
            title_doc_service.get_doc(db, "season:1", 1396)
        _age(db, "season:1", 1396, fetched_at=timedelta(hours=4))
        with patch(ENQUEUE) as enqueue:
            title_doc_service.get_doc(db, "season:1", 1396)
        enqueue.assert_called_once()

    def test_episode_page_is_a_503_while_tmdb_is_down(self, client):
        from app.services.tmdb_client import TMDbUnavailable
        with patch(TMDB_GET, side_effect=TMDbUnavailable("down")):
            r = client.get("/tv/1396/season/1/episode/1")
        assert r.status_code == 503
