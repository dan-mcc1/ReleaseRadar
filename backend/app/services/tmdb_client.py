"""The TMDb gateway: every request the app sends to TMDb goes through get()
or async_get(), so these guarantees hold app-wide:

- Rate limit. TMDb allows roughly 40 requests a second per IP. Background jobs
  and page loads draw from separate token buckets (20/s and 10/s), so the
  process stays under that and a nightly job never makes a visitor wait.
  The limits are per process: run more API processes and lower the rates.
- Shared back-off. A 429 pauses both buckets for its Retry-After (at most
  30 s), so every thread backs off together instead of each retrying on its
  own, and the queued calls resume spaced out rather than all at once.
- Circuit breaker. After 5 calls in a row find TMDb down (unreachable, timed
  out, or 502/503/504), calls raise TMDbUnavailable at once for 30 s instead
  of each retrying. A 500 or 404 is about one title, so it doesn't count.
- Coalescing. Identical sync GETs of the same kind (page load or job) in
  flight at the same time share one request; each caller still decodes its
  own copy of the body.
- Accounting. A request's TMDb calls and time go into its RequestStats (the
  tmdb entry of Server-Timing); process-wide counters are in stats().

Page loads give up sooner than jobs: 2 retries waiting at most 5 s each,
against 5 retries of up to 30 s, and a page load that would queue more than
5 s for its turn raises TMDbUnavailable (a 503) instead of hanging.
"""

import asyncio
import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from app.config import settings
from app.core.logging import request_stats

logger = logging.getLogger(__name__)

BASE_URL = settings.TMDB_BASE_URL
_HEADERS = {
    "Authorization": f"Bearer {settings.TMDB_BEARER_TOKEN}",
    "Accept": "application/json",
}
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

# append_to_response values public routes may forward to TMDb.
_ALLOWED_APPEND = frozenset({
    "credits", "aggregate_credits", "external_ids", "recommendations", "similar",
    "images", "videos", "watch/providers", "release_dates", "content_ratings",
    "keywords", "reviews", "translations", "alternative_titles",
})


def normalize_append(value: str | None) -> str | None:
    """Keep only known TMDb append fields, deduped and sorted, so a client
    can't create unbounded cache keys or forward arbitrary values to TMDb.
    Unknown fields are dropped rather than rejected."""
    if not value:
        return None
    fields = sorted({f.strip() for f in value.split(",")} & _ALLOWED_APPEND)
    return ",".join(fields) or None


_MAX_RETRIES = 5
_MAX_RETRY_DELAY = 30.0

# Sync client: background jobs, and sync routes run in the threadpool.
# HTTPTransport(retries=2) handles connection-level errors; status-based
# retry is handled in the loop below.
_sync_client = httpx.Client(
    http2=True,
    headers=_HEADERS,
    timeout=10.0,
    follow_redirects=False,
    transport=httpx.HTTPTransport(retries=2),
)

# Async client: shared across the async routes.
# Created lazily so it lives inside the event loop that first touches it.
_async_client: httpx.AsyncClient | None = None


def _get_async_client() -> httpx.AsyncClient:
    global _async_client
    if _async_client is None:
        _async_client = httpx.AsyncClient(
            http2=True,
            headers=_HEADERS,
            timeout=10.0,
            follow_redirects=False,
            transport=httpx.AsyncHTTPTransport(retries=2),
        )
    return _async_client


class TMDbUnavailable(Exception):
    """TMDb failed several calls in a row; calls fail fast until it cools down."""


# ── Rate limiting ──

_pause_lock = threading.Lock()
_paused_until = 0.0  # time.monotonic(); set by a 429, honoured by both buckets


def _pause(seconds: float) -> None:
    global _paused_until
    with _pause_lock:
        _paused_until = max(_paused_until, time.monotonic() + seconds)


class _TokenBucket:
    def __init__(self, rate: float, capacity: float):
        self.rate = rate
        self.capacity = capacity
        self._tokens = capacity
        self._updated = time.monotonic()
        self._lock = threading.Lock()

    def reserve(self, max_wait: float | None = None) -> float | None:
        """Take a token and return how many seconds to wait before sending,
        or None, taking nothing, when that would be longer than max_wait.
        Tokens may go negative, which queues callers in arrival order. A 429
        pause is added on top, so the queue is still spread out when it ends."""
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
            self._updated = now
            wait = max(0.0, 1 - self._tokens) / self.rate + max(0.0, _paused_until - now)
            if max_wait is not None and wait > max_wait:
                return None
            self._tokens -= 1
            return wait


