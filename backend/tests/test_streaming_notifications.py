"""
Tests for app.services.streaming_notification_service.

Covers:
  - _diff_and_update_providers: adds new flatrate, detects removed, deletes
    stale, falls back to DB lookup for removed provider names
  - ensure_providers_populated: skip when stored, swallows errors
  - ensure_providers_populated_bg: opens its own session
  - refresh_streaming_providers: end-to-end sweep, fan-out to watchlist +
    currently-watching users, respects per-user prefs (email + push)
"""

from datetime import date
from unittest.mock import patch, MagicMock

import pytest


def _seed_user(db, uid="user-1", email_notifications=True,
               notify_streaming_changes=True,
               push_notifications_enabled=False,
               push_notify_streaming_changes=True,
               email="u@t.com", subscription_tier="free"):
    from app.models.user import User
    u = User(
        id=uid, username=f"u-{uid}", email=email,
        subscription_tier=subscription_tier,
        email_notifications=email_notifications,
        notify_streaming_changes=notify_streaming_changes,
        push_notifications_enabled=push_notifications_enabled,
        push_notify_streaming_changes=push_notify_streaming_changes,
    )
    db.add(u)
    db.commit()
    return u


def _seed_movie(db, mid=100, title="Movie"):
    from app.models.movie import Movie
    m = Movie(id=mid, title=title, status="Released", tracking_count=0, vote_average=0.0)
    db.add(m)
    db.commit()
    return m


def _seed_show(db, sid=200, name="Show"):
    from app.models.show import Show
    s = Show(id=sid, name=name, tracking_count=0, vote_average=0.0)
    db.add(s)
    db.commit()
    return s


def _watchlist(db, user_id, content_id, content_type, notify=True):
    from app.models.watchlist import Watchlist
    db.add(Watchlist(
        user_id=user_id, content_id=content_id,
        content_type=content_type, notify=notify,
    ))
    db.commit()


def _cw(db, user_id, content_id, content_type):
    from app.models.currently_watching import CurrentlyWatching
    db.add(CurrentlyWatching(
        user_id=user_id, content_id=content_id, content_type=content_type,
    ))
    db.commit()


def _provider_response(flatrate=(), rent=(), buy=()):
    """Build a TMDb-shape /watch/providers response for the US."""
    def _p(items):
        return [
            {"provider_id": pid, "provider_name": pname, "logo_path": f"/p{pid}.png"}
            for pid, pname in items
        ]
    return {
        "watch/providers": {
            "results": {
                "US": {
                    "flatrate": _p(flatrate),
                    "rent": _p(rent),
                    "buy": _p(buy),
                }
            }
        }
    }


# ── _diff_and_update_providers ────────────────────────────────────────────


