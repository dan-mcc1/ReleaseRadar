"""The title sync engine, partly in shadow.

Every tracked title has a title_sync row with a tier and a due time. Due
titles are refreshed with one combined TMDb call (a show's last two seasons
appended), which also rewrites their stored pages (title_doc). Each refresh
reduces the payload to a few facts (status, seasons, episode air dates, US
streaming services, trailers, votes) and diffs them with the last refresh's,
recording what changed as title_event rows.

Each refresh also saves the title's rating, status and, for a movie, US
release date to its show or movie row (_save_columns).

The rest is in shadow: nothing reads the events yet, and nothing here touches
what the nightly jobs diff against (seasons, in_production, episodes,
providers, videos), so the old jobs still find and send every alert. The
events are compared with what the old jobs sent before any of them is
switched over.

When a title is due:
- Tier 1 (A), on a watchlist or currently watching, or a tracked show still
  in production: daily, and every 6 hours while an episode or release is
  within 2 days.
- Tier 2 (B), every other tracked title: every 30 days.
- Any tier: the day after TMDb's change feed lists it.
"""

import copy
import logging
import random
from datetime import date, datetime, timedelta, timezone

from durable_queue.sqlalchemy import enqueue_many
from sqlalchemy import delete, select, union, update
from sqlalchemy.orm import Session

from app.models.currently_watching import CurrentlyWatching
from app.models.movie import Movie
from app.models.show import Show
from app.models.title_sync import SyncCursor, TitleEvent, TitleSync
from app.models.watched import Watched
from app.models.watchlist import Watchlist
from app.services.media_upsert import (
    RE_RELEASE_AFTER,
    get_theatrical_release_date,
    us_release_dates,
)
from app.services.provider_utils import canonical_provider_id, collapse_us_providers
from app.services.title_doc_service import APPEND, season_kind, slim, slim_season, store_doc
from app.services.tmdb_client import get, is_not_found
from app.services.trailer_notification_service import _is_upcoming

logger = logging.getLogger(__name__)

TIER_A, TIER_B = 1, 2
TIER_A_EVERY = timedelta(hours=24)
TIER_A_SOON_EVERY = timedelta(hours=6)  # while an episode or release is close
SOON = timedelta(days=2)
TIER_B_EVERY = timedelta(days=30)
# Refresh jobs queued per hourly run; the rest wait for the next run.
DUE_PER_RUN = 400
# They start this long after the hour, once the hourly alert dispatchers
# (digests, premieres, episode alerts) have had the job slots.
START_AFTER = timedelta(minutes=5)
# A queued title isn't queued again for this long; its refresh sets the real
# next due time, so a job that dies is retried then.
LEASE = timedelta(hours=6)
# Spread on the 30-day refreshes, so titles added together don't stay together.
TIER_B_JITTER = 0.1
# TMDb's change feed covers at most 14 days per query.
MAX_FEED_DAYS = 14
FEED_CURSOR = "tmdb_changes"
# Safety stop: TMDb lists 2-6k changes a day per kind, 100 a page.
MAX_FEED_PAGES = 500
KEEP_EVENTS_FOR = timedelta(days=60)
# A movie's stored date stops following TMDb this long after it.
DATE_SETTLES_AFTER = timedelta(days=60)


# ── Which titles, and when ──


def tracked_tiers(db: Session) -> dict[tuple[str, int], int]:
    """Every tracked title's tier: A if it's on someone's watchlist or
    currently watching, or a tracked show still in production (or of
    unknown status); B for the rest (watched titles that are done)."""
    active = set(
        db.execute(
            union(
                select(Watchlist.content_type, Watchlist.content_id),
                select(CurrentlyWatching.content_type, CurrentlyWatching.content_id),
            )
        ).tuples()
    )
    watched = set(db.execute(select(Watched.content_type, Watched.content_id).distinct()).tuples())
    tv_ids = [cid for kind, cid in active | watched if kind == "tv"]
    # Shows known to be finished; any other show (in production, status
    # unknown, or not cached yet) counts as airing.
    finished = set()
    if tv_ids:
        finished = set(
            db.execute(
                select(Show.id).where(Show.id.in_(tv_ids), Show.in_production == False)  # noqa: E712
            ).scalars()
        )
    tiers = {}
    for kind, cid in active | watched:
        if kind not in ("tv", "movie"):
            continue
        a = (kind, cid) in active or (kind == "tv" and cid not in finished)
        tiers[(kind, cid)] = TIER_A if a else TIER_B
    return tiers


