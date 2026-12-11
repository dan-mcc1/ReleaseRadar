import hashlib
import json
import logging
from collections import defaultdict
from datetime import date

from durable_queue.sqlalchemy import enqueue_many
from sqlalchemy.orm import Session

from app.config.features import tier_has_premium
from app.models.currently_watching import CurrentlyWatching
from app.models.movie import Movie
from app.models.provider import MovieProvider, Provider, ShowProvider
from app.models.show import Show
from app.models.user import User
from app.models.user_streaming_service import UserStreamingService
from app.models.watched import Watched
from app.models.watchlist import Watchlist
from app.services.email_service import send_streaming_alert_email
from app.services.provider_utils import (
    CANONICAL_PROVIDER_NAMES,
    canonical_provider_id,
    collapse_us_providers,
)
from app.services.push_service import push_notification, tmdb_poster_url
from app.services.tmdb_client import is_not_found
from app.services.tmdb_movies import fetch_movie_from_tmdb
from app.services.tmdb_tv import fetch_show_from_tmdb
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)


def _fetch_fresh_us_providers(content_id: int, content_type: str) -> dict:
    if content_type == "movie":
        data = fetch_movie_from_tmdb(content_id, "watch/providers")
    else:
        data = fetch_show_from_tmdb(content_id, "watch/providers")
    if not data:
        return {}
    return data.get("watch/providers", {}).get("results", {}).get("US", {})


def _diff_and_update_providers(
    db: Session, content_id: int, content_type: str, fresh_us: dict
) -> tuple[list[str], list[str]]:
    """(added_names, removed_names); see _diff_and_update_provider_ids."""
    added, removed = _diff_and_update_provider_ids(db, content_id, content_type, fresh_us)
    return list(added.values()), list(removed.values())


def _diff_and_update_provider_ids(
    db: Session, content_id: int, content_type: str, fresh_us: dict
) -> tuple[dict[int, str], dict[int, str]]:
    """
    Diffs fresh TMDb flatrate providers against stored ones, updates the DB,
    and returns ({id: name} added, {id: name} removed) for flatrate changes.

    A service the title is already on stays on while TMDb lists it only under
    "ads" (its ad-supported tier: Prime Video, Peacock and others move titles
    between the two lists), so that move isn't read as the title leaving and
    then coming back. Being listed only under "ads" never adds a service.

    Works on canonical provider ids, the same ones ingest stores, so TMDb's
    variants (Netflix Standard with Ads, "Paramount+ Amazon Channel") never
    read as a service arriving or leaving. Stored rows may still be raw
    variants from earlier runs; they are compared by their canonical id and
    deleted in favour of one canonical row per service.
    """
    link_model = ShowProvider if content_type == "tv" else MovieProvider
    id_kwarg = {"show_id": content_id} if content_type == "tv" else {"movie_id": content_id}

    fresh_map = collapse_us_providers(fresh_us)

    stored_rows = {
        row.provider_id: row
        for row in db.query(link_model).filter_by(**id_kwarg).all()
    }

    old_flatrate = {
        canonical_provider_id(pid) for pid, row in stored_rows.items() if row.flatrate
    }
    new_flatrate = {pid for pid, data in fresh_map.items() if data["flatrate"]}
    ad_tier = {canonical_provider_id(p["provider_id"]) for p in fresh_us.get("ads") or []}
    kept_on_ads = (old_flatrate & ad_tier) - new_flatrate
    new_flatrate |= kept_on_ads
    added_ids = new_flatrate - old_flatrate
    removed_ids = old_flatrate - new_flatrate

    # Build a name lookup: fresh data first, then the canonical overrides, then
    # the Provider row for providers that left.
    provider_names: dict[int, str] = {pid: d["name"] for pid, d in fresh_map.items()}
    for pid in removed_ids:
        if pid in CANONICAL_PROVIDER_NAMES:
            provider_names.setdefault(pid, CANONICAL_PROVIDER_NAMES[pid])
    missing_names = [pid for pid in removed_ids if pid not in provider_names]
    if missing_names:
        for p in db.query(Provider).filter(Provider.id.in_(missing_names)).all():
            provider_names.setdefault(p.id, p.name)

    # Insert Provider master rows for canonical ids we haven't seen; an
    # existing row keeps its name and logo.
    if fresh_map:
        existing_ids = {
            p.id
            for p in db.query(Provider).filter(Provider.id.in_(list(fresh_map.keys()))).all()
        }
        new_providers = [
            Provider(id=pid, name=data["name"], logo_path=data["logo_path"])
            for pid, data in fresh_map.items()
            if pid not in existing_ids
        ]
        if new_providers:
            db.add_all(new_providers)
            # Written now rather than at the caller's commit: sessions don't
            # autoflush, so the next title in a nightly refresh wouldn't see
            # them in the query above and would add the same provider again.
            db.flush()

    # Upsert junction rows
    for pid, data in fresh_map.items():
        row = stored_rows.get(pid)
        if row is None:
            db.add(
                link_model(
                    provider_id=pid,
                    flatrate=data["flatrate"],
                    rent=data["rent"],
                    buy=data["buy"],
                    **id_kwarg,
                )
            )
        else:
            row.flatrate = data["flatrate"] or pid in kept_on_ads
            row.rent = data["rent"]
            row.buy = data["buy"]

    # Delete stale junction rows, including legacy variant rows, but not a
    # service kept on while it's listed only under "ads".
    for pid in set(stored_rows.keys()) - set(fresh_map.keys()):
        if canonical_provider_id(pid) in kept_on_ads:
            stored_rows[pid].flatrate = True
        else:
            db.delete(stored_rows[pid])

    added = {pid: provider_names.get(pid, str(pid)) for pid in added_ids}
    removed = {pid: provider_names.get(pid, str(pid)) for pid in removed_ids}
    return added, removed


