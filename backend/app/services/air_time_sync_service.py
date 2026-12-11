"""
Exact per-episode air times from TVmaze, into episode.air_at.

The hourly sync_air_times job (app/jobs/catalog.py) refreshes, in order:
1. tracked shows TVmaze changed since their last read, from its
   /updates/shows feed (an episode edit marks its show updated);
2. tracked shows never read yet (just added, or newly matched), in production
   first, matching each to TVmaze by TMDb's TVDB/IMDb ids;
3. airing shows not read for RESYNC_AFTER, in case a feed was missed (and
   to try matching again ones TVmaze didn't have).

Each read is one call for the show's whole episode list, matched to our
episodes by season and number. A time is stored only when TVmaze has a real
one (streaming episodes often have only a date, with a noon-UTC placeholder
stamp) and its date fits TMDb's air date. Only episode.air_at and the
show's tvmaze_id and air_times_synced_at are written.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select, union
from sqlalchemy.orm import Session

from app.models.currently_watching import CurrentlyWatching
from app.models.episode import Episode
from app.models.show import Show
from app.models.watched import Watched
from app.models.watchlist import Watchlist
from app.services import tmdb_client, tvmaze_service
from app.services.tvmaze_service import TVmazeUnavailable

logger = logging.getLogger(__name__)

# Shows read per hourly run. Each is one or two TVmaze calls (three when it
# needs matching first, plus one TMDb call), at TVmaze's 2 calls a second.
SYNC_PER_RUN = 200
RESYNC_AFTER = timedelta(days=30)


def _tracked_show_ids():
    return union(
        select(Watchlist.content_id).where(Watchlist.content_type == "tv"),
        select(CurrentlyWatching.content_id).where(CurrentlyWatching.content_type == "tv"),
        select(Watched.content_id).where(Watched.content_type == "tv"),
    ).subquery()


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def due_shows(db: Session, now: datetime, updated: dict[int, int] | None) -> list[int]:
    """Show ids to read this run, feed changes first, at most SYNC_PER_RUN."""
    tracked = select(_tracked_show_ids().c.content_id)
    due: list[int] = []

    if updated:
        mapped = db.execute(
            select(Show.id, Show.tvmaze_id, Show.air_times_synced_at).where(
                Show.id.in_(tracked),
                Show.tvmaze_id.in_(list(updated)),
                Show.air_times_synced_at.isnot(None),
            )
        ).all()
        due += [sid for sid, tid, synced in mapped
                if updated[tid] > _aware(synced).timestamp()]

    never = db.execute(
        select(Show.id)
        .where(Show.id.in_(tracked), Show.air_times_synced_at.is_(None))
        .order_by(Show.in_production.desc().nulls_last(), Show.id)
        .limit(SYNC_PER_RUN)
    ).scalars().all()
    stale = db.execute(
        select(Show.id)
        .where(
            Show.id.in_(tracked),
            Show.in_production == True,  # noqa: E712
            Show.air_times_synced_at < now - RESYNC_AFTER,
        )
        .order_by(Show.air_times_synced_at)
        .limit(SYNC_PER_RUN)
    ).scalars().all()

    # Feed changes first, but a busy feed day leaves room for new shows.
    reserved = SYNC_PER_RUN // 4
    first = due[: SYNC_PER_RUN - reserved]
    seen: set[int] = set()
    ordered = []
    for sid in [*first, *never, *due[len(first):], *stale]:
        if sid not in seen:
            seen.add(sid)
            ordered.append(sid)
    return ordered[:SYNC_PER_RUN]


def _parse_stamp(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc) if value else None
    except ValueError:
        return None


def episode_times(episodes: list[dict]) -> dict[tuple[int, int], tuple[date, datetime]]:
    """{(season, number): (local air date, UTC instant)} for TVmaze episodes
    with a real air time. Ones with only a date carry a placeholder stamp
    (noon UTC), so they're left out."""
    out = {}
    for ep in episodes:
        season, number = ep.get("season"), ep.get("number")
        if season is None or number is None or not ep.get("airtime"):
            continue
        stamp = _parse_stamp(ep.get("airstamp"))
        try:
            local = date.fromisoformat(ep.get("airdate") or "")
        except ValueError:
            continue
        if stamp is not None:
            out[(season, number)] = (local, stamp)
    return out


def apply_times(db: Session, show_id: int, times: dict) -> int:
    """Set air_at on the show's episodes; an episode TVmaze has no time for,
    or whose TVmaze air date isn't TMDb's (the two number it differently, or
    one has moved it), gets none. Returns how many changed. When TMDb later
    moves an episode, the nightly refresh marks the show to be read again."""
    changed = 0
    for ep in db.query(Episode).filter(Episode.show_id == show_id):
        found = times.get((ep.season_number, ep.episode_number))
        new = None
        if found and found[0] == ep.air_date:
            new = found[1]
        if _aware(ep.air_at) != new:
            ep.air_at = new
            changed += 1
    return changed


def _match(show_id: int, name: str, first_air_date: date | None) -> int | None:
    """The show's TVmaze id, or None when TVmaze doesn't have it. A TMDb or
    TVmaze failure raises, so the show is retried rather than marked
    unmatched."""
    try:
        ids = tmdb_client.get(f"/tv/{show_id}/external_ids")
    except Exception as exc:
        if not tmdb_client.is_not_found(exc):
            raise
        ids = {}
    found = tvmaze_service.match_show({
        "name": name,
        "first_air_date": first_air_date.isoformat() if first_air_date else "",
        "external_ids": ids or {},
    }, strict=True)
    return found.get("id") if found else None


def sync_show(db: Session, show_id: int, now: datetime) -> bool:
    """Read one show's air times from TVmaze and store them. False when
    TVmaze failed; the show stays due and is retried next run."""
    show = db.get(Show, show_id)
    if show is None:
        return True
    tvmaze_id, name, first_air_date = show.tvmaze_id, show.name, show.first_air_date
    db.rollback()  # no transaction open through the TVmaze calls

    try:
        if tvmaze_id is None:
            tvmaze_id = _match(show_id, name, first_air_date)
        episodes = tvmaze_service.show_episodes(tvmaze_id) if tvmaze_id else None
    except Exception as exc:  # TVmazeUnavailable, or TMDb while matching
        logger.warning("air times: reading show %s failed: %s", show_id, exc)
        return False

    show = db.get(Show, show_id)
    if show is None:
        return True
    if tvmaze_id and episodes is None:
        tvmaze_id = None  # TVmaze dropped it; matched afresh next resync
    show.tvmaze_id = tvmaze_id
    changed = apply_times(db, show_id, episode_times(episodes or []))
    show.air_times_synced_at = now
    db.commit()
    if changed:
        logger.info("air times: %d episode(s) of show %s changed", changed, show_id)
    return True


def sync_air_times(db: Session, now: datetime | None = None) -> dict:
    """One run: read TVmaze's update feed, then each due show. Returns counts."""
    now = now or datetime.now(timezone.utc)
    try:
        # A week, not a day: one call either way, and a run or two missed
        # (downtime, a failed call) loses nothing.
        updated = tvmaze_service.updated_shows("week")
    except TVmazeUnavailable as exc:
        logger.warning("air times: TVmaze update feed failed: %s", exc)
        updated = None
    shows = due_shows(db, now, updated)
    db.rollback()
    done = failed = 0
    for show_id in shows:
        if sync_show(db, show_id, now):
            done += 1
        else:
            failed += 1
            if failed >= 5:
                logger.warning("air times: stopping after %d TVmaze failures", failed)
                break
    return {"due": len(shows), "synced": done, "failed": failed}