def reconcile(db: Session, now: datetime) -> tuple[int, int]:
    """Bring title_sync in line with what's tracked: add newly tracked titles
    (due now; their first refresh records a baseline and raises nothing),
    update tiers, and drop titles nobody tracks. Returns (added, removed)."""
    want = tracked_tiers(db)
    have = {
        (kind, tid): tier
        for kind, tid, tier in db.execute(
            select(TitleSync.kind, TitleSync.tmdb_id, TitleSync.tier)
        ).tuples()
    }
    gone = [key for key in have if key not in want]
    for kind, tid in gone:
        db.execute(delete(TitleSync).where(TitleSync.kind == kind, TitleSync.tmdb_id == tid))
    added = 0
    for (kind, tid), tier in want.items():
        old = have.get((kind, tid))
        if old is None:
            db.add(TitleSync(kind=kind, tmdb_id=tid, tier=tier, next_refresh_at=now))
            added += 1
        elif old != tier:
            row = db.get(TitleSync, (kind, tid))
            row.tier = tier
            if tier == TIER_A:
                # Moving up (added to a watchlist): due within a day.
                row.next_refresh_at = min(_aware(row.next_refresh_at), now + TIER_A_EVERY)
    return added, len(gone)


def queue_due(db: Session, now: datetime) -> int:
    """Queue a refresh_title job for each due title, tier A first, to start
    START_AFTER from now. Each queued title's due time moves LEASE ahead, so
    later runs skip it while it waits, and a job that dies doesn't hold the
    head of the queue: the title comes due again when the lease runs out.
    Keyed by the due time it was queued for, so a retried run queues nothing
    twice."""
    due = db.execute(
        select(TitleSync.kind, TitleSync.tmdb_id, TitleSync.next_refresh_at)
        .where(TitleSync.next_refresh_at <= now)
        .order_by(TitleSync.tier, TitleSync.next_refresh_at)
        .limit(DUE_PER_RUN)
    ).tuples().all()
    if not due:
        return 0
    start = now + START_AFTER
    enqueue_many(
        db,
        "refresh_title",
        [{"kind": kind, "tmdb_id": tid} for kind, tid, _ in due],
        idempotency_keys=[
            f"refresh-title:{kind}:{tid}:{_aware(at).isoformat()}" for kind, tid, at in due
        ],
        run_ats=[start] * len(due),
    )
    for kind, tid, _ in due:
        db.execute(
            update(TitleSync)
            .where(TitleSync.kind == kind, TitleSync.tmdb_id == tid)
            .values(next_refresh_at=now + LEASE)
        )
    return len(due)


def plan(db: Session) -> None:
    """The hourly run: reconcile, then queue what's due. Commits."""
    now = datetime.now(timezone.utc)
    added, removed = reconcile(db, now)
    queued = queue_due(db, now)
    db.commit()
    logger.info("title sync: %d added, %d removed, %d queued", added, removed, queued)


def _interval(tier: int, facts: dict, today: date) -> timedelta:
    if tier != TIER_A:
        return TIER_B_EVERY * random.uniform(1 - TIER_B_JITTER, 1 + TIER_B_JITTER)
    soon = today + SOON
    dates = list((facts.get("episodes") or {}).values())
    if facts.get("release_date"):
        dates.append(facts["release_date"])
    for d in dates:
        if d and today.isoformat() <= d <= soon.isoformat():
            return TIER_A_SOON_EVERY
    return TIER_A_EVERY


# ── TMDb's change feed ──


def _changed_ids(kind: str, day: date) -> set[int]:
    ids: set[int] = set()
    page, pages = 1, 1
    while page <= min(pages, MAX_FEED_PAGES):
        data = get(f"/{kind}/changes",
                   params={"start_date": day.isoformat(), "end_date": day.isoformat(), "page": page})
        ids.update(r["id"] for r in data.get("results") or [] if "id" in r)
        pages = data.get("total_pages") or 0
        page += 1
    return ids


