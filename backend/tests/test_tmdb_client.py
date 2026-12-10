"""
Tests for app.services.tmdb_client — sync + async TMDb GET with retry.
"""

import asyncio
import threading
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest


@pytest.fixture(autouse=True)
def fresh_gateway():
    """Buckets, breaker and counters are process-wide; start each test clean."""
    from app.services import tmdb_client
    tmdb_client._reset_for_tests()
    yield
    tmdb_client._reset_for_tests()


def _mock_response(status_code: int = 200, json_data=None, headers=None):
    m = MagicMock(spec=httpx.Response)
    m.status_code = status_code
    m.headers = headers or {}
    m.json.return_value = json_data if json_data is not None else {}
    if status_code >= 400:
        def _raise():
            raise httpx.HTTPStatusError("err", request=MagicMock(), response=m)
        m.raise_for_status.side_effect = _raise
    else:
        m.raise_for_status.return_value = None
    return m


class TestSyncGet:
    def test_success_returns_json(self):
        from app.services import tmdb_client
        resp = _mock_response(200, {"results": [1, 2, 3]})
        with patch.object(tmdb_client._sync_client, "get", return_value=resp) as mock_get:
            result = tmdb_client.get("/movie/1")
        assert result == {"results": [1, 2, 3]}
        # URL composed with BASE_URL
        called_url = mock_get.call_args[0][0]
        assert called_url == "https://api.themoviedb.org/3/movie/1"

    def test_passes_params(self):
        from app.services import tmdb_client
        resp = _mock_response(200, {"ok": True})
        with patch.object(tmdb_client._sync_client, "get", return_value=resp) as mock_get:
            tmdb_client.get("/movie/1", params={"a": "b"})
        assert mock_get.call_args.kwargs["params"] == {"a": "b"}

    def test_none_params_sent_as_empty_dict(self):
        from app.services import tmdb_client
        resp = _mock_response(200, {"ok": True})
        with patch.object(tmdb_client._sync_client, "get", return_value=resp) as mock_get:
            tmdb_client.get("/movie/1")
        assert mock_get.call_args.kwargs["params"] == {}

    def test_retries_on_429_then_succeeds(self):
        from app.services import tmdb_client
        bad = _mock_response(429, headers={"Retry-After": "0"})
        good = _mock_response(200, {"ok": True})
        with patch.object(
            tmdb_client._sync_client, "get", side_effect=[bad, good]
        ), patch("app.services.tmdb_client.time.sleep") as sleep_mock:
            result = tmdb_client.get("/x")
        assert result == {"ok": True}
        sleep_mock.assert_called_once()

    def test_retries_exhausted_raises(self):
        from app.services import tmdb_client
        bad = _mock_response(503, headers={"Retry-After": "0"})
        with patch.object(
            tmdb_client._sync_client, "get", return_value=bad
        ), patch("app.services.tmdb_client.time.sleep"):
            with pytest.raises(httpx.HTTPStatusError):
                tmdb_client.get("/x")

    def test_non_retry_4xx_raises_immediately(self):
        from app.services import tmdb_client
        resp = _mock_response(404)
        with patch.object(tmdb_client._sync_client, "get", return_value=resp):
            with pytest.raises(httpx.HTTPStatusError):
                tmdb_client.get("/x")

    def test_retry_delay_uses_retry_after_header(self):
        from app.services import tmdb_client
        resp = _mock_response(429, headers={"Retry-After": "7"})
        assert tmdb_client._retry_delay(resp, 0) == 7.0

    def test_retry_delay_exponential_backoff_when_no_header(self):
        from app.services import tmdb_client
        resp = _mock_response(429, headers={})
        # attempt=3 → min(2^3, 30) = 8
        assert tmdb_client._retry_delay(resp, 3) == 8
        # attempt=10 → capped at 30
        assert tmdb_client._retry_delay(resp, 10) == 30


