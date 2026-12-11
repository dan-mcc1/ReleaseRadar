"""
TVmaze: each show's broadcast schedule and its episodes' exact air times.

TVmaze allows at least 20 calls per 10 seconds per IP, so every call here
waits its turn in one shared limit. Its data is CC BY-SA: the frontend credits
TVmaze where air times are shown.
"""
import threading
import time

import requests

from app.config import settings
from app.core.logging import request_stats

TVMAZE_BASE = settings.TVMAZE_BASE_URL

# 20 calls per 10 s, with a burst of 10 so a page load's lookup never waits
# behind a background sync.
_RATE = 2.0
_BURST = 10.0
_RETRY_AFTER_429 = 5.0


class TVmazeUnavailable(Exception):
    """TVmaze failed (an error, a timeout or still rate limiting): try later."""


class _Limiter:
    def __init__(self, rate: float, burst: float):
        self.rate = rate
        self.burst = burst
        self._tokens = burst
        self._updated = time.monotonic()
        self._lock = threading.Lock()

    def wait_turn(self) -> None:
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self.burst, self._tokens + (now - self._updated) * self.rate)
            self._updated = now
            wait = max(0.0, 1 - self._tokens) / self.rate
            self._tokens -= 1
        if wait:
            time.sleep(wait)


_limiter = _Limiter(_RATE, _BURST)


def _fetch(path: str, params: dict | None = None, timeout: float = 5) -> requests.Response:
    """GET with the shared limit. One retry after a 429, in background work
    only: a page load doesn't wait for it. Raises TVmazeUnavailable on a
    network error or a server error."""
    attempts = 2 if request_stats.get() is None else 1
    for attempt in range(attempts):
        _limiter.wait_turn()
        try:
            resp = requests.get(f"{TVMAZE_BASE}{path}", params=params, timeout=timeout)
        except requests.RequestException as exc:
            raise TVmazeUnavailable(str(exc)) from exc
        if resp.status_code == 429 and attempt < attempts - 1:
            time.sleep(_RETRY_AFTER_429)
            continue
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TVmazeUnavailable(f"TVmaze {resp.status_code} for {path}")
        return resp
    raise TVmazeUnavailable(f"TVmaze 429 for {path}")  # not reached


def _get(path: str, params: dict | None = None, strict: bool = False):
    """The JSON body, or None for a 4xx (not found). When TVmaze fails, None
    too, or with strict, TVmazeUnavailable."""
    try:
        resp = _fetch(path, params)
    except TVmazeUnavailable:
        if strict:
            raise
        return None
    return resp.json() if resp.ok else None


def _schedule(show: dict) -> tuple[str | None, str | None]:
    air_time = (show.get("schedule") or {}).get("time") or None
    network = show.get("network") or {}
    web = show.get("webChannel") or {}
    country = network.get("country") or web.get("country") or {}
    return air_time, country.get("timezone") or None


def match_show(show: dict, strict: bool = False) -> dict | None:
    """
    Find a TMDb show on TVmaze and return TVmaze's show, or None. With
    strict, a TVmaze failure raises TVmazeUnavailable rather than looking
    like no match.

    Matched by TVDB id, then IMDb id (from TMDb's external_ids). A bare name
    search returns the most popular show with that name — often a different
    one — so the fallback only accepts an exact name and premiere-year match.
    """
    ids = show.get("external_ids") or {}
    for param, value in (("thetvdb", ids.get("tvdb_id")), ("imdb", ids.get("imdb_id"))):
        if value:
            match = _get("/lookup/shows", {param: value}, strict)
            if match:
                return match

    name = show.get("name") or ""
    year = (show.get("first_air_date") or "")[:4]
    for result in _get("/search/shows", {"q": name}, strict) or []:
        candidate = result.get("show") or {}
        if (
            (candidate.get("name") or "").casefold() == name.casefold()
            and (candidate.get("premiered") or "")[:4] == year
        ):
            return candidate
    return None


def fetch_show_schedule(
    show: dict, tvmaze_id: int | None = None
) -> tuple[int | None, str | None, str | None] | None:
    """
    (tvmaze_id, air_time, air_timezone) for a TMDb show, where air_time is
    "HH:MM" (24h) and air_timezone an IANA name. A show already mapped is
    read by its TVmaze id (one call); otherwise it's matched as match_show
    does. None when nothing matches or TVmaze fails.
    """
    try:
        found = _get(f"/shows/{tvmaze_id}") if tvmaze_id else None
        found = found or match_show(show)
        if not found:
            return None
        return (found.get("id"), *_schedule(found))
    except Exception:
        return None


def show_episodes(tvmaze_id: int) -> list[dict] | None:
    """Every episode of a TVmaze show, specials included. None when TVmaze
    no longer has the show (404). Raises TVmazeUnavailable when it fails."""
    resp = _fetch(f"/shows/{tvmaze_id}/episodes", {"specials": 1}, timeout=15)
    if resp.status_code == 404:
        return None
    if not resp.ok:
        raise TVmazeUnavailable(f"TVmaze {resp.status_code} for show {tvmaze_id} episodes")
    return resp.json()


def updated_shows(since: str = "day") -> dict[int, int]:
    """{tvmaze_id: last-updated unix time} for every show TVmaze changed in
    the last day (or "week"). An episode edit marks its show updated.
    Raises TVmazeUnavailable when it fails."""
    resp = _fetch("/updates/shows", {"since": since}, timeout=15)
    if not resp.ok:
        raise TVmazeUnavailable(f"TVmaze {resp.status_code} for show updates")
    return {int(k): int(v) for k, v in resp.json().items()}