def read_change_feeds(db: Session, today: date | None = None) -> int:
    """Mark every tracked title TMDb's change feeds list as due now, for each
    whole UTC day since the cursor (at most MAX_FEED_DAYS), then move the
    cursor to today. Returns how many titles were marked. Commits.

    The feeds are read before any write and the cursor moves last, so a run
    that fails part way reads the same days again next time."""
    today = today or datetime.now(timezone.utc).date()
    cursor = db.get(SyncCursor, FEED_CURSOR)
    start = cursor.next_date if cursor else today - timedelta(days=1)
    start = max(start, today - timedelta(days=MAX_FEED_DAYS))
    db.rollback()  # no transaction open through the TMDb calls

    changed: dict[str, set[int]] = {"tv": set(), "movie": set()}
    day = start
    while day < today:
        for kind in changed:
            changed[kind] |= _changed_ids(kind, day)
        day += timedelta(days=1)

    now = datetime.now(timezone.utc)
    marked = 0
    for kind, ids in changed.items():
        ids_list = sorted(ids)
        for i in range(0, len(ids_list), 1000):
            result = db.execute(
                update(TitleSync)
                .where(TitleSync.kind == kind, TitleSync.tmdb_id.in_(ids_list[i:i + 1000]),
                       TitleSync.next_refresh_at > now)
                .values(next_refresh_at=now)
            )
            marked += result.rowcount or 0
    cursor = db.get(SyncCursor, FEED_CURSOR)
    if cursor is None:
        db.add(SyncCursor(name=FEED_CURSOR, next_date=today))
    else:
        cursor.next_date = today
    db.commit()
    logger.info("title sync: change feeds %s to %s marked %d tracked title(s) due",
                start, today - timedelta(days=1), marked)
    return marked


# ── Refreshing one title ──


def _season_numbers(payload: dict) -> list[int]:
    return sorted(
        s["season_number"] for s in payload.get("seasons") or []
        if isinstance(s.get("season_number"), int) and s["season_number"] > 0
    )


def _fetch_show(tmdb_id: int, facts: dict | None) -> dict:
    """The show with its appends and its last two seasons, in one call when
    the last refresh's seasons are still the latest, else two."""
    guess = sorted(int(n) for n in (facts or {}).get("seasons", {}) if int(n) > 0)[-2:]
    appends = APPEND["tv"] + "".join(f",season/{n}" for n in guess)
    payload = get(f"/tv/{tmdb_id}", params={"append_to_response": appends})
    missing = [n for n in _season_numbers(payload)[-2:] if f"season/{n}" not in payload]
    if missing:
        extra = get(f"/tv/{tmdb_id}",
                    params={"append_to_response": ",".join(f"season/{n}" for n in missing)})
        for n in missing:
            if f"season/{n}" in extra:
                payload[f"season/{n}"] = extra[f"season/{n}"]
    return payload


def _fetch(kind: str, tmdb_id: int, facts: dict | None) -> dict:
    if kind == "tv":
        return _fetch_show(tmdb_id, facts)
    return get(f"/movie/{tmdb_id}", params={"append_to_response": APPEND["movie"]})


def _providers(payload: dict) -> dict[int, str]:
    """Canonical US subscription services: {provider id: name}."""
    us = ((payload.get("watch/providers") or {}).get("results") or {}).get("US") or {}
    return {pid: d["name"] for pid, d in collapse_us_providers(us).items() if d["flatrate"]}


def _keep_ad_tier(old: dict, new: dict, payload: dict) -> None:
    """A service the title was on stays on while TMDb lists it only under
    "ads" (its ad-supported tier), as the streaming alerts count it: moving
    between the two lists isn't leaving and coming back."""
    us = ((payload.get("watch/providers") or {}).get("results") or {}).get("US") or {}
    ads = {str(canonical_provider_id(p["provider_id"])) for p in us.get("ads") or []}
    providers = new.setdefault("providers", {})
    for pid, name in (old.get("providers") or {}).items():
        if pid in ads and pid not in providers:
            providers[pid] = name


def _trailers(payload: dict) -> dict[str, str]:
    """Official trailers, as the trailer alerts count them: {key: name}."""
    return {
        v["key"]: v.get("name") or ""
        for v in (payload.get("videos") or {}).get("results") or []
        if v.get("key") and v.get("type") == "Trailer" and v.get("official")
    }