class TestAsyncGet:
    def test_async_get_success(self):
        from app.services import tmdb_client
        resp = _mock_response(200, {"hello": "world"})

        async def _run():
            client = MagicMock()
            async def _get(url, params=None):
                return resp
            client.get = MagicMock(side_effect=_get)
            with patch(
                "app.services.tmdb_client._get_async_client",
                return_value=client,
            ):
                return await tmdb_client.async_get("/y", params={"k": "v"})

        result = asyncio.get_event_loop().run_until_complete(_run()) if not asyncio._get_running_loop() else None
        # asyncio.run is cleaner
        result = asyncio.run(_run())
        assert result == {"hello": "world"}

    def test_async_get_retries_then_succeeds(self):
        from app.services import tmdb_client
        bad = _mock_response(500, headers={"Retry-After": "0"})
        good = _mock_response(200, {"v": 1})

        async def _run():
            client = MagicMock()
            responses = iter([bad, good])
            async def _get(url, params=None):
                return next(responses)
            client.get = MagicMock(side_effect=_get)

            async def _sleep(_):
                return None

            with patch(
                "app.services.tmdb_client._get_async_client", return_value=client
            ), patch("app.services.tmdb_client.asyncio.sleep", side_effect=_sleep):
                return await tmdb_client.async_get("/z")

        assert asyncio.run(_run()) == {"v": 1}

    def test_async_get_retries_exhausted_raises(self):
        from app.services import tmdb_client
        bad = _mock_response(502, headers={"Retry-After": "0"})

        async def _run():
            client = MagicMock()
            async def _get(url, params=None):
                return bad
            client.get = MagicMock(side_effect=_get)

            async def _sleep(_):
                return None

            with patch(
                "app.services.tmdb_client._get_async_client", return_value=client
            ), patch("app.services.tmdb_client.asyncio.sleep", side_effect=_sleep):
                await tmdb_client.async_get("/z")

        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(_run())


class TestGetAsyncClient:
    def test_creates_client_lazily(self):
        from app.services import tmdb_client
        # Force re-creation
        tmdb_client._async_client = None
        c = tmdb_client._get_async_client()
        assert c is not None
        # Returns same instance on second call
        assert tmdb_client._get_async_client() is c


