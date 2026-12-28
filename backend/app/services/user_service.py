# app/services/user_service.py
import re
from sqlalchemy.orm import Session
from sqlalchemy import and_, case, or_, func, literal, text
from datetime import datetime, timezone
from app.models.user import User
from app.models.watchlist import Watchlist
from app.models.watched import Watched
from app.models.movie import Movie
from app.models.show import Show
from app.models.block import Block
from app.models.friendship import Friendship
from app.schemas.common import USERNAME_MAX_LEN, USERNAME_MIN_LEN


def create_user(
    db: Session,
    user_id: str,
    email: str = None,
    username: str = None,
    avatar_key: str = None,
    display_name: str | None = None,
    terms_version: str | None = None,
):
    """
    Create a user in the database if they don't exist. An existing account is
    returned as is: its recorded Terms acceptance is never overwritten.
    """
    existing = db.query(User).filter_by(id=user_id).first()
    if existing:
        return existing

    cleaned_display = (display_name or "").strip() or None

    db_user = User(
        id=user_id,
        email=email,
        username=username,
        display_name=cleaned_display,
        created_at=datetime.now(timezone.utc),
        avatar_key=avatar_key,
        terms_accepted_at=datetime.now(timezone.utc) if terms_version else None,
        terms_version=terms_version,
    )
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user


def get_user(db: Session, user_id: str):
    """
    Get a user by ID.
    """
    return db.get(User, user_id)


def update_user_email(db: Session, user_id: str, new_email: str):
    """
    Update the email of a user.
    """
    user = db.get(User, user_id)
    if not user:
        return None

    user.email = new_email
    db.commit()
    db.refresh(user)
    return user


def update_display_name(db: Session, user_id: str, new_display_name: str | None):
    """Set or clear a user's display name. Pass an empty string or None to clear."""
    user = db.get(User, user_id)
    if not user:
        return None
    cleaned = (new_display_name or "").strip()
    user.display_name = cleaned or None
    db.commit()
    db.refresh(user)
    return user


def update_username(db: Session, user_id: str, new_username: str):
    """
    Set or update the username of a user. Returns None if username is taken.
    """
    taken = (
        db.query(User).filter(User.username == new_username, User.id != user_id).first()
    )
    if taken:
        return None

    user = db.get(User, user_id)
    if not user:
        return None

    user.username = new_username
    db.commit()
    db.refresh(user)
    return user


def update_avatar_key(db: Session, user_id: str, avatar_key: str | None):
    user = db.get(User, user_id)
    if not user:
        return None
    user.avatar_key = avatar_key
    db.commit()
    db.refresh(user)
    return user


def is_username_available(db: Session, username: str) -> bool:
    """
    Check whether a username is available.
    """
    return db.query(User).filter(User.username == username).first() is None


def username_from_email(db: Session, email: str) -> str:
    """
    An available username made from the part of the address before the @.
    A +tag is dropped, characters usernames can't hold become underscores, and
    a number is added when the name is taken (in any letter case).
    """
    local = email.split("@")[0].split("+")[0]
    base = re.sub(r"[^a-zA-Z0-9]+", "_", local).strip("_")[:USERNAME_MAX_LEN]
    if len(base) < USERNAME_MIN_LEN:
        base = f"user_{base}".rstrip("_")
    candidate, number = base, 1
    while (
        db.query(User.id).filter(func.lower(User.username) == candidate.lower()).first()
    ):
        number += 1
        candidate = f"{base[:USERNAME_MAX_LEN - len(str(number))]}{number}"
    return candidate


def get_profile_watchlist(db: Session, user_id: str) -> dict:
    """
    Return a user's watchlist sorted by most recently added.
    Returns lightweight objects (id, title/name, poster_path, added_at) only.
    """
    movies = (
        db.query(Movie.id, Movie.title, Movie.poster_path, Watchlist.added_at)
        .join(
            Watchlist,
            and_(
                Watchlist.content_id == Movie.id,
                Watchlist.content_type == "movie",
                Watchlist.user_id == user_id,
            ),
        )
        .order_by(Watchlist.added_at.desc())
        .all()
    )
    shows = (
        db.query(Show.id, Show.name, Show.poster_path, Watchlist.added_at)
        .join(
            Watchlist,
            and_(
                Watchlist.content_id == Show.id,
                Watchlist.content_type == "tv",
                Watchlist.user_id == user_id,
            ),
        )
        .order_by(Watchlist.added_at.desc())
        .all()
    )
    return {
        "movies": [
            {
                "id": r.id,
                "title": r.title,
                "poster_path": r.poster_path,
                "added_at": r.added_at,
            }
            for r in movies
        ],
        "shows": [
            {
                "id": r.id,
                "name": r.name,
                "poster_path": r.poster_path,
                "added_at": r.added_at,
            }
            for r in shows
        ],
    }