def ensure_providers_populated(db: Session, content_id: int, content_type: str) -> None:
    """
    Fast path for newly-tracked content: if no provider rows exist yet, fetch
    and insert them immediately rather than waiting for the nightly refresh.
    Failures are swallowed — the nightly job is the reliable fallback.
    """
    link_model = ShowProvider if content_type == "tv" else MovieProvider
    id_kwarg = {"show_id": content_id} if content_type == "tv" else {"movie_id": content_id}

    already_stored = db.query(link_model).filter_by(**id_kwarg).first() is not None
    if already_stored:
        return

    try:
        fresh = _fetch_fresh_us_providers(content_id, content_type)
        _diff_and_update_providers(db, content_id, content_type, fresh)
        # No commit — caller owns the transaction
    except Exception:
        logger.warning(
            "could not back-fill providers for %s %s; the nightly refresh will retry",
            content_type, content_id, exc_info=True,
        )


def ensure_providers_populated_bg(content_id: int, content_type: str) -> None:
    """Background-safe wrapper: opens its own session and commits."""
    db = SessionLocal()
    try:
        ensure_providers_populated(db, content_id, content_type)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("ensure_providers_populated_bg failed for %s %s", content_type, content_id)
    finally:
        db.close()


def _alert_key(user_id: str, alerts: list[dict]) -> str:
    """The send job's idempotency key, also its email's Resend key. It names
    the alerts' content, so two overlapping runs that find the same changes
    queue one job, while a different change later the same day gets its own."""
    digest = hashlib.sha256(json.dumps(alerts, sort_keys=True).encode()).hexdigest()[:16]
    return f"streaming:{user_id}:{date.today().isoformat()}:{digest}"


