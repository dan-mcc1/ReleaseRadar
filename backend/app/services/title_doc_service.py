"""Stored title pages (title_doc): the show, movie, season, episode and
person pages read TMDb's data from the database instead of calling TMDb on
each visit.

A page load reads the stored doc. One older than fresh_for(kind) (6 days,
hours for shows, seasons and episodes) is still served, and a
refresh_title_doc job fetches a new copy in the background; one older than
SERVE_STALE_FOR, or a title with no doc yet, is fetched from TMDb then and
there, and stored.

Docs are slimmed when written, to what the pages read. Shows and movies
(ShowInfo.tsx, MovieInfo.tsx): every image list goes (the logo is picked
first), crew keeps only directors, videos only YouTube, providers and
certifications only the US, and recommendations only the fields a card
shows. Seasons (SeasonInfo.tsx, SeasonInfoPage.tsx): episodes lose their
crew and guest stars. Episodes (EpisodeInfo.tsx): credits keep the fields a
card shows. People (PersonInfo.tsx): credits keep the fields the page
reads, sorted by popularity. Add a field here before a page starts reading
it.

A doc's kind is "tv", "movie" or "person", keyed by that TMDb id, or
"season:<n>" / "episode:<s>:<e>", keyed by the show's id.
"""

import copy
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from durable_queue.sqlalchemy import enqueue
from sqlalchemy import case
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.title_doc import TitleDoc
from app.services.provider_utils import normalize_tmdb_watch_providers
from app.services.tmdb_client import get, is_not_found

logger = logging.getLogger(__name__)

# Movies and people. Crawlers open thousands of these a day, and movies people
# track are refreshed by the title sync, so views needn't refresh them daily.
# Under SERVE_STALE_FOR, so a page in regular use is refreshed in the
# background and never keeps a visitor waiting on TMDb.
FRESH_FOR = timedelta(days=6)
# Airing shows change within a day: the next episode, and new episodes'
# names, dates and stills. Their docs are refreshed sooner.
_FRESH_FOR_KIND = {
    "tv": timedelta(hours=6),
    "season": timedelta(hours=3),
    "episode": timedelta(hours=3),
}
# Older than this, a view fetches the title again before answering.
SERVE_STALE_FOR = timedelta(days=7)
# last_viewed_at is written at most this often per title.
VIEW_TOUCH_EVERY = timedelta(days=1)
# Docs nobody has viewed for this long are deleted by the nightly prune.
KEEP_UNVIEWED_FOR = timedelta(days=90)

APPEND = {
    "tv": "watch/providers,credits,external_ids,recommendations,images,videos,content_ratings",
    "movie": "watch/providers,credits,external_ids,recommendations,images,videos,release_dates",
}
_PATH = {"tv": "/tv/{}", "movie": "/movie/{}"}
PERSON_APPEND = "external_ids,movie_credits,tv_credits"
EPISODE_APPEND = "credits,videos,external_ids"

_CAST_FIELDS = ("id", "name", "character", "profile_path", "order")
_REC_FIELDS = (
    "id", "media_type", "name", "title", "poster_path", "backdrop_path",
    "genre_ids", "first_air_date", "release_date", "vote_average",
)
_VIDEO_FIELDS = ("id", "key", "name", "site", "type", "official", "published_at")
_PERSON_CREDIT_FIELDS = (
    "id", "title", "name", "poster_path", "release_date", "first_air_date",
    "first_credit_air_date", "character", "job", "department", "popularity",
    "vote_count", "order", "episode_count", "genre_ids",
)
_EPISODE_PERSON_FIELDS = ("id", "name", "character", "job", "department", "profile_path", "order")


def _pick(d: dict, fields) -> dict:
    return {f: d[f] for f in fields if f in d}


def _us_only(block: dict | None) -> dict:
    """{"results": [...per country]} → just the US entry."""
    results = (block or {}).get("results") or []
    return {"results": [r for r in results if r.get("iso_3166_1") == "US"]}


def _logo(images: dict | None) -> str | None:
    logos = (images or {}).get("logos") or []
    english = [l for l in logos if l.get("iso_639_1") in ("en", None)]
    chosen = (english or logos)[:1]
    return chosen[0].get("file_path") if chosen else None