class TestDiffAndUpdateProviders:
    def test_adds_new_flatrate_provider(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == ["Netflix"]
        assert removed == []
        assert db.query(Provider).filter_by(id=8).first().name == "Netflix"
        assert db.query(MovieProvider).filter_by(movie_id=1, provider_id=8).first().flatrate is True

    def test_detects_removed_flatrate(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        # Empty fresh -> Netflix removed
        fresh = _provider_response()["watch/providers"]["results"]["US"]
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == ["Netflix"]
        # Stale junction row should be deleted
        assert db.query(MovieProvider).filter_by(movie_id=1).count() == 0

    def test_detects_added_and_removed_simultaneously(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(Provider(id=15, name="Hulu"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        fresh = _provider_response(flatrate=[(15, "Hulu")])["watch/providers"]["results"]["US"]
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == ["Hulu"]
        assert removed == ["Netflix"]

    def test_flatrate_to_rent_only_counts_as_removed(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        # Now Netflix is rent only — flatrate False
        fresh = _provider_response(rent=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == ["Netflix"]
        # Junction row should still exist but flatrate False
        row = db.query(MovieProvider).filter_by(movie_id=1, provider_id=8).first()
        assert row is not None
        assert row.flatrate is False
        assert row.rent is True

    def test_tv_uses_show_provider(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import ShowProvider

        _seed_show(db, sid=10)
        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        added, removed = _diff_and_update_providers(db, 10, "tv", fresh)
        db.commit()
        assert added == ["Netflix"]
        assert db.query(ShowProvider).filter_by(show_id=10, provider_id=8).first() is not None

    def test_empty_in_and_out_returns_empty_lists(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers

        _seed_movie(db, mid=1)
        added, removed = _diff_and_update_providers(db, 1, "movie", {})
        assert added == []
        assert removed == []


# ── _diff_and_update_providers: provider variants ─────────────────────────


def _us(**kwargs):
    return _provider_response(**kwargs)["watch/providers"]["results"]["US"]


def _stored_ids(db, movie_id=1):
    from app.models.provider import MovieProvider
    return sorted(
        r.provider_id for r in db.query(MovieProvider).filter_by(movie_id=movie_id).all()
    )


class TestDiffCanonicalProviders:
    def test_netflix_variant_alongside_netflix_is_not_an_arrival(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        fresh = _us(flatrate=[(8, "Netflix"), (1796, "Netflix Standard with Ads")])
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == []
        assert _stored_ids(db) == [8]
        assert db.query(Provider).filter_by(id=1796).first() is None

    def test_paramount_variants_match_ingested_canonical_row(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=2616, name="Paramount+"))
        db.add(MovieProvider(movie_id=1, provider_id=2616, flatrate=True))
        db.commit()

        fresh = _us(flatrate=[
            (531, "Paramount+"),
            (582, "Paramount+ Amazon Channel"),
            (2303, "Paramount Plus Premium"),
        ])
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == []
        assert _stored_ids(db) == [2616]

    def test_legacy_variant_rows_are_cleaned_without_an_alert(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(Provider(id=1796, name="Netflix Standard with Ads"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.add(MovieProvider(movie_id=1, provider_id=1796, flatrate=True))
        db.commit()

        fresh = _us(flatrate=[(8, "Netflix"), (1796, "Netflix Standard with Ads")])
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == []
        assert _stored_ids(db) == [8]

    def test_legacy_variant_only_row_is_replaced_by_canonical_without_an_alert(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=1796, name="Netflix Standard with Ads"))
        db.add(MovieProvider(movie_id=1, provider_id=1796, flatrate=True))
        db.commit()

        fresh = _us(flatrate=[(8, "Netflix"), (1796, "Netflix Standard with Ads")])
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == []
        assert _stored_ids(db) == [8]

    def test_real_arrival_via_variant_uses_canonical_name(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        fresh = _us(flatrate=[(8, "Netflix"), (1825, "HBO Max Amazon Channel")])
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == ["Max"]
        assert removed == []
        assert _stored_ids(db) == [8, 384]

    def test_real_departure_uses_canonical_name(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(Provider(id=384, name="Max"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.add(MovieProvider(movie_id=1, provider_id=384, flatrate=True))
        db.commit()

        added, removed = _diff_and_update_providers(
            db, 1, "movie", _us(flatrate=[(8, "Netflix")])
        )
        db.commit()
        assert added == []
        assert removed == ["Max"]
        assert _stored_ids(db) == [8]

    def test_variant_disappearing_while_service_stays_is_silent(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        both = _us(flatrate=[(8, "Netflix"), (1796, "Netflix Standard with Ads")])
        assert _diff_and_update_providers(db, 1, "movie", both) == ([], [])
        db.commit()
        only_netflix = _us(flatrate=[(8, "Netflix")])
        assert _diff_and_update_providers(db, 1, "movie", only_netflix) == ([], [])
        db.commit()
        assert _stored_ids(db) == [8]

    def test_rent_and_buy_via_variant_set_flags_on_canonical_row(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=9, name="Amazon Prime Video"))
        db.commit()

        fresh = _us(
            rent=[(10, "Amazon Video")],
            buy=[(10, "Amazon Video")],
        )
        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == []
        row = db.query(MovieProvider).filter_by(movie_id=1).one()
        assert row.provider_id == 9
        assert (row.flatrate, row.rent, row.buy) == (False, True, True)

    def test_flags_are_ored_across_variants(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import MovieProvider

        _seed_movie(db, mid=1)
        fresh = _us(
            flatrate=[(1796, "Netflix Standard with Ads")],
            rent=[(8, "Netflix")],
        )
        added, _ = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == ["Netflix"]
        row = db.query(MovieProvider).filter_by(movie_id=1).one()
        assert (row.provider_id, row.flatrate, row.rent, row.buy) == (8, True, True, False)

    def test_existing_provider_name_and_logo_not_overwritten_by_variant(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix", logo_path="/good.png"))
        db.commit()

        _diff_and_update_providers(
            db, 1, "movie", _us(flatrate=[(1796, "Netflix Standard with Ads")])
        )
        db.commit()
        p = db.query(Provider).filter_by(id=8).one()
        assert (p.name, p.logo_path) == ("Netflix", "/good.png")

    def test_tv_variants_collapse_too(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import Provider, ShowProvider

        _seed_show(db, sid=10)
        db.add(Provider(id=2616, name="Paramount+"))
        db.add(ShowProvider(show_id=10, provider_id=2616, flatrate=True))
        db.commit()

        fresh = _us(flatrate=[(531, "Paramount+"), (582, "Paramount+ Amazon Channel")])
        assert _diff_and_update_providers(db, 10, "tv", fresh) == ([], [])
        db.commit()
        ids = [r.provider_id for r in db.query(ShowProvider).filter_by(show_id=10)]
        assert ids == [2616]

    def test_ingest_then_refresh_does_not_alert(self, db):
        # The regression: ingest stores canonical ids, and the next day's
        # refresh of the same payload used to report the variants as arrivals.
        from app.services.media_upsert import _upsert_providers
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import MovieProvider

        _seed_movie(db, mid=1)
        fresh = _us(
            flatrate=[
                (8, "Netflix"),
                (1796, "Netflix Standard with Ads"),
                (531, "Paramount+"),
                (582, "Paramount+ Amazon Channel"),
                (2303, "Paramount Plus Premium"),
            ],
            rent=[(10, "Amazon Video")],
        )
        _upsert_providers(db, fresh, MovieProvider, movie_id=1)
        db.commit()
        assert _stored_ids(db) == [8, 9, 2616]

        added, removed = _diff_and_update_providers(db, 1, "movie", fresh)
        db.commit()
        assert added == []
        assert removed == []
        assert _stored_ids(db) == [8, 9, 2616]


# ── ensure_providers_populated ────────────────────────────────────────────


class TestEnsureProvidersPopulated:
    def test_skips_when_already_stored(self, db):
        from app.services import streaming_notification_service as svc
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1)
        db.add(Provider(id=8, name="Netflix"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        with patch.object(svc, "_fetch_fresh_us_providers") as mock_fetch:
            svc.ensure_providers_populated(db, 1, "movie")
            mock_fetch.assert_not_called()

    def test_populates_when_empty(self, db):
        from app.services import streaming_notification_service as svc
        from app.models.provider import MovieProvider

        _seed_movie(db, mid=1)
        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            svc.ensure_providers_populated(db, 1, "movie")
        # caller commits — we'll commit here ourselves to make it visible
        db.commit()
        assert db.query(MovieProvider).count() == 1

    def test_swallows_errors(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        with patch.object(
            svc, "_fetch_fresh_us_providers", side_effect=RuntimeError("api down")
        ):
            # Should not raise
            svc.ensure_providers_populated(db, 1, "movie")


class TestEnsureProvidersPopulatedBg:
    def test_uses_own_session(self):
        from app.services import streaming_notification_service as svc

        fake_db = MagicMock()
        with patch.object(svc, "SessionLocal", return_value=fake_db):
            with patch.object(svc, "ensure_providers_populated") as mock_ensure:
                svc.ensure_providers_populated_bg(1, "movie")
                mock_ensure.assert_called_once_with(fake_db, 1, "movie")
                fake_db.commit.assert_called_once()
                fake_db.close.assert_called_once()

    def test_rolls_back_on_error(self):
        from app.services import streaming_notification_service as svc

        fake_db = MagicMock()
        with patch.object(svc, "SessionLocal", return_value=fake_db):
            with patch.object(
                svc, "ensure_providers_populated",
                side_effect=RuntimeError("boom"),
            ):
                svc.ensure_providers_populated_bg(1, "movie")
                fake_db.rollback.assert_called_once()
                fake_db.close.assert_called_once()


# ── refresh_streaming_providers ───────────────────────────────────────────


class TestRefreshStreamingProviders:
    def test_no_tracked_content_returns(self, db):
        from app.services import streaming_notification_service as svc

        with patch.object(svc, "_fetch_fresh_us_providers") as mock_fetch:
            svc.refresh_streaming_providers(db)
            mock_fetch.assert_not_called()

    def test_watched_shows_in_production_are_refreshed_silently(self, db):
        """My services needs fresh providers for finished shows still in
        production; their trackers get no change alert for them."""
        from app.models.provider import Provider
        from app.models.show import Show
        from app.models.watched import Watched
        from app.services import streaming_notification_service as svc

        _seed_user(db, uid="u1")
        _seed_show(db, sid=300, name="Returning")
        _seed_show(db, sid=301, name="Ended")
        db.query(Show).filter_by(id=300).update({"in_production": True})
        db.query(Show).filter_by(id=301).update({"in_production": False})
        db.add_all([
            Provider(id=15, name="Hulu"),
            Watched(user_id="u1", content_type="tv", content_id=300),
            Watched(user_id="u1", content_type="tv", content_id=301),
        ])
        db.commit()

        fetched = []

        def fake_fetch(content_id, content_type):
            fetched.append((content_id, content_type))
            return _us(flatrate=[(15, "Hulu")])

        with patch.object(svc, "_fetch_fresh_us_providers", side_effect=fake_fetch), \
             patch.object(svc, "enqueue_many") as enqueue:
            svc.refresh_streaming_providers(db)

        assert fetched == [(300, "tv")]
        assert enqueue.call_args.args[2] == []  # no alerts queued

    def test_no_changes_does_not_query_users(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1")
        _watchlist(db, "u1", 1, "movie")

        with patch.object(svc, "_fetch_fresh_us_providers", return_value={}):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_not_called()

    def test_new_provider_on_two_titles_is_stored_once(self, db):
        """A provider new to the database (a just-launched service; 9999 stands
        in for the one that killed a dev run) on two tracked titles in one run
        is inserted once, not once per title."""
        from app.models.provider import Provider
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1, title="A")
        _seed_movie(db, mid=2, title="B")
        _seed_user(db, uid="u1")
        _watchlist(db, "u1", 1, "movie")
        _watchlist(db, "u1", 2, "movie")

        fresh = _provider_response(flatrate=[(9999, "New Service")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh), \
             patch("app.services.streaming_notification_service.send_streaming_alert_email"):
            svc.refresh_streaming_providers(db)

        db.expire_all()
        assert [p.id for p in db.query(Provider).filter_by(id=9999)] == [9999]

    def test_emails_watchlist_user_on_added_provider(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1, title="Fight Club")
        _seed_user(db, uid="u1", email_notifications=True,
                   notify_streaming_changes=True, email="u1@t.com")
        _watchlist(db, "u1", 1, "movie", notify=True)

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_called_once()
                args, kwargs = mock_email.call_args
                assert args[0] == "u1@t.com"
                alerts = args[2]
                assert len(alerts) == 1
                assert alerts[0]["title"] == "Fight Club"
                assert alerts[0]["added"] == ["Netflix"]

    def test_open_beta_emails_a_free_user(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1", subscription_tier="free")
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_called_once()

    def test_paywall_skips_a_free_user(self, db, paywall_on):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1", subscription_tier="free")
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_not_called()

    def test_paywall_send_job_skips_a_free_user(self, db, paywall_on):
        from app.services import streaming_notification_service as svc

        _seed_user(db, uid="u1", subscription_tier="free")
        alerts = [{"title": "T", "content_type": "movie", "content_id": 1,
                   "poster_path": None, "added": ["Netflix"], "removed": []}]
        with patch.object(svc, "send_streaming_alert_email") as mock_email:
            svc.send_user_streaming_alerts(db, "u1", alerts, "k")
        mock_email.assert_not_called()

    def test_paywall_still_emails_a_premium_user(self, db, paywall_on):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1", subscription_tier="premium")
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_called_once()

    def test_emails_currently_watching_users_too(self, db):
        from app.services import streaming_notification_service as svc

        _seed_show(db, sid=10, name="Breaking Bad")
        _seed_user(db, uid="u_cw", email_notifications=True,
                   notify_streaming_changes=True, email="cw@t.com")
        _cw(db, "u_cw", 10, "tv")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_called_once()

    def test_respects_notify_streaming_changes_flag(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1", notify_streaming_changes=False)
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_not_called()

    def test_respects_watchlist_notify_false(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1")
        _watchlist(db, "u1", 1, "movie", notify=False)

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_not_called()

    def test_no_email_when_email_notifications_off(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1", email_notifications=False)
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                mock_email.assert_not_called()

    def test_push_notification_sent_when_enabled(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1, title="Fight Club")
        _seed_user(
            db, uid="u1",
            email_notifications=False,  # disable email path
            push_notifications_enabled=True,
            push_notify_streaming_changes=True,
        )
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.push_notification") as mock_push:
                svc.refresh_streaming_providers(db)
                mock_push.assert_called_once()
                kwargs = mock_push.call_args.kwargs
                assert kwargs["type"] == "streaming_change"
                assert "Fight Club" in kwargs["title"]
                assert "Netflix" in kwargs["body"]

    def test_push_body_includes_removed(self, db):
        from app.services import streaming_notification_service as svc
        from app.models.provider import Provider, MovieProvider

        _seed_movie(db, mid=1, title="Fight Club")
        db.add(Provider(id=8, name="Netflix"))
        db.add(MovieProvider(movie_id=1, provider_id=8, flatrate=True))
        db.commit()

        _seed_user(
            db, uid="u1",
            email_notifications=False,
            push_notifications_enabled=True,
            push_notify_streaming_changes=True,
        )
        _watchlist(db, "u1", 1, "movie")

        # Empty fresh -> Netflix removed
        with patch.object(svc, "_fetch_fresh_us_providers", return_value={}):
            with patch("app.services.streaming_notification_service.push_notification") as mock_push:
                svc.refresh_streaming_providers(db)
                mock_push.assert_called_once()
                assert "leaving Netflix" in mock_push.call_args.kwargs["body"]

    def test_second_run_no_diff_skips_push(self, db):
        """After providers are already stored, another sweep with the same
        data produces no diff and sends nothing."""
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1, title="Fight Club")
        _seed_user(
            db, uid="u1",
            email_notifications=False,
            push_notifications_enabled=True,
            push_notify_streaming_changes=True,
        )
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        # First run: changes applied; mock push so we don't actually send.
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.push_notification"):
                svc.refresh_streaming_providers(db)

        # Second run: same data -> no diff -> short-circuits at "if not changes".
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch("app.services.streaming_notification_service.push_notification") as mock_push:
                svc.refresh_streaming_providers(db)
                mock_push.assert_not_called()

    def test_email_failure_fails_the_send_job_before_any_push(self, db):
        """A failed email raises, so durable-queue retries the user's job with
        the same Resend key. Nothing is pushed on the failed attempt."""
        from app.services import streaming_notification_service as svc

        _seed_user(
            db, uid="u1",
            email_notifications=True,
            push_notifications_enabled=True,
            push_notify_streaming_changes=True,
        )
        alerts = [{"title": "Fight Club", "content_type": "movie", "content_id": 1,
                   "poster_path": None, "added": ["Netflix"], "removed": []}]

        with patch.object(svc, "send_streaming_alert_email", side_effect=RuntimeError("smtp down")),              patch.object(svc, "push_notification") as mock_push:
            with pytest.raises(RuntimeError):
                svc.send_user_streaming_alerts(db, "u1", alerts, "streaming:u1:k")
            mock_push.assert_not_called()

    def test_queues_one_job_per_user_and_emails_with_its_key(self, db, queued_alert_jobs):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1, title="Fight Club")
        _seed_user(db, uid="u1", email="u1@t.com")
        _seed_user(db, uid="u2", email="u2@t.com")
        _watchlist(db, "u1", 1, "movie")
        _watchlist(db, "u2", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh),              patch.object(svc, "send_streaming_alert_email") as mock_email:
            svc.refresh_streaming_providers(db)

        assert [(task, args["user_id"]) for task, args in queued_alert_jobs] == [
            ("send_streaming_alerts", "u1"), ("send_streaming_alerts", "u2"),
        ]
        keys = [args["key"] for _, args in queued_alert_jobs]
        assert len(set(keys)) == 2 and all(k.startswith("streaming:") for k in keys)
        assert [c.kwargs["idempotency_key"] for c in mock_email.call_args_list] == keys

    def test_alert_key_depends_on_user_and_content(self):
        from app.services.streaming_notification_service import _alert_key

        a = [{"content_id": 1, "added": ["Netflix"], "removed": []}]
        b = [{"content_id": 1, "added": ["Hulu"], "removed": []}]
        assert _alert_key("u1", a) == _alert_key("u1", [dict(a[0])])
        assert _alert_key("u1", a) != _alert_key("u2", a)
        assert _alert_key("u1", a) != _alert_key("u1", b)

    def test_provider_changes_roll_back_if_queueing_fails(self, db, monkeypatch):
        """The changes commit with the queued jobs, so a run that can't queue
        them leaves the changes for the next run to find and alert on."""
        from app.models.provider import MovieProvider
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1")
        _watchlist(db, "u1", 1, "movie")

        def broken_enqueue(*args, **kwargs):
            raise RuntimeError("queue down")

        monkeypatch.setattr(svc, "enqueue_many", broken_enqueue)
        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with pytest.raises(RuntimeError):
                svc.refresh_streaming_providers(db)
        db.rollback()

        assert db.query(MovieProvider).count() == 0

    def test_push_failure_swallowed(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(
            db, uid="u1",
            email_notifications=False,
            push_notifications_enabled=True,
            push_notify_streaming_changes=True,
        )
        _watchlist(db, "u1", 1, "movie")

        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=fresh):
            with patch(
                "app.services.streaming_notification_service.push_notification",
                side_effect=RuntimeError("fcm down"),
            ):
                # Should not raise
                svc.refresh_streaming_providers(db)

    def test_fetch_error_in_loop_is_swallowed(self, db):
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1)
        _seed_user(db, uid="u1")
        _watchlist(db, "u1", 1, "movie")

        with patch.object(svc, "_fetch_fresh_us_providers", side_effect=RuntimeError("api down")):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                # Should not raise; no email since no changes recorded
                svc.refresh_streaming_providers(db)
                mock_email.assert_not_called()


# ── _fetch_fresh_us_providers ─────────────────────────────────────────────


class TestFetchFreshUsProviders:
    def test_movie_path(self):
        from app.services import streaming_notification_service as svc

        with patch.object(
            svc, "fetch_movie_from_tmdb",
            return_value={"watch/providers": {"results": {"US": {"flatrate": []}}}},
        ) as mock_fn:
            result = svc._fetch_fresh_us_providers(1, "movie")
            mock_fn.assert_called_once_with(1, "watch/providers")
            assert result == {"flatrate": []}

    def test_tv_path(self):
        from app.services import streaming_notification_service as svc

        with patch.object(
            svc, "fetch_show_from_tmdb",
            return_value={"watch/providers": {"results": {"US": {"flatrate": []}}}},
        ) as mock_fn:
            result = svc._fetch_fresh_us_providers(1, "tv")
            mock_fn.assert_called_once_with(1, "watch/providers")
            assert result == {"flatrate": []}

    def test_empty_response_returns_empty_dict(self):
        from app.services import streaming_notification_service as svc

        with patch.object(svc, "fetch_movie_from_tmdb", return_value=None):
            assert svc._fetch_fresh_us_providers(1, "movie") == {}


class TestRefreshReadsFreshData:
    def test_movie_provider_change_is_seen_on_the_next_run(self, db):
        """Each nightly run must read TMDb fresh. A cached response would hide
        every change after the first fetch, so alerts would never go out."""
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=7001, title="Fight Club")
        _seed_user(db, uid="u1", email="u1@t.com")
        _watchlist(db, "u1", 7001, "movie")
        responses = iter([
            _provider_response(flatrate=[(8, "Netflix")]),
            _provider_response(flatrate=[(15, "Hulu")]),
        ])

        with patch("app.services.tmdb_movies.get", side_effect=lambda *a, **k: next(responses)):
            with patch("app.services.streaming_notification_service.send_streaming_alert_email") as mock_email:
                svc.refresh_streaming_providers(db)
                svc.refresh_streaming_providers(db)

        alerts = mock_email.call_args.args[2]
        assert alerts[0]["added"] == ["Hulu"]
        assert alerts[0]["removed"] == ["Netflix"]

class TestTitlesTmdbNoLongerHas:
    def test_deleted_title_is_skipped_quietly_and_the_rest_refresh(self, db, caplog):
        """TMDb deleted the title (seen for show 297772) while someone still
        tracks it: skip it at INFO rather than an error every night."""
        import logging

        import httpx
        from app.models.provider import MovieProvider
        from app.services import streaming_notification_service as svc

        _seed_movie(db, mid=1, title="Gone from TMDb")
        _seed_movie(db, mid=2, title="Still there")
        _seed_user(db, uid="u1")
        _watchlist(db, "u1", 1, "movie")
        _watchlist(db, "u1", 2, "movie")
        fresh = _provider_response(flatrate=[(8, "Netflix")])["watch/providers"]["results"]["US"]

        def fetch(content_id, content_type):
            if content_id == 1:
                request = httpx.Request("GET", "https://api.themoviedb.org/3/movie/1")
                raise httpx.HTTPStatusError(
                    "404", request=request, response=httpx.Response(404, request=request)
                )
            return fresh

        with patch.object(svc, "_fetch_fresh_us_providers", side_effect=fetch),              patch("app.services.streaming_notification_service.send_streaming_alert_email"),              caplog.at_level(logging.INFO, logger="app.services.streaming_notification_service"):
            svc.refresh_streaming_providers(db)

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert "no longer on TMDb" in caplog.text
        db.expire_all()
        assert [p.movie_id for p in db.query(MovieProvider)] == [2]


# ── Ad-supported tier, My services scoping, one summary push ──────────────


def _with_ads(flatrate=(), ads=()):
    us = _us(flatrate=flatrate)
    us["ads"] = [{"provider_id": pid, "provider_name": n, "logo_path": f"/p{pid}.png"} for pid, n in ads]
    return us


def _my_services(db, uid, *pids):
    from app.models.provider import Provider
    from app.models.user_streaming_service import UserStreamingService
    for pid in pids:
        if db.get(Provider, pid) is None:
            db.add(Provider(id=pid, name=f"P{pid}"))
        db.add(UserStreamingService(user_id=uid, provider_id=pid))
    db.commit()


class TestAdTier:
    def test_moving_to_the_ads_list_and_back_is_silent(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers
        from app.models.provider import MovieProvider

        _seed_movie(db, mid=1)
        assert _diff_and_update_providers(db, 1, "movie", _us(flatrate=[(386, "Peacock")])) == (["Peacock"], [])
        db.commit()
        # TMDb lists it under "ads" only: still on Peacock.
        assert _diff_and_update_providers(db, 1, "movie", _with_ads(ads=[(386, "Peacock")])) == ([], [])
        db.commit()
        assert db.query(MovieProvider).filter_by(movie_id=1, provider_id=386).one().flatrate is True
        # Back on the subscription list: nothing new.
        assert _diff_and_update_providers(db, 1, "movie", _us(flatrate=[(386, "Peacock")])) == ([], [])

    def test_ads_only_never_adds_a_service(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers

        _seed_movie(db, mid=1)
        assert _diff_and_update_providers(db, 1, "movie", _with_ads(ads=[(386, "Peacock")])) == ([], [])

    def test_prime_video_free_with_ads_is_not_peacock(self, db):
        """TMDb's 613 is Amazon's free tier (once Freevee), not Peacock: a
        title leaving Peacock while it's free on Prime Video has left."""
        from app.services.streaming_notification_service import _diff_and_update_providers

        _seed_movie(db, mid=1)
        _diff_and_update_providers(db, 1, "movie", _us(flatrate=[(386, "Peacock")]))
        db.commit()
        fresh = _with_ads(ads=[(613, "Amazon Prime Video Free with Ads")])
        assert _diff_and_update_providers(db, 1, "movie", fresh) == ([], ["Peacock"])

    def test_leaving_both_lists_is_still_a_removal(self, db):
        from app.services.streaming_notification_service import _diff_and_update_providers

        _seed_movie(db, mid=1)
        _diff_and_update_providers(db, 1, "movie", _us(flatrate=[(386, "Peacock")]))
        db.commit()
        _diff_and_update_providers(db, 1, "movie", _with_ads(ads=[(386, "Peacock")]))
        db.commit()
        assert _diff_and_update_providers(db, 1, "movie", _us()) == ([], ["Peacock"])


class TestMyServicesScope:
    def _run(self, db, before, after):
        from app.services import streaming_notification_service as svc
        from app.models.provider import Provider, MovieProvider

        for pid, name in before:
            if db.get(Provider, pid) is None:
                db.add(Provider(id=pid, name=name))
            db.add(MovieProvider(movie_id=1, provider_id=pid, flatrate=True))
        db.commit()
        with patch.object(svc, "_fetch_fresh_us_providers", return_value=_us(flatrate=after)), \
             patch("app.services.streaming_notification_service.send_streaming_alert_email") as email:
            svc.refresh_streaming_providers(db)
        return {c.kwargs["uid"]: c.args[2] for c in email.call_args_list}

    def test_only_changes_to_the_users_services(self, db):
        _seed_movie(db, mid=1, title="Dune")
        _seed_user(db, uid="has-netflix", email="a@t.com")
        _seed_user(db, uid="has-hulu", email="b@t.com")
        _seed_user(db, uid="no-services", email="c@t.com")
        for uid in ("has-netflix", "has-hulu", "no-services"):
            _watchlist(db, uid, 1, "movie")
        _my_services(db, "has-netflix", 8)
        _my_services(db, "has-hulu", 15)

        sent = self._run(db, before=[(9, "Amazon Prime Video")],
                         after=[(8, "Netflix"), (337, "Disney Plus")])
        assert sent["has-netflix"][0]["added"] == ["Netflix"]
        assert sent["has-netflix"][0]["removed"] == []
        assert "has-hulu" not in sent  # nothing changed on Hulu
        assert sent["no-services"][0]["added"] == ["Disney Plus", "Netflix"]
        assert sent["no-services"][0]["removed"] == ["Amazon Prime Video"]

    def test_live_tv_changes_reach_only_people_who_picked_them(self, db):
        _seed_movie(db, mid=1, title="John Wick")
        _seed_user(db, uid="has-fubo", email="a@t.com")
        _seed_user(db, uid="no-services", email="b@t.com")
        for uid in ("has-fubo", "no-services"):
            _watchlist(db, uid, 1, "movie")
        _my_services(db, "has-fubo", 257)

        sent = self._run(db, before=[], after=[(257, "fuboTV")])
        assert sent["has-fubo"][0]["added"] == ["fuboTV"]
        assert "no-services" not in sent


class TestSummaryPush:
    def test_several_titles_get_one_push(self, db):
        from app.services import streaming_notification_service as svc

        alerts = [
            {"title": f"T{i}", "content_type": "movie", "content_id": i, "poster_path": None,
             "added": ["Netflix"], "removed": []}
            for i in range(1, 6)
        ]
        _seed_user(db, uid="u1", email_notifications=False, push_notifications_enabled=True)
        with patch("app.services.streaming_notification_service.push_notification") as push:
            svc.send_user_streaming_alerts(db, "u1", alerts, "k")
        push.assert_called_once()
        kw = push.call_args.kwargs
        assert kw["title"] == "Streaming updates for 5 titles"
        assert kw["body"].startswith("T1: now on Netflix; T2: now on Netflix; T3")
        assert kw["body"].endswith("and 2 more")
        assert "content_id" not in kw