def get_profile_preview_data(db: Session, user_id: str, preview_limit: int = 5) -> dict:
    """
    Single-query replacement for the four separate preview calls previously run
    in parallel threads (watchlist, watched, favorites, friends).

    Uses a UNION ALL with a section discriminator and per-branch window functions
    so the database trims the watchlist/watched previews before returning any rows.
    Favorites and friends have no row limit.
    """
    sql = text("""
        WITH preview AS (
            SELECT
                'watchlist_movie'::text AS section,
                m.id                   AS content_id,
                m.title                AS display_name,
                m.poster_path,
                wl.added_at            AS ts,
                NULL::text             AS friend_id,
                NULL::text             AS friend_username,
                NULL::text             AS friend_display_name,
                NULL::integer          AS friendship_id,
                ROW_NUMBER() OVER (ORDER BY wl.added_at DESC) AS rn,
                COUNT(*)    OVER ()                           AS section_total
            FROM movie m
            JOIN watchlist wl ON wl.content_id = m.id
                             AND wl.content_type = 'movie'
                             AND wl.user_id = :uid

            UNION ALL

            SELECT
                'watchlist_show', s.id, s.name, s.poster_path, wl.added_at,
                NULL, NULL, NULL, NULL,
                ROW_NUMBER() OVER (ORDER BY wl.added_at DESC),
                COUNT(*) OVER ()
            FROM show s
            JOIN watchlist wl ON wl.content_id = s.id
                             AND wl.content_type = 'tv'
                             AND wl.user_id = :uid

            UNION ALL

            SELECT
                'watched_movie', m.id, m.title, m.poster_path, w.watched_at,
                NULL, NULL, NULL, NULL,
                ROW_NUMBER() OVER (ORDER BY w.watched_at DESC),
                COUNT(*) OVER ()
            FROM movie m
            JOIN watched w ON w.content_id = m.id
                          AND w.content_type = 'movie'
                          AND w.user_id = :uid

            UNION ALL

            SELECT
                'watched_show', s.id, s.name, s.poster_path, w.watched_at,
                NULL, NULL, NULL, NULL,
                ROW_NUMBER() OVER (ORDER BY w.watched_at DESC),
                COUNT(*) OVER ()
            FROM show s
            JOIN watched w ON w.content_id = s.id
                          AND w.content_type = 'tv'
                          AND w.user_id = :uid

            UNION ALL

            SELECT
                'favorite_movie', m.id, m.title, m.poster_path, NULL,
                NULL, NULL, NULL, NULL, 1, 0
            FROM movie m
            JOIN favorite f ON f.content_id = m.id
                           AND f.content_type = 'movie'
                           AND f.user_id = :uid

            UNION ALL

            SELECT
                'favorite_show', s.id, s.name, s.poster_path, NULL,
                NULL, NULL, NULL, NULL, 1, 0
            FROM show s
            JOIN favorite f ON f.content_id = s.id
                           AND f.content_type = 'tv'
                           AND f.user_id = :uid

            UNION ALL

            SELECT
                'favorite_collection', c.id, c.name, c.poster_path, NULL,
                NULL, NULL, NULL, NULL, 1, 0
            FROM collection c
            JOIN favorite f ON f.content_id = c.id
                           AND f.content_type = 'collection'
                           AND f.user_id = :uid

            UNION ALL

            SELECT
                'friend', NULL, NULL, NULL, NULL,
                u.id, u.username, u.display_name, fr.id, 1, 0
            FROM friendship fr
            JOIN "user" u ON u.id = fr.addressee_id
            WHERE fr.requester_id = :uid AND fr.status = 'accepted'

            UNION ALL

            SELECT
                'friend', NULL, NULL, NULL, NULL,
                u.id, u.username, u.display_name, fr.id, 1, 0
            FROM friendship fr
            JOIN "user" u ON u.id = fr.requester_id
            WHERE fr.addressee_id = :uid AND fr.status = 'accepted'
        )
        SELECT *
        FROM preview
        WHERE rn <= :lim
           OR section IN ('favorite_movie', 'favorite_show', 'favorite_collection', 'friend')
    """)

    rows = db.execute(sql, {"uid": user_id, "lim": preview_limit}).fetchall()

    watchlist_movies, watchlist_shows = [], []
    watched_movies, watched_shows = [], []
    favorite_movies, favorite_shows, favorite_collections = [], [], []
    friends = []
    wl_movie_total = wl_show_total = 0
    w_movie_total = w_show_total = 0

    for r in rows:
        if r.section == "watchlist_movie":
            wl_movie_total = r.section_total
            watchlist_movies.append({"id": r.content_id, "title": r.display_name, "poster_path": r.poster_path, "added_at": r.ts})
        elif r.section == "watchlist_show":
            wl_show_total = r.section_total
            watchlist_shows.append({"id": r.content_id, "name": r.display_name, "poster_path": r.poster_path, "added_at": r.ts})
        elif r.section == "watched_movie":
            w_movie_total = r.section_total
            watched_movies.append({"id": r.content_id, "title": r.display_name, "poster_path": r.poster_path, "watched_at": r.ts})
        elif r.section == "watched_show":
            w_show_total = r.section_total
            watched_shows.append({"id": r.content_id, "name": r.display_name, "poster_path": r.poster_path, "watched_at": r.ts})
        elif r.section == "favorite_movie":
            favorite_movies.append({"id": r.content_id, "title": r.display_name, "poster_path": r.poster_path})
        elif r.section == "favorite_show":
            favorite_shows.append({"id": r.content_id, "name": r.display_name, "poster_path": r.poster_path})
        elif r.section == "favorite_collection":
            favorite_collections.append({"id": r.content_id, "name": r.display_name, "poster_path": r.poster_path})
        elif r.section == "friend":
            friends.append({"friendship_id": r.friendship_id, "friend": {"id": r.friend_id, "username": r.friend_username, "display_name": r.friend_display_name}})

    return {
        "watchlist": {
            "movies": watchlist_movies,
            "shows": watchlist_shows,
            "total_movies": wl_movie_total,
            "total_shows": wl_show_total,
        },
        "watched": {
            "movies": watched_movies,
            "shows": watched_shows,
            "total_movies": w_movie_total,
            "total_shows": w_show_total,
        },
        "favorites": {
            "movies": favorite_movies,
            "shows": favorite_shows,
            "collections": favorite_collections,
        },
        "friends": friends,
    }