def facts_of(kind: str, payload: dict) -> dict:
    """What the next refresh diffs against. JSON-safe (string keys)."""
    facts = {
        "status": payload.get("status"),
        "providers": {str(k): v for k, v in sorted(_providers(payload).items())},
        "trailers": dict(sorted(_trailers(payload).items())),
        "vote": [payload.get("vote_average"), payload.get("vote_count")],
    }
    if kind == "movie":
        facts["release_date"] = get_theatrical_release_date(payload)
        return facts
    facts["in_production"] = payload.get("in_production")
    facts["seasons"] = {
        str(s["season_number"]): s.get("air_date") or None
        for s in payload.get("seasons") or [] if isinstance(s.get("season_number"), int)
    }
    episodes = {}
    fetched = []
    for key, season in payload.items():
        if not key.startswith("season/") or not isinstance(season, dict):
            continue
        fetched.append(int(key.split("/", 1)[1]))
        for ep in season.get("episodes") or []:
            episodes[f"{ep.get('season_number')}:{ep.get('episode_number')}"] = ep.get("air_date") or None
    facts["fetched_seasons"] = sorted(fetched)
    facts["episodes"] = dict(sorted(episodes.items()))
    return facts


def diff(kind: str, old: dict, new: dict, payload: dict, today: date) -> list[tuple[str, dict]]:
    """The events between two refreshes' facts, as (type, payload) pairs."""
    events: list[tuple[str, dict]] = []
    if old.get("status") != new.get("status"):
        events.append(("status_changed", {"from": old.get("status"), "to": new.get("status")}))

    old_p, new_p = old.get("providers") or {}, new.get("providers") or {}
    added = {k: v for k, v in new_p.items() if k not in old_p}
    removed = {k: v for k, v in old_p.items() if k not in new_p}
    if added or removed:
        events.append(("providers_changed", {
            "added": [{"id": int(k), "name": v} for k, v in added.items()],
            "removed": [{"id": int(k), "name": v} for k, v in removed.items()],
        }))

    new_trailers = {k: v for k, v in (new.get("trailers") or {}).items()
                    if k not in (old.get("trailers") or {})}
    if new_trailers:
        events.append(("trailer_added", {
            "videos": [{"key": k, "name": v} for k, v in new_trailers.items()],
            # The trailer alerts only go out for titles not out yet.
            "upcoming": _is_upcoming(payload, kind, today),
        }))

    if kind == "movie":
        if old.get("release_date") != new.get("release_date"):
            events.append(("release_date_changed",
                           {"from": old.get("release_date"), "to": new.get("release_date")}))
        return events

    old_s, new_s = old.get("seasons") or {}, new.get("seasons") or {}
    fetched = set(new.get("fetched_seasons") or [])
    for n, air in new_s.items():
        if n == "0":
            continue  # specials come and go; nothing alerts on them
        if n not in old_s:
            count = (sum(1 for k in new.get("episodes") or {} if k.split(":")[0] == n)
                     if int(n) in fetched else None)
            events.append(("season_added", {"season": int(n), "air_date": air, "episodes": count}))
        elif old_s[n] != air:
            events.append(("season_air_date_changed",
                           {"season": int(n), "from": old_s[n], "to": air}))

    # Episodes only of seasons both refreshes fetched: a season seen for the
    # first time is covered by season_added, or is a baseline.
    both = set(old.get("fetched_seasons") or []) & set(new.get("fetched_seasons") or [])
    old_e, new_e = old.get("episodes") or {}, new.get("episodes") or {}
    for key, air in new_e.items():
        s, e = (int(x) for x in key.split(":"))
        if s not in both:
            continue
        if key not in old_e:
            events.append(("episode_added", {"season": s, "episode": e, "air_date": air}))
        elif old_e[key] != air:
            events.append(("episode_air_date_changed",
                           {"season": s, "episode": e, "from": old_e[key], "to": air}))
    return events


def _store_docs(db: Session, kind: str, tmdb_id: int, payload: dict) -> None:
    """Rewrite the title's stored pages from the combined payload: the
    title's own, and each appended season's."""
    seasons = {k: v for k, v in payload.items() if k.startswith("season/")}
    page = {k: v for k, v in payload.items() if not k.startswith("season/")}
    store_doc(db, kind, tmdb_id, slim(page, db))
    for key, season in seasons.items():
        if isinstance(season, dict):
            store_doc(db, season_kind(int(key.split("/", 1)[1])), tmdb_id, slim_season(season, db))