@dataclass(frozen=True)
class _Policy:
    name: str
    bucket: _TokenBucket
    max_retries: int
    max_delay: float
    # Longest a call may queue for its turn; past it the call fails at once.
    max_queue: float | None


def _background_policy() -> _Policy:
    return _Policy("background", _TokenBucket(rate=20, capacity=20), _MAX_RETRIES,
                   _MAX_RETRY_DELAY, max_queue=None)


def _interactive_policy() -> _Policy:
    return _Policy("interactive", _TokenBucket(rate=10, capacity=10), max_retries=2,
                   max_delay=5.0, max_queue=5.0)


_BACKGROUND = _background_policy()
_INTERACTIVE = _interactive_policy()


def _policy() -> _Policy:
    """Page loads are the calls made inside a request (it has RequestStats);
    everything else is background work."""
    return _INTERACTIVE if request_stats.get() is not None else _BACKGROUND


# ── Circuit breaker ──

_FAILURE_THRESHOLD = 5
_COOLDOWN_SECONDS = 30.0


class _Breaker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    def check(self) -> None:
        with self._lock:
            open_for = self._open_until - time.monotonic()
        if open_for > 0:
            _count("breaker_rejected")
            raise TMDbUnavailable(f"TMDb is failing; retry in {open_for:.0f}s")

    def success(self) -> None:
        with self._lock:
            self._failures = 0

    def failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures < _FAILURE_THRESHOLD:
                return
            # Past the cooldown calls go through again; the first failure
            # finds the count still over the threshold and reopens it.
            self._open_until = time.monotonic() + _COOLDOWN_SECONDS
            failures = self._failures
        logger.warning(
            "TMDb breaker open for %.0fs after %d failed calls in a row (%s)",
            _COOLDOWN_SECONDS, failures, dict(stats()),
        )


_breaker = _Breaker()


# ── Accounting ──

_counters_lock = threading.Lock()
_counters: Counter = Counter()


def _count(name: str, n: int = 1) -> None:
    with _counters_lock:
        _counters[name] += n


def stats() -> Counter:
    """Process-wide counts since start: requests sent, retries, rate_limited
    (429s), failures, breaker_rejected, coalesced."""
    with _counters_lock:
        return Counter(_counters)


def _note_sent() -> None:
    _count("requests")
    stats_ = request_stats.get()
    if stats_ is not None:
        stats_.tmdb_calls += 1


def _add_request_time(started: float) -> None:
    stats_ = request_stats.get()
    if stats_ is not None:
        stats_.tmdb_ms += (time.perf_counter() - started) * 1000


# ── Retry helpers ──


def _retry_delay(res: httpx.Response, attempt: int, cap: float = _MAX_RETRY_DELAY) -> float:
    """Seconds to wait before retrying: the server's Retry-After (seconds or
    an HTTP date) when it parses, else exponential backoff — capped either
    way, since the caller sleeps holding a worker thread."""
    backoff = min(2**attempt, cap)
    retry_after = res.headers.get("Retry-After")
    if not retry_after:
        return backoff
    try:
        delay = float(retry_after)
    except ValueError:
        try:
            when = parsedate_to_datetime(retry_after)
        except (TypeError, ValueError):
            return backoff
        delay = (when - datetime.now(timezone.utc)).total_seconds()
    return min(max(delay, 0.0), cap)


def _back_off(res: httpx.Response, attempt: int, policy: _Policy) -> float:
    """Count a retry and return how long this caller sleeps before it. A 429
    instead pauses every caller for TMDb's whole Retry-After (capped at 30 s),
    which this caller then waits out in its next reserve(); a page load that
    would wait longer than its max_queue gives up there instead."""
    _count("retries")
    if res.status_code == 429:
        _count("rate_limited")
        _pause(_retry_delay(res, attempt))
        return 0.0
    return _retry_delay(res, attempt, policy.max_delay)


def _take_turn(policy: _Policy) -> float:
    """Seconds to wait for this call's turn; raises if a page load would
    wait too long (TMDb is rate limiting us, or the queue is long)."""
    wait = policy.bucket.reserve(policy.max_queue)
    if wait is None:
        _count("shed")
        raise TMDbUnavailable("TMDb is busy; try again shortly")
    return wait


