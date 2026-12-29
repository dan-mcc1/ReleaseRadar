"""
Read-only report: does the shadow sync engine agree with the old nightly jobs?
Run it after the engine has been live for about a week, before switching any
old job over to it.

    python -m scripts.sync_shadow_report [--days 7] [--examples 5]

Uses DATABASE_URL. To check production, set it for this one command; an
environment variable wins over backend/.env:

    $env:DATABASE_URL = "<prod connection string>"; python -m scripts.sync_shadow_report

Runs in a read-only transaction and changes nothing. Needs Postgres (it reads
durable-queue's jobs table).

It checks three things:

1. Health: titles synced per tier, overdue titles, refresh jobs that died,
   and the events recorded per type.
2. Changes over the last --days, against what the old jobs recorded:
   - trailers: the video rows the trailer job saved (first_seen_at) vs the
     engine's trailer_added events;
   - streaming: the alerts the streaming job queued (send_streaming_alerts
     jobs, kept 7 days) vs the engine's providers_changed events.
   Changes from the last day are "pending", not missed: the two run at
   different times, so one may not have seen them yet.
3. State today, for tier-A titles the engine refreshed in the last day: show
   and movie status, movie release dates (unless long past), US subscription
   services, and episode air dates in the seasons the engine fetched, vs the
   app's tables. The engine saves the statuses and dates itself, so one that
   differs means a save went wrong.

The old jobs only record streaming changes for titles someone opted in to
alerts on, so an engine event with no old alert is listed, not counted
against it. Exit code 1 when a check falls below AGREE_TARGET (98%); a check
with nothing to compare yet says NO DATA.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from sqlalchemy import create_engine, text  # noqa: E402

from app.services.provider_utils import canonical_provider_id  # noqa: E402
from app.services.sync_service import date_is_settled  # noqa: E402

AGREE_TARGET = 0.98
PENDING = timedelta(days=1)
# How far apart the two may record the same change and still match.
MATCH_WINDOW = timedelta(hours=36)


# ── Matching (pure, so it can be tested without a database) ──


def compare_trailers(old: list[dict], new: list[dict], baselines: dict, now: datetime) -> dict:
    """old: {kind, id, key, at} video rows the trailer job saved; new: {kind,
    id, key, at} keys from trailer_added events. A trailer the old job saved
    before the engine's first refresh of that title is the engine's
    baseline, so it isn't expected as an event."""
    new_keys = {(n["kind"], n["id"], n["key"]) for n in new}
    old_keys = set()
    out = {"matched": [], "missed": [], "pending": [], "engine_only": []}
    for o in old:
        base = baselines.get((o["kind"], o["id"]))
        if base is not None and o["at"] <= base:
            continue
        key = (o["kind"], o["id"], o["key"])
        old_keys.add(key)
        if key in new_keys:
            out["matched"].append(o)
        elif now - o["at"] < PENDING:
            out["pending"].append(o)
        else:
            out["missed"].append(o)
    for n in new:
        key = (n["kind"], n["id"], n["key"])
        if key not in old_keys and now - n["at"] >= PENDING:
            out["engine_only"].append(n)
    return out


def compare_streaming(old: list[dict], new: list[dict], now: datetime) -> dict:
    """old: {kind, id, added, removed, at} per title from queued alerts (one
    per title per run, however many users); new: the same from
    providers_changed events. Matched when the engine recorded the same
    services added and removed within MATCH_WINDOW."""
    by_title = defaultdict(list)
    for n in new:
        by_title[(n["kind"], n["id"])].append(n)
    out = {"matched": [], "differs": [], "missed": [], "pending": []}
    for o in old:
        candidates = [n for n in by_title.get((o["kind"], o["id"]), [])
                      if abs(n["at"] - o["at"]) <= MATCH_WINDOW]
        same = [n for n in candidates
                if set(n["added"]) == set(o["added"]) and set(n["removed"]) == set(o["removed"])]
        if same:
            out["matched"].append(o)
        elif candidates:
            out["differs"].append({**o, "engine": candidates[0]})
        elif now - o["at"] < PENDING:
            out["pending"].append(o)
        else:
            out["missed"].append(o)
    return out