def date_is_settled(stored: date | None, today: date) -> bool:
    """Whether a movie came out long enough ago to keep its stored date, so
    later edits on TMDb, often for a re-release, don't move old movies."""
    return stored is not None and stored < today - DATE_SETTLES_AFTER


def _save_columns(db: Session, kind: str, tmdb_id: int, facts: dict, payload: dict, today: date) -> None:
    """Save the rating, status and (movies) US date to the title's row, if it
    has one. A rating or status TMDb leaves out keeps the stored one; a date
    it has withdrawn is cleared."""
    row = db.get(Show if kind == "tv" else Movie, tmdb_id)
    if row is None:
        return
    if facts["status"]:
        row.status = facts["status"]
    if facts["vote"][0] is not None:
        row.vote_average = facts["vote"][0]
    if kind == "movie":
        released = date.fromisoformat(facts["release_date"]) if facts["release_date"] else None
        # A US date far later than the original: a re-release's, saved before
        # those were told apart.
        re_release = (
            released and row.release_date and row.release_date - released > RE_RELEASE_AFTER
            and any(d == row.release_date for _, d in us_release_dates(payload))
        )
        if re_release or not date_is_settled(row.release_date, today):
            row.release_date = released


def refresh_title(db: Session, kind: str, tmdb_id: int) -> list[str]:
    """Refresh one tracked title: one TMDb call (two when a show has a new
    season), its stored pages rewritten, its rating, status and date saved,
    its events recorded, its next due time set. Returns the event types
    recorded. Commits.

    A title TMDb no longer has records title_removed and leaves the sync.
    Other TMDb errors raise, so the job retries; the title stays due."""
    row = db.get(TitleSync, (kind, tmdb_id))
    if row is None:
        return []  # untracked since it was queued
    old_facts = copy.deepcopy(row.facts)
    due_at_start = _aware(row.next_refresh_at)
    db.rollback()  # no transaction open through the TMDb call

    try:
        payload = _fetch(kind, tmdb_id, old_facts)
    except Exception as exc:
        if not is_not_found(exc):
            raise
        if old_facts is not None:
            db.add(TitleEvent(kind=kind, tmdb_id=tmdb_id, type="title_removed", payload={}))
        db.execute(delete(TitleSync).where(TitleSync.kind == kind, TitleSync.tmdb_id == tmdb_id))
        db.commit()
        logger.info("title sync: %s %s is gone from TMDb", kind, tmdb_id)
        return ["title_removed"] if old_facts is not None else []

    now = datetime.now(timezone.utc)
    today = now.date()
    # Facts first: slimming the page normalizes the provider lists in place.
    facts = facts_of(kind, payload)
    if old_facts is not None:
        _keep_ad_tier(old_facts, facts, payload)
    events = diff(kind, old_facts, facts, payload, today) if old_facts is not None else []
    _store_docs(db, kind, tmdb_id, payload)

    row = db.get(TitleSync, (kind, tmdb_id))
    if row is None:
        db.commit()  # untracked meanwhile: keep the pages, skip the rest
        return []
    for type_, data in events:
        db.add(TitleEvent(kind=kind, tmdb_id=tmdb_id, type=type_, payload=data))
    _save_columns(db, kind, tmdb_id, facts, payload, today)
    row.facts = facts
    row.synced_at = now
    next_due = now + _interval(row.tier, facts, today)
    if _aware(row.next_refresh_at) != due_at_start:
        # The change feed (or a tier change) moved it mid-refresh: keep the
        # sooner of the two, so a change TMDb just listed isn't lost.
        next_due = min(next_due, _aware(row.next_refresh_at))
    row.next_refresh_at = next_due
    db.commit()
    return [t for t, _ in events]


def prune_events(db: Session) -> int:
    cutoff = datetime.now(timezone.utc) - KEEP_EVENTS_FOR
    deleted = db.execute(delete(TitleEvent).where(TitleEvent.created_at < cutoff)).rowcount or 0
    db.commit()
    return deleted


def _aware(dt: datetime) -> datetime:
    # SQLite (the tests) hands back naive datetimes.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
