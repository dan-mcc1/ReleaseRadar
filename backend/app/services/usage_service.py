"""
Who is using the app, for the admin pages.

Two kinds of evidence, both reduced to Eastern days: things people did (their
dated rows in the list tables; the activity table only keeps 7 days) and
visits (user_visit, one row per person per day they made a signed-in request).
"""
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from zoneinfo import ZoneInfo

from cachetools import TTLCache
from sqlalchemy import func, literal, or_, select, union_all
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.db import session as db_session
from app.models.currently_watching import CurrentlyWatching
from app.models.episode_watched import EpisodeWatched
from app.models.favorite import Favorite
from app.models.movie import Movie
from app.models.review import Review
from app.models.show import Show
from app.models.user import User
from app.models.user_visit import UserVisit
from app.models.watched import Watched
from app.models.watchlist import Watchlist

logger = logging.getLogger(__name__)

EASTERN = ZoneInfo("America/New_York")
USED_WITHIN = timedelta(days=7)
USING_WITHIN = timedelta(days=14)
NEW_FOR = timedelta(days=7)
# The hour the nightly job puts returning shows back on watchlists.
NIGHTLY_HOUR = 3

# People whose visit was just saved, so most requests don't write.
_recent_visits: TTLCache = TTLCache(maxsize=10_000, ttl=3600)
_visits_lock = Lock()


def _eastern_day(at: datetime) -> date:
    return _aware(at).astimezone(EASTERN).date()


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def record_visit(user_id: str) -> None:
    """Note that this person used the app today. Never raises: it runs on
    every signed-in request, which must not fail over a statistic."""
    day = datetime.now(EASTERN).date()
    key = (user_id, day)
    with _visits_lock:
        if key in _recent_visits:
            return
        _recent_visits[key] = True
    try:
        # Its own session, so a failure can't spoil the request's.
        with db_session.SessionLocal() as db:
            insert = (postgresql if db.get_bind().dialect.name == "postgresql" else sqlite).insert
            db.execute(insert(UserVisit).values(user_id=user_id, day=day).on_conflict_do_nothing())
            db.commit()
    except Exception:
        logger.exception("couldn't record a visit for %s", user_id)


def _actions(user_id: str | None = None):
    """Every dated thing people did, as one subquery."""
    def source(model, kind, at, content_type=None, content_id=None):
        query = select(
            model.user_id.label("user_id"),
            at.label("at"),
            literal(kind).label("kind"),
            (content_type if content_type is not None else model.content_type).label("content_type"),
            (content_id if content_id is not None else model.content_id).label("content_id"),
        ).where(at.isnot(None))
        return query.where(model.user_id == user_id) if user_id else query

    return union_all(
        source(Watchlist, "watchlist", Watchlist.added_at),
        source(CurrentlyWatching, "watching", CurrentlyWatching.added_at),
        source(Watched, "watched", Watched.watched_at),
        source(EpisodeWatched, "episode", EpisodeWatched.watched_at,
               content_type=literal("tv"), content_id=EpisodeWatched.show_id),
        source(Favorite, "favorite", Favorite.added_at),
        source(Review, "review", Review.created_at),
    ).subquery()


def _is_nightly(kind: str, content_type: str, at: datetime) -> bool:
    """A show the nightly job put back on a watchlist, not something the
    person did."""
    return (kind == "watchlist" and content_type == "tv"
            and _aware(at).astimezone(EASTERN).hour == NIGHTLY_HOUR)