def compare_state(facts: dict, old: dict, today: date | None = None) -> list[str]:
    """Where the engine's facts and the old tables disagree for one title:
    a list of short descriptions, empty when they agree. old holds status,
    providers (canonical ids) and, for shows, episodes ({"s:e": date}) or, for
    movies, release_date."""
    diffs = []
    if (facts.get("status") or None) != (old.get("status") or None):
        diffs.append(f"status {old.get('status')!r} vs engine {facts.get('status')!r}")
    engine_p = {int(k) for k in (facts.get("providers") or {})}
    if engine_p != old["providers"]:
        diffs.append(f"services old-only {sorted(old['providers'] - engine_p)}, "
                     f"engine-only {sorted(engine_p - old['providers'])}")
    if "release_date" in old and old["release_date"] != facts.get("release_date"):
        stored = date.fromisoformat(old["release_date"]) if old["release_date"] else None
        if not date_is_settled(stored, today or datetime.now(timezone.utc).date()):
            diffs.append(f"release date {old['release_date']!r} vs engine {facts.get('release_date')!r}")
    if "episodes" in old:
        fetched = {str(s) for s in facts.get("fetched_seasons") or []}
        engine_e = {k: v for k, v in (facts.get("episodes") or {}).items()
                    if v and k.split(":")[0] in fetched}
        old_e = {k: v for k, v in old["episodes"].items() if v and k.split(":")[0] in fetched}
        missing = sorted(set(engine_e) - set(old_e))
        extra = sorted(set(old_e) - set(engine_e))
        moved = sorted(k for k in set(engine_e) & set(old_e) if engine_e[k] != old_e[k])
        if missing:
            diffs.append(f"episodes the old tables lack {missing[:5]}")
        if extra:
            diffs.append(f"episodes only in the old tables {extra[:5]}")
        if moved:
            diffs.append(f"air dates differ {[(k, old_e[k], engine_e[k]) for k in moved[:5]]}")
    return diffs


def rate(agree: int, total: int) -> str:
    return f"{agree}/{total} ({agree / total:.0%})" if total else "0/0"


# ── Reading the database ──


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_baselines(conn) -> dict:
    """When the engine first refreshed each title, as far as the jobs table
    remembers (7 days). A synced title with no job left was first refreshed
    before that, which is before any window this report reads."""
    rows = conn.execute(text("""
        SELECT args->>'kind', (args->>'tmdb_id')::int, min(finished_at)
        FROM jobs WHERE task = 'refresh_title' AND status = 'succeeded'
        GROUP BY 1, 2
    """)).all()
    return {(k, i): _aware(at) for k, i, at in rows}


def read_trailers(conn, since) -> tuple[list[dict], list[dict]]:
    old = [
        {"kind": k, "id": i, "key": key, "at": _aware(at)}
        for k, i, key, at in conn.execute(text("""
            SELECT 'tv', v.show_id, v.video_key, v.first_seen_at FROM show_video v
            WHERE v.first_seen_at >= :since
              AND EXISTS (SELECT 1 FROM title_sync s WHERE s.kind = 'tv'
                          AND s.tmdb_id = v.show_id AND s.facts IS NOT NULL)
              AND (v.show_id IN (SELECT content_id FROM watchlist WHERE content_type = 'tv')
                   OR v.show_id IN (SELECT content_id FROM currently_watching WHERE content_type = 'tv'))
            UNION ALL
            SELECT 'movie', v.movie_id, v.video_key, v.first_seen_at FROM movie_video v
            WHERE v.first_seen_at >= :since
              AND EXISTS (SELECT 1 FROM title_sync s WHERE s.kind = 'movie'
                          AND s.tmdb_id = v.movie_id AND s.facts IS NOT NULL)
              AND (v.movie_id IN (SELECT content_id FROM watchlist WHERE content_type = 'movie')
                   OR v.movie_id IN (SELECT content_id FROM currently_watching WHERE content_type = 'movie'))
        """), {"since": since}).all()
    ]
    new = []
    for k, i, payload, at in conn.execute(text("""
        SELECT kind, tmdb_id, payload, created_at FROM title_event
        WHERE type = 'trailer_added' AND created_at >= :since
    """), {"since": since}).all():
        for v in payload.get("videos") or []:
            new.append({"kind": k, "id": i, "key": v["key"], "at": _aware(at)})
    return old, new