class TestRetryDelay:
    """Retry-After can be seconds or an HTTP date (RFC 9110). A date used to
    raise ValueError mid-retry, and a huge value parked the worker thread."""

    def _delay(self, header, attempt=0):
        import httpx
        from app.services.tmdb_client import _retry_delay

        headers = {"Retry-After": header} if header is not None else {}
        return _retry_delay(httpx.Response(429, headers=headers), attempt)

    def test_seconds(self):
        assert self._delay("7") == 7

    def test_http_date(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        when = datetime.now(timezone.utc) + timedelta(seconds=20)
        assert 15 <= self._delay(format_datetime(when, usegmt=True)) <= 20

    def test_unparseable_value_falls_back_to_backoff(self):
        assert self._delay("soon", attempt=2) == 4

    def test_long_waits_are_capped(self):
        assert self._delay("3600") == 30

    def test_no_header_uses_exponential_backoff(self):
        assert self._delay(None, attempt=3) == 8


# ── The gateway: rate limit, shared back-off, breaker, coalescing, accounting ──


def _real_response(status_code: int = 200, json_data=None, headers=None):
    """A real httpx.Response, whose .json() decodes the body afresh each call."""
    return httpx.Response(
        status_code,
        json=json_data if json_data is not None else {},
        headers=headers or {},
        request=httpx.Request("GET", "https://api.themoviedb.org/3/x"),
    )


class _InRequest:
    """Run the body as if inside an API request (what makes a call interactive)."""

    def __enter__(self):
        from app.core.logging import RequestStats, request_stats
        self.stats = RequestStats()
        self._token = request_stats.set(self.stats)
        return self.stats

    def __exit__(self, *exc):
        from app.core.logging import request_stats
        request_stats.reset(self._token)


class TestTokenBucket:
    def test_waits_once_the_burst_is_spent(self):
        from app.services.tmdb_client import _TokenBucket
        bucket = _TokenBucket(rate=10, capacity=2)
        assert bucket.reserve() == 0
        assert bucket.reserve() == 0
        # Third and fourth callers queue a tenth of a second apart.
        assert bucket.reserve() == pytest.approx(0.1, abs=0.02)
        assert bucket.reserve() == pytest.approx(0.2, abs=0.02)

    def test_a_429_pauses_every_caller(self):
        from app.services import tmdb_client
        bad = _mock_response(429, headers={"Retry-After": "5"})
        good = _mock_response(200, {"ok": True})
        with patch.object(tmdb_client._sync_client, "get", side_effect=[bad, good]), \
                patch("app.services.tmdb_client.time.sleep"):
            tmdb_client.get("/x")
        # Page loads draw from their own bucket, yet still wait out the 429.
        assert tmdb_client._INTERACTIVE.bucket.reserve() == pytest.approx(5, abs=0.5)
        assert tmdb_client.stats()["rate_limited"] == 1


class TestInteractivePolicy:
    def test_page_loads_retry_less_and_wait_less(self):
        from app.services import tmdb_client
        bad = _mock_response(503, headers={"Retry-After": "60"})
        with _InRequest(), \
                patch.object(tmdb_client._sync_client, "get", return_value=bad) as mock_get, \
                patch("app.services.tmdb_client.time.sleep") as sleep_mock:
            with pytest.raises(httpx.HTTPStatusError):
                tmdb_client.get("/x")
        assert mock_get.call_count == 3  # 1 + 2 retries, not 1 + 5
        assert all(c.args[0] <= 5 for c in sleep_mock.call_args_list)

    def test_background_jobs_keep_the_full_retries(self):
        from app.services import tmdb_client
        bad = _mock_response(503, headers={"Retry-After": "0"})
        with patch.object(tmdb_client._sync_client, "get", return_value=bad) as mock_get, \
                patch("app.services.tmdb_client.time.sleep"):
            with pytest.raises(httpx.HTTPStatusError):
                tmdb_client.get("/x")
        assert mock_get.call_count == 6


class TestBreaker:
    def _fail_transport(self, tmdb_client, times):
        with patch.object(tmdb_client._sync_client, "get",
                          side_effect=httpx.ConnectError("down")):
            for _ in range(times):
                with pytest.raises(httpx.ConnectError):
                    tmdb_client.get("/x")

    def test_opens_after_five_failures_and_fails_fast(self):
        from app.services import tmdb_client
        self._fail_transport(tmdb_client, 5)
        with patch.object(tmdb_client._sync_client, "get") as mock_get:
            with pytest.raises(tmdb_client.TMDbUnavailable):
                tmdb_client.get("/x")
        mock_get.assert_not_called()
        assert tmdb_client.stats()["breaker_rejected"] == 1

    def test_closes_again_after_the_cooldown(self):
        from app.services import tmdb_client
        self._fail_transport(tmdb_client, 5)
        later = time.monotonic() + tmdb_client._COOLDOWN_SECONDS + 1
        good = _mock_response(200, {"ok": True})
        with patch("app.services.tmdb_client.time.monotonic", return_value=later), \
                patch.object(tmdb_client._sync_client, "get", return_value=good):
            assert tmdb_client.get("/x") == {"ok": True}
            assert tmdb_client.get("/x") == {"ok": True}

    def test_not_found_is_not_a_failure(self):
        from app.services import tmdb_client
        missing = _mock_response(404)
        with patch.object(tmdb_client._sync_client, "get", return_value=missing):
            for _ in range(10):
                with pytest.raises(httpx.HTTPStatusError):
                    tmdb_client.get("/x")
        tmdb_client._breaker.check()  # still closed

    def test_async_calls_fail_fast_too(self):
        from app.services import tmdb_client
        self._fail_transport(tmdb_client, 5)
        with pytest.raises(tmdb_client.TMDbUnavailable):
            asyncio.run(tmdb_client.async_get("/x"))

    def test_api_answers_503_while_open(self, client):
        from app.services.tmdb_client import TMDbUnavailable
        with patch("app.routers.movies.fetch_movie_from_tmdb_cached",
                   side_effect=TMDbUnavailable("down")):
            r = client.get("/movies/123/info")
        assert r.status_code == 503
        assert r.headers["retry-after"] == "30"


class TestCoalescing:
    def test_identical_requests_in_flight_share_one_call(self):
        from app.services import tmdb_client
        release = threading.Event()
        calls = []

        def slow_get(url, params=None):
            calls.append(url)
            release.wait(5)
            return _real_response(200, {"title": "Dune"})

        results = []
        with patch.object(tmdb_client._sync_client, "get", side_effect=slow_get):
            threads = [threading.Thread(target=lambda: results.append(tmdb_client.get("/movie/1")))
                       for _ in range(3)]
            for t in threads:
                t.start()
            # Let all three reach the gateway before TMDb "answers".
            deadline = time.monotonic() + 5
            while tmdb_client.stats()["coalesced"] < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            release.set()
            for t in threads:
                t.join(5)

        assert len(calls) == 1
        assert results == [{"title": "Dune"}] * 3
        # Each caller got its own dict, so one modifying it can't affect another.
        assert len({id(r) for r in results}) == 3

    def test_different_params_are_separate_calls(self):
        from app.services import tmdb_client
        with patch.object(tmdb_client._sync_client, "get",
                          side_effect=lambda url, params=None: _real_response(200, params)) as mock_get:
            assert tmdb_client.get("/search", {"q": "a"}) == {"q": "a"}
            assert tmdb_client.get("/search", {"q": "b"}) == {"q": "b"}
        assert mock_get.call_count == 2


class TestAccounting:
    def test_request_stats_count_calls_and_time(self):
        from app.services import tmdb_client
        bad = _mock_response(500, headers={"Retry-After": "0"})
        good = _mock_response(200, {"ok": True})
        with _InRequest() as stats, \
                patch.object(tmdb_client._sync_client, "get", side_effect=[bad, good]), \
                patch("app.services.tmdb_client.time.sleep"):
            tmdb_client.get("/x")
        assert stats.tmdb_calls == 2
        assert stats.tmdb_ms >= 0
        assert tmdb_client.stats()["requests"] == 2
        assert tmdb_client.stats()["retries"] == 1

    def test_server_timing_reports_tmdb_calls(self, client):
        from app.services import tmdb_client
        good = _real_response(200, {"id": 987654, "title": "Seven"})
        with patch.object(tmdb_client._sync_client, "get", return_value=good):
            r = client.get("/movies/987654")
        assert r.status_code == 200
        assert 'tmdb;dur=' in r.headers["server-timing"]
        assert 'desc="1 calls"' in r.headers["server-timing"]


class TestReviewFixes:
    def test_a_500_on_one_title_does_not_open_the_breaker(self):
        from app.services import tmdb_client
        broken = _mock_response(500, headers={"Retry-After": "0"})
        with patch.object(tmdb_client._sync_client, "get", return_value=broken), \
                patch("app.services.tmdb_client.time.sleep"):
            for _ in range(10):
                with pytest.raises(httpx.HTTPStatusError):
                    tmdb_client.get("/tv/1")
        tmdb_client._breaker.check()  # still closed

    def test_gateway_errors_do_open_it(self):
        from app.services import tmdb_client
        down = _mock_response(503, headers={"Retry-After": "0"})
        with patch.object(tmdb_client._sync_client, "get", return_value=down), \
                patch("app.services.tmdb_client.time.sleep"):
            for _ in range(5):
                with pytest.raises(httpx.HTTPStatusError):
                    tmdb_client.get("/x")
        with pytest.raises(tmdb_client.TMDbUnavailable):
            tmdb_client._breaker.check()

    def test_page_load_gives_up_instead_of_queueing_long(self):
        from app.services import tmdb_client
        tmdb_client._pause(20)
        with _InRequest(), patch.object(tmdb_client._sync_client, "get") as mock_get:
            with pytest.raises(tmdb_client.TMDbUnavailable):
                tmdb_client.get("/x")
        mock_get.assert_not_called()
        assert tmdb_client.stats()["shed"] == 1
        # The refused call took no token from the page-load bucket.
        assert tmdb_client._INTERACTIVE.bucket._tokens == pytest.approx(10, abs=0.01)

    def test_jobs_wait_out_a_long_queue(self):
        from app.services import tmdb_client
        tmdb_client._pause(20)
        good = _mock_response(200, {"ok": True})
        with patch.object(tmdb_client._sync_client, "get", return_value=good), \
                patch("app.services.tmdb_client.time.sleep") as sleep_mock:
            assert tmdb_client.get("/x") == {"ok": True}
        assert sleep_mock.call_args.args[0] == pytest.approx(20, abs=0.5)

    def test_page_load_429_pauses_jobs_for_the_full_retry_after(self):
        from app.services import tmdb_client
        bad = _mock_response(429, headers={"Retry-After": "25"})
        with _InRequest(), \
                patch.object(tmdb_client._sync_client, "get", return_value=bad), \
                patch("app.services.tmdb_client.time.sleep"):
            with pytest.raises(tmdb_client.TMDbUnavailable):
                tmdb_client.get("/x")  # its retry would queue 25 s: gives up
        assert tmdb_client._BACKGROUND.bucket.reserve() == pytest.approx(25, abs=0.5)

    def test_queued_calls_resume_spread_out_after_a_pause(self):
        from app.services.tmdb_client import _TokenBucket, _pause
        bucket = _TokenBucket(rate=10, capacity=1)
        _pause(2)
        waits = [bucket.reserve() for _ in range(3)]
        assert waits[0] == pytest.approx(2, abs=0.05)
        assert waits[1] - waits[0] == pytest.approx(0.1, abs=0.02)
        assert waits[2] - waits[1] == pytest.approx(0.1, abs=0.02)

    def test_page_loads_do_not_join_a_jobs_call(self):
        from app.services import tmdb_client
        release = threading.Event()

        def slow_get(url, params=None):
            release.wait(5)
            return _real_response(200, {"ok": True})

        with patch.object(tmdb_client._sync_client, "get", side_effect=slow_get) as mock_get:
            job = threading.Thread(target=lambda: tmdb_client.get("/tv/1"))
            job.start()
            deadline = time.monotonic() + 5
            while mock_get.call_count < 1 and time.monotonic() < deadline:
                time.sleep(0.01)

            def page_load():
                with _InRequest():
                    tmdb_client.get("/tv/1")

            page = threading.Thread(target=page_load)
            page.start()
            while mock_get.call_count < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            release.set()
            job.join(5)
            page.join(5)

        assert mock_get.call_count == 2
        assert tmdb_client.stats()["coalesced"] == 0