def slim(payload: dict, db: Session) -> dict:
    """The page's share of a TMDb payload fetched with APPEND. Also
    normalizes the US providers (it reads the Provider table)."""
    doc = dict(payload)

    if not doc.get("logo_path"):
        doc["logo_path"] = _logo(doc.get("images"))
    doc.pop("images", None)

    credits = doc.get("credits") or {}
    doc["credits"] = {
        "cast": [_pick(c, _CAST_FIELDS) for c in credits.get("cast") or []],
        "crew": [
            {"id": c.get("id"), "name": c.get("name"), "job": c.get("job")}
            for c in credits.get("crew") or []
            if c.get("job") == "Director"
        ],
    }

    videos = (doc.get("videos") or {}).get("results") or []
    doc["videos"] = {
        "results": [_pick(v, _VIDEO_FIELDS) for v in videos if v.get("site") == "YouTube"]
    }

    recs = (doc.get("recommendations") or {}).get("results") or []
    doc["recommendations"] = {"results": [_pick(r, _REC_FIELDS) for r in recs]}

    us = ((doc.get("watch/providers") or {}).get("results") or {}).get("US")
    if us:
        normalize_tmdb_watch_providers(us, db=db)
    doc["watch/providers"] = {"results": {"US": us} if us else {}}

    if "content_ratings" in doc:
        doc["content_ratings"] = _us_only(doc["content_ratings"])
    if "release_dates" in doc:
        doc["release_dates"] = _us_only(doc["release_dates"])
    return doc


def slim_season(payload: dict, db: Session) -> dict:
    doc = dict(payload)
    doc["episodes"] = [
        {k: v for k, v in ep.items() if k not in ("crew", "guest_stars")}
        for ep in doc.get("episodes") or []
    ]
    return doc


def slim_episode(payload: dict, db: Session) -> dict:
    doc = dict(payload)
    doc.pop("images", None)  # not requested, and the page shows none
    credits = doc.get("credits") or {}
    doc["credits"] = {
        part: [_pick(c, _EPISODE_PERSON_FIELDS) for c in credits.get(part) or []]
        for part in ("cast", "crew", "guest_stars")
    }
    videos = (doc.get("videos") or {}).get("results") or []
    doc["videos"] = {
        "results": [_pick(v, _VIDEO_FIELDS) for v in videos if v.get("site") == "YouTube"]
    }
    return doc


def slim_person(payload: dict, db: Session) -> dict:
    doc = dict(payload)
    doc.pop("images", None)
    for credits_key in ("movie_credits", "tv_credits"):
        credits = doc.get(credits_key)
        if not isinstance(credits, dict):
            continue
        doc[credits_key] = {
            part: sorted(
                (_pick(c, _PERSON_CREDIT_FIELDS) for c in credits.get(part) or []),
                key=lambda c: c.get("popularity") or 0,
                reverse=True,
            )
            for part in ("cast", "crew")
        }
    return doc


def season_kind(season_number: int) -> str:
    return f"season:{season_number}"


def episode_kind(season_number: int, episode_number: int) -> str:
    return f"episode:{season_number}:{episode_number}"


def _source(kind: str, tmdb_id: int):
    """(TMDb path, params, slimmer) for a doc kind."""
    head, *nums = kind.split(":")
    if head in _PATH and not nums:
        return _PATH[head].format(tmdb_id), {"append_to_response": APPEND[head]}, slim
    if head == "person" and not nums:
        return f"/person/{tmdb_id}", {"append_to_response": PERSON_APPEND}, slim_person
    if head == "season" and len(nums) == 1:
        return f"/tv/{tmdb_id}/season/{int(nums[0])}", {}, slim_season
    if head == "episode" and len(nums) == 2:
        s, e = (int(n) for n in nums)
        return (f"/tv/{tmdb_id}/season/{s}/episode/{e}",
                {"append_to_response": EPISODE_APPEND}, slim_episode)
    raise ValueError(f"unknown title doc kind {kind!r}")


def _hash(doc: dict) -> str:
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def fetch_and_store(db: Session, kind: str, tmdb_id: int) -> dict:
    """Fetch the title from TMDb (raises httpx.HTTPStatusError on a 404),
    slim it and upsert its doc. Commits."""
    path, params, slimmer = _source(kind, tmdb_id)
    payload = get(path, params=params)
    doc = slimmer(payload, db)
    store_doc(db, kind, tmdb_id, doc)
    db.commit()
    return doc


def store_doc(db: Session, kind: str, tmdb_id: int, doc: dict) -> None:
    """Upsert an already-slimmed doc. Doesn't commit. The sync engine stores
    the docs its combined TMDb call yields through this."""
    doc_hash = _hash(doc)
    now = datetime.now(timezone.utc)
    stmt = pg_insert(TitleDoc).values(
        kind=kind, tmdb_id=tmdb_id, doc=doc, doc_hash=doc_hash,
        fetched_at=now, changed_at=now, last_viewed_at=now,
    )
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=[TitleDoc.kind, TitleDoc.tmdb_id],
            set_={
                # An unchanged doc keeps its stored value, so Postgres reuses
                # it rather than writing the whole document again.
                "doc": case(
                    (TitleDoc.doc_hash == stmt.excluded.doc_hash, TitleDoc.doc),
                    else_=stmt.excluded.doc,
                ),
                "doc_hash": stmt.excluded.doc_hash,
                "fetched_at": stmt.excluded.fetched_at,
                # Unchanged content keeps its old changed_at.
                "changed_at": _changed_at_on_conflict(stmt),
            },
        )
    )