def read_streaming(conn, since) -> tuple[list[dict], list[dict]]:
    seen = set()
    old = []
    for args, at in conn.execute(text("""
        SELECT args, created_at FROM jobs
        WHERE task = 'send_streaming_alerts' AND created_at >= :since
    """), {"since": since}).all():
        for a in args.get("alerts") or []:
            key = (a["content_type"], a["content_id"], (_aware(at)).date())
            if key in seen:
                continue  # one per title per run, however many users
            seen.add(key)
            old.append({"kind": a["content_type"], "id": a["content_id"],
                        "title": a.get("title"), "added": a.get("added") or [],
                        "removed": a.get("removed") or [], "at": _aware(at)})
    new = [
        {"kind": k, "id": i, "added": [p["name"] for p in payload.get("added") or []],
         "removed": [p["name"] for p in payload.get("removed") or []], "at": _aware(at)}
        for k, i, payload, at in conn.execute(text("""
            SELECT kind, tmdb_id, payload, created_at FROM title_event
            WHERE type = 'providers_changed' AND created_at >= :since
        """), {"since": since}).all()
    ]
    return old, new


def read_state(conn, synced_since) -> list[tuple[str, int, str, dict, dict]]:
    """(kind, id, name, engine facts, old tables' view) for tier-A titles
    the engine refreshed since synced_since and the old tables know."""
    titles = conn.execute(text("""
        SELECT kind, tmdb_id, facts FROM title_sync
        WHERE tier = 1 AND facts IS NOT NULL AND synced_at >= :since
    """), {"since": synced_since}).all()
    show_ids = [i for k, i, _ in titles if k == "tv"]
    movie_ids = [i for k, i, _ in titles if k == "movie"]

    def rows(sql, ids):
        return conn.execute(text(sql), {"ids": ids}).all() if ids else []

    shows = {i: (name, status) for i, name, status in
             rows("SELECT id, name, status FROM show WHERE id = ANY(:ids)", show_ids)}
    movies = {i: (title, status, released) for i, title, status, released in
              rows("SELECT id, title, status, release_date FROM movie WHERE id = ANY(:ids)", movie_ids)}
    providers = defaultdict(set)
    for i, pid in rows("SELECT show_id, provider_id FROM show_provider "
                       "WHERE flatrate AND show_id = ANY(:ids)", show_ids):
        providers[("tv", i)].add(canonical_provider_id(pid))
    for i, pid in rows("SELECT movie_id, provider_id FROM movie_provider "
                       "WHERE flatrate AND movie_id = ANY(:ids)", movie_ids):
        providers[("movie", i)].add(canonical_provider_id(pid))
    episodes = defaultdict(dict)
    for i, s, e, air in rows("SELECT show_id, season_number, episode_number, air_date "
                             "FROM episode WHERE show_id = ANY(:ids)", show_ids):
        episodes[i][f"{s}:{e}"] = air.isoformat() if air else None

    out = []
    for kind, i, facts in titles:
        known = shows.get(i) if kind == "tv" else movies.get(i)
        if known is None:
            continue  # the old jobs don't have it cached; nothing to compare
        name, status = known[:2]
        old = {"status": status, "providers": providers.get((kind, i), set())}
        if kind == "tv":
            old["episodes"] = episodes.get(i, {})
        else:
            old["release_date"] = known[2].isoformat() if known[2] else None
        out.append((kind, i, name, facts, old))
    return out


# ── Report ──