def refresh_streaming_providers(db: Session) -> None:
    """
    Daily task: refresh TMDb watch providers for all tracked content, detect
    flatrate additions/removals, and queue a send_streaming_alerts job for
    each opted-in user affected. The provider changes and the queued jobs
    commit together: a run that dies part way leaves neither, so the next run
    finds the same changes, and one that finishes never alerts on them again.
    """
    tracked: set[tuple[int, str]] = set()
    for row in db.query(Watchlist.content_id, Watchlist.content_type).distinct():
        tracked.add((row.content_id, row.content_type))
    for row in db.query(CurrentlyWatching.content_id, CurrentlyWatching.content_type).distinct():
        tracked.add((row.content_id, row.content_type))
    # Finished shows still in production: "My services" shows where their
    # next season lands. Their trackers get no change alerts (_alerts_by_user
    # only alerts Watchlist and Currently Watching), just fresh provider data.
    for (show_id,) in (
        db.query(Watched.content_id)
        .join(Show, Show.id == Watched.content_id)
        .filter(Watched.content_type == "tv", Show.in_production == True)  # noqa: E712
        .distinct()
    ):
        tracked.add((show_id, "tv"))

    if not tracked:
        return

    changes: dict[tuple[int, str], dict] = {}
    for content_id, content_type in sorted(tracked, key=lambda t: (t[1], t[0])):
        try:
            fresh = _fetch_fresh_us_providers(content_id, content_type)
            added, removed = _diff_and_update_provider_ids(db, content_id, content_type, fresh)
            if added or removed:
                changes[(content_id, content_type)] = {"added": added, "removed": removed}
        except Exception as exc:
            if is_not_found(exc):
                logger.info("streaming: %s %s is no longer on TMDb; skipped", content_type, content_id)
            else:
                logger.exception("streaming: failed to refresh %s %s", content_type, content_id)

    user_alerts = _alerts_by_user(db, changes) if changes else {}
    jobs = [
        {"user_id": uid, "alerts": alerts, "key": _alert_key(uid, alerts)}
        for uid, alerts in sorted(user_alerts.items())
    ]
    enqueue_many(
        db,
        "send_streaming_alerts",
        jobs,
        idempotency_keys=[job["key"] for job in jobs],
    )
    db.commit()
    if jobs:
        logger.info("streaming: queued alerts for %d user(s)", len(jobs))


# Who hasn't picked services in My services hears about these: the main
# on-demand subscriptions, by canonical TMDb provider id. Live-TV bundles
# (fuboTV, Philo, Sling, YouTube TV) list a movie while one of their channels
# airs it and drop it days later, and network apps (NBC, ABC) rotate recent
# episodes, so their changes reach only people who picked those services.
MAIN_SERVICES = frozenset({
    8,     # Netflix
    9,     # Amazon Prime Video
    337,   # Disney Plus
    384,   # Max
    15,    # Hulu
    350,   # Apple TV+
    2616,  # Paramount+
    386,   # Peacock
    43,    # Starz
    34,    # MGM+
    526,   # AMC+
    283,   # Crunchyroll
})


def _user_services(db: Session, user_ids: list[str]) -> dict[str, set[int]]:
    """Each user's services from My services, as canonical provider ids."""
    services: dict[str, set[int]] = defaultdict(set)
    for uid, pid in db.query(UserStreamingService.user_id, UserStreamingService.provider_id).filter(
        UserStreamingService.user_id.in_(user_ids)
    ):
        services[uid].add(canonical_provider_id(pid))
    return services


def _for_user(change: dict, services: set[int]) -> tuple[list[str], list[str]]:
    """The (added, removed) names one user hears about: changes to their own
    services, or to MAIN_SERVICES when they haven't picked any."""
    wanted = services or MAIN_SERVICES

    def names(by_id: dict[int, str]) -> list[str]:
        return sorted(name for pid, name in by_id.items() if pid in wanted)
    return names(change["added"]), names(change["removed"])