def get_profile_watchlist_preview(db: Session, user_id: str, limit: int = 5) -> dict:
    """
    Return a preview of a user's watchlist with limited items and total counts.
    Returns lightweight objects (id, title/name, poster_path, added_at) only.
    """
    movie_q = (
        db.query(
            literal("movie").label("type"),
            Movie.id,
            Movie.title.label("display_name"),
            Movie.poster_path,
            Watchlist.added_at,
            func.count(Movie.id).over().label("total"),
        )
        .join(Watchlist, and_(
            Watchlist.content_id == Movie.id,
            Watchlist.content_type == "movie",
            Watchlist.user_id == user_id,
        ))
        .order_by(Watchlist.added_at.desc())
        .limit(limit)
    )
    show_q = (
        db.query(
            literal("tv").label("type"),
            Show.id,
            Show.name.label("display_name"),
            Show.poster_path,
            Watchlist.added_at,
            func.count(Show.id).over().label("total"),
        )
        .join(Watchlist, and_(
            Watchlist.content_id == Show.id,
            Watchlist.content_type == "tv",
            Watchlist.user_id == user_id,
        ))
        .order_by(Watchlist.added_at.desc())
        .limit(limit)
    )
    movie_rows = movie_q.all()
    show_rows = show_q.all()
    return {
        "movies": [{"id": r.id, "title": r.display_name, "poster_path": r.poster_path, "added_at": r.added_at} for r in movie_rows],
        "shows": [{"id": r.id, "name": r.display_name, "poster_path": r.poster_path, "added_at": r.added_at} for r in show_rows],
        "total_movies": movie_rows[0].total if movie_rows else 0,
        "total_shows": show_rows[0].total if show_rows else 0,
    }


def get_profile_watched(db: Session, user_id: str) -> dict:
    """
    Return a user's watched list sorted by most recently watched.
    Returns lightweight objects (id, title/name, poster_path, watched_at) only.
    """
    movies = (
        db.query(Movie.id, Movie.title, Movie.poster_path, Watched.watched_at)
        .join(
            Watched,
            and_(
                Watched.content_id == Movie.id,
                Watched.content_type == "movie",
                Watched.user_id == user_id,
            ),
        )
        .order_by(Watched.watched_at.desc())
        .all()
    )
    shows = (
        db.query(Show.id, Show.name, Show.poster_path, Watched.watched_at)
        .join(
            Watched,
            and_(
                Watched.content_id == Show.id,
                Watched.content_type == "tv",
                Watched.user_id == user_id,
            ),
        )
        .order_by(Watched.watched_at.desc())
        .all()
    )
    return {
        "movies": [
            {
                "id": r.id,
                "title": r.title,
                "poster_path": r.poster_path,
                "watched_at": r.watched_at,
            }
            for r in movies
        ],
        "shows": [
            {
                "id": r.id,
                "name": r.name,
                "poster_path": r.poster_path,
                "watched_at": r.watched_at,
            }
            for r in shows
        ],
    }