def _check(label: str, agree: int, total: int, failures: list, empty: list) -> None:
    if not total:
        empty.append(label)
        print(f"  NO DATA {label}")
        return
    ok = agree / total >= AGREE_TARGET
    if not ok:
        failures.append(label)
    print(f"  {'OK     ' if ok else 'REVIEW '} {label}: {rate(agree, total)} agree")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=7, help="window for the change checks")
    parser.add_argument("--examples", type=int, default=5, help="mismatches to list per check")
    args = parser.parse_args(argv)

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=args.days)
    n = args.examples
    failures: list[str] = []
    empty: list[str] = []

    engine = create_engine(url)
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        print(f"Shadow sync report for {engine.url.host or '?'}, last {args.days} days\n")

        print("Health")
        for tier, total, synced, overdue in conn.execute(text("""
            SELECT tier, count(*), count(facts),
                   count(*) FILTER (WHERE next_refresh_at < now() - interval '2 hours')
            FROM title_sync GROUP BY tier ORDER BY tier
        """)).all():
            print(f"  tier {'AB'[tier - 1]}: {total} titles, {synced} synced, {overdue} overdue")
        jobs = dict(conn.execute(text("""
            SELECT status, count(*) FROM jobs
            WHERE task = 'refresh_title' AND created_at >= :since GROUP BY status
        """), {"since": since}).all())
        print(f"  refresh jobs: {jobs or 'none'}")
        for err, count in conn.execute(text("""
            SELECT left(last_error, 120), count(*) FROM jobs
            WHERE task = 'refresh_title' AND status = 'dead' AND created_at >= :since
            GROUP BY 1 ORDER BY 2 DESC LIMIT 3
        """), {"since": since}).all():
            print(f"    dead x{count}: {err}")
        cursor = conn.execute(text("SELECT next_date FROM sync_cursor")).scalar()
        print(f"  change feed: next day to read {cursor or 'never read'}")
        events = conn.execute(text("""
            SELECT type, count(*) FROM title_event WHERE created_at >= :since
            GROUP BY type ORDER BY 2 DESC
        """), {"since": since}).all()
        print("  events: " + (", ".join(f"{t} {c}" for t, c in events) or "none"))

        baselines = read_baselines(conn)

        print("\nChanges")
        old, new = read_trailers(conn, since)
        t = compare_trailers(old, new, baselines, now)
        judged = len(t["matched"]) + len(t["missed"])
        _check("trailers the old job saved, seen by the engine", len(t["matched"]), judged, failures, empty)
        print(f"    pending (last day): {len(t['pending'])}; "
              f"engine-only (old job never saved): {len(t['engine_only'])}")
        for o in t["missed"][:n]:
            print(f"    missed: {o['kind']} {o['id']} trailer {o['key']} (old job {o['at']:%Y-%m-%d %H:%M})")
        for e in t["engine_only"][:n]:
            print(f"    engine-only: {e['kind']} {e['id']} trailer {e['key']} ({e['at']:%Y-%m-%d %H:%M})")

        old, new = read_streaming(conn, since)
        s = compare_streaming(old, new, now)
        judged = len(s["matched"]) + len(s["differs"]) + len(s["missed"])
        _check("streaming alerts the old job queued, seen by the engine",
               len(s["matched"]), judged, failures, empty)
        print(f"    pending (last day): {len(s['pending'])}; engine events in the window: {len(new)} "
              "(old alerts only exist for opted-in users)")
        for o in s["missed"][:n]:
            print(f"    missed: {o['kind']} {o['id']} {o['title']}: +{o['added']} -{o['removed']}")
        for o in s["differs"][:n]:
            e = o["engine"]
            print(f"    differs: {o['kind']} {o['id']} {o['title']}: old +{o['added']} -{o['removed']}, "
                  f"engine +{e['added']} -{e['removed']}")

        print("\nState (tier A, refreshed by the engine in the last day)")
        titles = read_state(conn, now - PENDING)
        diffs = [(kind, i, name, compare_state(facts, old)) for kind, i, name, facts, old in titles]
        bad = [d for d in diffs if d[3]]
        _check("titles where the engine and the old tables agree",
               len(diffs) - len(bad), len(diffs), failures, empty)
        for kind, i, name, problems in bad[:n]:
            print(f"    {kind} {i} {name}: " + "; ".join(problems))
        if bad:
            print("    (a title the old job refreshed at a different time can differ for a day)")

    if failures:
        print("\nReview before switching over: " + ", ".join(failures))
    elif empty:
        print("\nNot enough data yet for: " + ", ".join(empty) + ". Run it again later.")
    else:
        print("\nEvery check agrees. Ready to switch over.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