def _action_hours(db: Session, user_ids: list[str] | None = None) -> list[tuple[str, datetime, int]]:
    """(user id, UTC hour, number of actions), without the nightly job's rows.
    Grouped by hour because Eastern days start on one, so days can be worked
    out here instead of in each database's own time zone functions."""
    a = _actions()
    if db.get_bind().dialect.name == "postgresql":
        hour = func.to_char(func.timezone("UTC", a.c.at), "YYYY-MM-DD HH24")
    else:
        hour = func.strftime("%Y-%m-%d %H", a.c.at)
    query = select(a.c.user_id, hour, a.c.kind, a.c.content_type, func.count())
    if user_ids is not None:
        query = query.where(a.c.user_id.in_(user_ids))
    out = []
    for user_id, h, kind, content_type, count in db.execute(
        query.group_by(a.c.user_id, hour, a.c.kind, a.c.content_type)
    ):
        at = datetime.strptime(h, "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
        if not _is_nightly(kind, content_type, at):
            out.append((user_id, at, count))
    return out


@dataclass
class Usage:
    joined: date | None
    actions: int = 0
    days: set[date] = field(default_factory=set)

    @property
    def last_active(self) -> date | None:
        return max(self.days, default=None)

    @property
    def came_back(self) -> bool:
        return any(d > self.joined for d in self.days) if self.joined else len(self.days) > 1

    def active_since(self, day: date) -> bool:
        return self.last_active is not None and self.last_active > day

    def status(self, today: date) -> str:
        if self.active_since(today - USING_WITHIN) and len(self.days) >= 2:
            return "using"
        if self.joined and self.joined > today - NEW_FOR:
            return "new"
        if not self.actions and not self.came_back:
            return "never_started"
        return "quiet"


def usage_by_user(db: Session, users: list[User], now: datetime | None = None) -> dict[str, Usage]:
    """Usage per user id. Days before someone joined (imported history) or in
    the future don't count as active; their actions still count."""
    today = _eastern_day(now or datetime.now(timezone.utc))
    out = {u.id: Usage(joined=_eastern_day(u.created_at) if u.created_at else None) for u in users}
    if not out:
        return out

    def add_day(user_id: str, day: date) -> None:
        joined = out[user_id].joined
        if day <= today and (joined is None or day >= joined):
            out[user_id].days.add(day)

    ids = list(out)
    for user_id, at, count in _action_hours(db, ids):
        out[user_id].actions += count
        add_day(user_id, _eastern_day(at))
    for user_id, day in db.query(UserVisit.user_id, UserVisit.day).filter(UserVisit.user_id.in_(ids)):
        add_day(user_id, day)
    return out


def usage_summary(db: Session, now: datetime | None = None) -> dict:
    """The totals, over everyone but admins and accounts marked don't count."""
    now = now or datetime.now(timezone.utc)
    today = _eastern_day(now)
    users = (
        db.query(User)
        .filter(User.exclude_from_stats.is_(False),
                or_(User.subscription_tier.is_(None), User.subscription_tier != "admin"))
        .all()
    )
    usage = usage_by_user(db, users, now).values()
    return {
        "real_users": len(users),
        "used_this_week": sum(u.active_since(today - USED_WITHIN) for u in usage),
        "came_back": sum(u.came_back for u in usage),
        "never_added": sum(not u.actions for u in usage),
        "visits_since": db.query(func.min(UserVisit.day)).scalar(),
    }


def action_counts(db: Session, now: datetime | None = None) -> dict:
    """How many things people did: in total, and in the last 7 and 30 days."""
    now = now or datetime.now(timezone.utc)
    rows = [(at, count) for _, at, count in _action_hours(db)]

    def since(days: int) -> int:
        return sum(count for at, count in rows if now - timedelta(days=days) <= at <= now)

    return {"total": sum(count for _, count in rows), "last_7d": since(7), "last_30d": since(30)}


def recent_actions(db: Session, user_id: str, limit: int = 50) -> list[dict]:
    """One person's latest actions, newest first. Episodes of a show watched
    on one day are one entry, with their count. Reads all their rows (a few
    thousand at most), since one long show can be over a thousand of them."""
    a = _actions(user_id)
    rows = db.execute(
        select(a.c.at, a.c.kind, a.c.content_type, a.c.content_id)
        .order_by(a.c.at.desc())
    ).all()
    entries: dict[tuple, dict] = {}
    for at, kind, content_type, content_id in rows:
        if _is_nightly(kind, content_type, at):
            continue
        key = (kind, content_type, content_id, _eastern_day(at) if kind == "episode" else at)
        if key in entries:
            entries[key]["count"] += 1
        elif len(entries) < limit:
            entries[key] = {"kind": kind, "content_type": content_type, "content_id": content_id,
                            "at": _aware(at), "count": 1}

    ids = defaultdict(set)
    for e in entries.values():
        ids[e["content_type"]].add(e["content_id"])
    titles = {("tv", i): name for i, name in
              db.query(Show.id, Show.name).filter(Show.id.in_(ids["tv"]))}
    titles |= {("movie", i): title for i, title in
               db.query(Movie.id, Movie.title).filter(Movie.id.in_(ids["movie"]))}
    for e in entries.values():
        e["title"] = titles.get((e["content_type"], e["content_id"]))
    return list(entries.values())


def recent_visits(db: Session, user_id: str, limit: int = 30) -> list[date]:
    return [d for (d,) in db.query(UserVisit.day).filter(UserVisit.user_id == user_id)
            .order_by(UserVisit.day.desc()).limit(limit)]