def get_profile_watched_preview(db: Session, user_id: str, limit: int = 5) -> dict:
    """
    Return a preview of a user's watched list with limited items and total counts.
    Returns lightweight objects (id, title/name, poster_path, watched_at) only.
    """
    movie_q = (
        db.query(
            literal("movie").label("type"),
            Movie.id,
            Movie.title.label("display_name"),
            Movie.poster_path,
            Watched.watched_at,
            func.count(Movie.id).over().label("total"),
        )
        .join(Watched, and_(
            Watched.content_id == Movie.id,
            Watched.content_type == "movie",
            Watched.user_id == user_id,
        ))
        .order_by(Watched.watched_at.desc())
        .limit(limit)
    )
    show_q = (
        db.query(
            literal("tv").label("type"),
            Show.id,
            Show.name.label("display_name"),
            Show.poster_path,
            Watched.watched_at,
            func.count(Show.id).over().label("total"),
        )
        .join(Watched, and_(
            Watched.content_id == Show.id,
            Watched.content_type == "tv",
            Watched.user_id == user_id,
        ))
        .order_by(Watched.watched_at.desc())
        .limit(limit)
    )
    movie_rows = movie_q.all()
    show_rows = show_q.all()
    return {
        "movies": [{"id": r.id, "title": r.display_name, "poster_path": r.poster_path, "watched_at": r.watched_at} for r in movie_rows],
        "shows": [{"id": r.id, "name": r.display_name, "poster_path": r.poster_path, "watched_at": r.watched_at} for r in show_rows],
        "total_movies": movie_rows[0].total if movie_rows else 0,
        "total_shows": show_rows[0].total if show_rows else 0,
    }


def search_users_by_username(
    db: Session, query: str, current_user_id: str, limit: int = 10
):
    """
    Search for someone to add as a friend. Not a way to list users.

    - `%`, `_` and `\\` in the query match literally (escaped, ESCAPE '\\').
    - A 2-character query matches the start of a name; 3 or more match anywhere.
    - Strangers are matched on username only; display name (often a real name)
      is matched only for the searcher's accepted friends.
    - Private profiles are returned only to accepted friends, to users with a
      pending request in either direction, and for an exact username (so
      someone who was told the handle can send a request).
    - Order: exact username, then prefix matches, then the rest, alphabetical
      within each group; the limit applies after ordering.
    - Excludes the searcher, blocked users either way and users with no username.
    """
    query = query.strip()
    if len(query) < 2:
        return []
    blocked_subquery = db.query(Block.blocked_id).filter(Block.blocker_id == current_user_id)
    blocker_subquery = db.query(Block.blocker_id).filter(Block.blocked_id == current_user_id)

    accepted = Friendship.status == "accepted"
    friend_ids = db.query(Friendship.addressee_id).filter(
        Friendship.requester_id == current_user_id, accepted
    ).union(
        db.query(Friendship.requester_id).filter(
            Friendship.addressee_id == current_user_id, accepted
        )
    )
    pending_ids = db.query(Friendship.addressee_id).filter(
        Friendship.requester_id == current_user_id, Friendship.status == "pending"
    ).union(
        db.query(Friendship.requester_id).filter(
            Friendship.addressee_id == current_user_id, Friendship.status == "pending"
        )
    )

    escaped = (
        query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    prefix_pattern = f"{escaped}%"
    pattern = prefix_pattern if len(query) == 2 else f"%{escaped}%"

    name_match = or_(
        User.username.ilike(pattern, escape="\\"),
        and_(
            User.id.in_(friend_ids),
            User.display_name.ilike(pattern, escape="\\"),
        ),
    )
    rank = case(
        (func.lower(User.username) == query.lower(), 0),
        (User.username.ilike(prefix_pattern, escape="\\"), 1),
        else_=2,
    )
    return (
        db.query(User)
        .filter(
            name_match,
            or_(
                User.profile_visibility != "private",
                User.id.in_(friend_ids),
                User.id.in_(pending_ids),
                # Someone who knows the exact handle can still add them.
                func.lower(User.username) == query.lower(),
            ),
            User.id != current_user_id,
            User.username.isnot(None),
            User.id.notin_(blocked_subquery),
            User.id.notin_(blocker_subquery),
        )
        .order_by(rank, func.lower(User.username), User.username)
        .limit(limit)
        .all()
    )