def _alerts_by_user(db: Session, changes: dict[tuple[int, str], dict]) -> dict[str, list[dict]]:
    """Each opted-in tracker's alerts for the changed titles: titles on their
    watchlist (alerts on) or currently watching, and changes to services they
    have in My services (the main subscriptions when they've picked none)."""
    # Bulk-load title/poster info
    movie_ids = [cid for (cid, ct) in changes if ct == "movie"]
    show_ids = [cid for (cid, ct) in changes if ct == "tv"]

    movie_info = {}
    if movie_ids:
        for m in db.query(Movie).filter(Movie.id.in_(movie_ids)).all():
            movie_info[m.id] = {"title": m.title, "poster_path": m.poster_path}

    show_info = {}
    if show_ids:
        for s in db.query(Show).filter(Show.id.in_(show_ids)).all():
            show_info[s.id] = {"title": s.name, "poster_path": s.poster_path}

    # Map user_id -> list of alert dicts
    user_alerts: dict[str, list] = defaultdict(list)
    trackers: dict[tuple[int, str], set[str]] = {}

    for (content_id, content_type), change in changes.items():

        watchlist_uids = {
            r.user_id
            for r in db.query(Watchlist.user_id).filter(
                Watchlist.content_id == content_id,
                Watchlist.content_type == content_type,
                Watchlist.notify == True,  # noqa: E712
            )
        }
        cw_uids = {
            r.user_id
            for r in db.query(CurrentlyWatching.user_id).filter(
                CurrentlyWatching.content_id == content_id,
                CurrentlyWatching.content_type == content_type,
            )
        }

        trackers[(content_id, content_type)] = watchlist_uids | cw_uids

    services = _user_services(db, sorted({u for uids in trackers.values() for u in uids}))
    for (content_id, content_type), uids in trackers.items():
        change = changes[(content_id, content_type)]
        info = (movie_info if content_type == "movie" else show_info).get(content_id, {})
        for uid in sorted(uids):
            added, removed = _for_user(change, services.get(uid, set()))
            if not added and not removed:
                continue
            user_alerts[uid].append({
                "title": info.get("title", "Unknown"),
                "content_type": content_type,
                "content_id": content_id,
                "poster_path": info.get("poster_path"),
                "added": added,
                "removed": removed,
            })

    if not user_alerts:
        return {}

    opted_in = {
        uid
        for uid, tier in db.query(User.id, User.subscription_tier).filter(
            User.id.in_(list(user_alerts.keys())),
            User.notify_streaming_changes == True,  # noqa: E712
        )
        if tier_has_premium(tier)
    }
    return {uid: alerts for uid, alerts in user_alerts.items() if uid in opted_in}


def send_user_streaming_alerts(db: Session, user_id: str, alerts: list[dict], key: str) -> None:
    """
    Email and push one user's streaming changes; the send_streaming_alerts
    job. The email carries key as its Resend idempotency key and raises if it
    fails, so the job retries without emailing twice. Pushes go out after it.
    """
    user = db.get(User, user_id)
    if (
        user is None
        or not user.notify_streaming_changes
        or not tier_has_premium(user.subscription_tier)
    ):
        return

    if user.email_notifications and user.email:
        send_streaming_alert_email(
            user.email,
            user.username or "",
            alerts,
            uid=user.id,
            idempotency_key=key,
        )

    if user.push_notifications_enabled and user.push_notify_streaming_changes:
        alerts = [a for a in alerts if a["added"] or a["removed"]]
        if not alerts:
            return
        try:
            if len(alerts) == 1:
                alert = alerts[0]
                push_notification(
                    db,
                    user.id,
                    type="streaming_change",
                    title=f"Streaming update: {alert['title']}",
                    body=_change_text(alert),
                    content_type=alert["content_type"],
                    content_id=alert["content_id"],
                    image_url=tmdb_poster_url(alert.get("poster_path")),
                )
            else:
                # Several titles: one push, not one each.
                lines = [f"{a['title']}: {_change_text(a)}" for a in alerts[:3]]
                if len(alerts) > 3:
                    lines.append(f"and {len(alerts) - 3} more")
                push_notification(
                    db,
                    user.id,
                    type="streaming_change",
                    title=f"Streaming updates for {len(alerts)} titles",
                    body="; ".join(lines),
                    image_url=tmdb_poster_url(alerts[0].get("poster_path")),
                )
        except Exception:
            logger.exception("streaming: failed to push to user %s", user.id)


def _change_text(alert: dict) -> str:
    """ "now on Netflix — leaving Hulu"."""
    parts = []
    if alert["added"]:
        parts.append("now on " + ", ".join(alert["added"]))
    if alert["removed"]:
        parts.append("leaving " + ", ".join(alert["removed"]))
    return " — ".join(parts)