def _changed_at_on_conflict(stmt):
    return case(
        (TitleDoc.doc_hash == stmt.excluded.doc_hash, TitleDoc.changed_at),
        else_=stmt.excluded.changed_at,
    )


def _as_aware(dt: datetime) -> datetime:
    # SQLite (the tests) hands back naive datetimes.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fresh_for(kind: str) -> timedelta:
    """How long a doc of this kind is served without a refresh."""
    return _FRESH_FOR_KIND.get(kind.split(":")[0], FRESH_FOR)


def _queue_refresh(db: Session, row: TitleDoc) -> None:
    """Queue one background refresh for this stale doc. Keyed by the copy's
    fetched_at and today's date, so the many visitors who see it stale queue
    one job a day: if a day's job dies, the next day's view queues another."""
    today = datetime.now(timezone.utc).date().isoformat()
    key = (f"refresh-title-doc:{row.kind}:{row.tmdb_id}:"
           f"{_as_aware(row.fetched_at).isoformat()}:{today}")
    try:
        with db.begin_nested():
            enqueue(db, "refresh_title_doc", {"kind": row.kind, "tmdb_id": row.tmdb_id},
                    idempotency_key=key)
    except Exception:
        # The stale copy is still a good answer; the next view tries again.
        logger.warning("title doc: couldn't queue a refresh for %s %s", row.kind, row.tmdb_id,
                       exc_info=True)


def _fetch_now(db: Session, kind: str, tmdb_id: int) -> dict:
    """fetch_and_store, without holding a pooled connection (and an open
    transaction) through the TMDb call: end the session's transaction first."""
    db.rollback()
    return fetch_and_store(db, kind, tmdb_id)


def get_doc(db: Session, kind: str, tmdb_id: int) -> dict:
    """The page data for a title: the stored doc, or fetched from TMDb when
    there is none. Raises httpx.HTTPStatusError when TMDb has no such title.
    Returns a copy the caller may modify.

    Up to fresh_for(kind) old the doc is served as is; up to SERVE_STALE_FOR it is
    served while a job refreshes it; older (a title nobody viewed for days)
    it is fetched again first, falling back to the old copy if TMDb fails."""
    row = db.get(TitleDoc, (kind, tmdb_id))
    if row is None:
        return _fetch_now(db, kind, tmdb_id)

    now = datetime.now(timezone.utc)
    age = now - _as_aware(row.fetched_at)
    doc = copy.deepcopy(row.doc)
    if age > SERVE_STALE_FOR:
        try:
            return _fetch_now(db, kind, tmdb_id)
        except Exception as exc:
            if is_not_found(exc):
                raise
            logger.warning("title doc: %s %s is %s old and TMDb failed; serving it",
                           kind, tmdb_id, age, exc_info=True)
            db.rollback()
            row = db.get(TitleDoc, (kind, tmdb_id))
            if row is None:
                return doc
    dirty = False
    if age > fresh_for(kind):
        _queue_refresh(db, row)
        dirty = True
    if now - _as_aware(row.last_viewed_at) > VIEW_TOUCH_EVERY:
        row.last_viewed_at = now
        dirty = True
    if dirty:
        db.commit()
    return doc


def refresh(db: Session, kind: str, tmdb_id: int) -> None:
    """Re-fetch a stored doc. A title TMDb no longer has loses its doc."""
    try:
        fetch_and_store(db, kind, tmdb_id)
    except Exception as exc:
        if not is_not_found(exc):
            raise
        db.rollback()
        db.query(TitleDoc).filter_by(kind=kind, tmdb_id=tmdb_id).delete()
        db.commit()
        logger.info("title doc: %s %s is gone from TMDb; deleted", kind, tmdb_id)


def prune_unviewed(db: Session) -> int:
    """Delete docs nobody has viewed for KEEP_UNVIEWED_FOR. They're only a
    cache: a later view fetches the title again."""
    cutoff = datetime.now(timezone.utc) - KEEP_UNVIEWED_FOR
    deleted = db.query(TitleDoc).filter(TitleDoc.last_viewed_at < cutoff).delete(
        synchronize_session=False
    )
    db.commit()
    return deleted