# Statuses that mean TMDb itself is in trouble. A 500 is often one broken
# title and a 429 is our own pace, so neither opens the breaker.
_OUTAGE_STATUSES = frozenset({502, 503, 504})


def _finish(res: httpx.Response) -> httpx.Response:
    """Breaker bookkeeping for a final response, then raise on error statuses.
    A 404 is TMDb working normally, so it counts as a success."""
    if res.status_code in _RETRY_STATUSES:
        _count("failures")
    if res.status_code in _OUTAGE_STATUSES:
        _breaker.failure()
    elif res.status_code < 500 and res.status_code != 429:
        _breaker.success()
    res.raise_for_status()
    return res


def _transport_failed() -> None:
    _count("failures")
    _breaker.failure()


def is_not_found(exc: BaseException) -> bool:
    """Whether TMDb answered 404: the title was deleted (or merged into
    another) on TMDb's side while someone here still tracks it. Nightly jobs
    skip such titles at INFO rather than logging an error for them daily."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404


# ── Sync ──


def _send(path: str, params: dict | None, policy: _Policy) -> httpx.Response:
    _breaker.check()
    res: httpx.Response | None = None
    for attempt in range(policy.max_retries + 1):
        wait = _take_turn(policy)
        if wait > 0:
            time.sleep(wait)
        _note_sent()
        try:
            res = _sync_client.get(f"{BASE_URL}{path}", params=params or {})
        except httpx.TransportError:
            _transport_failed()
            raise
        if res.status_code not in _RETRY_STATUSES or attempt == policy.max_retries:
            break
        time.sleep(_back_off(res, attempt, policy))
    return _finish(res)


class _Flight:
    __slots__ = ("done", "response", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.response: httpx.Response | None = None
        self.error: BaseException | None = None


_flights_lock = threading.Lock()
_flights: dict[tuple, _Flight] = {}


def _flight_key(path: str, params: dict | None, policy: _Policy) -> tuple | None:
    # Page loads and jobs never share a call: each must get its own retries,
    # and a page load must not wait behind a job's long back-off.
    try:
        key = (policy.name, path, tuple(sorted((params or {}).items())))
        hash(key)
    except TypeError:
        return None  # unhashable params: send it on its own
    return key


def _coalesced(path: str, params: dict | None) -> httpx.Response:
    """_send, shared with any identical request already in flight."""
    policy = _policy()
    key = _flight_key(path, params, policy)
    if key is None:
        return _send(path, params, policy)
    with _flights_lock:
        flight = _flights.get(key)
        leader = flight is None
        if leader:
            flight = _flights[key] = _Flight()
    if not leader:
        _count("coalesced")
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.response
    try:
        flight.response = _send(path, params, policy)
        return flight.response
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _flights_lock:
            _flights.pop(key, None)
        flight.done.set()


def get(path: str, params: dict | None = None):
    """Synchronous TMDb GET, for background jobs and sync code paths."""
    started = time.perf_counter()
    try:
        # .json() decodes the body afresh, so callers sharing a response each
        # get their own objects and can modify them freely.
        return _coalesced(path, params).json()
    finally:
        _add_request_time(started)


# ── Async ──


async def async_get(path: str, params: dict | None = None):
    """Async TMDb GET, for async routes (HTTP/2 multiplexed)."""
    started = time.perf_counter()
    try:
        policy = _policy()
        _breaker.check()
        client = _get_async_client()
        res: httpx.Response | None = None
        for attempt in range(policy.max_retries + 1):
            wait = _take_turn(policy)
            if wait > 0:
                await asyncio.sleep(wait)
            _note_sent()
            try:
                res = await client.get(f"{BASE_URL}{path}", params=params or {})
            except httpx.TransportError:
                _transport_failed()
                raise
            if res.status_code not in _RETRY_STATUSES or attempt == policy.max_retries:
                break
            await asyncio.sleep(_back_off(res, attempt, policy))
        return _finish(res).json()
    finally:
        _add_request_time(started)


def _reset_for_tests() -> None:
    """Fresh buckets, breaker, pause and counters."""
    global _BACKGROUND, _INTERACTIVE, _paused_until, _breaker
    _BACKGROUND = _background_policy()
    _INTERACTIVE = _interactive_policy()
    _paused_until = 0.0
    _breaker = _Breaker()
    with _counters_lock:
        _counters.clear()
    with _flights_lock:
        _flights.clear()
