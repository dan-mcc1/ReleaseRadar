"""The shadow report's matching: engine events vs what the old jobs recorded."""

from datetime import datetime, timedelta, timezone

from scripts.sync_shadow_report import compare_state, compare_streaming, compare_trailers

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def ago(**kw):
    return NOW - timedelta(**kw)


class TestTrailers:
    def test_matched_missed_pending_and_engine_only(self):
        old = [
            {"kind": "movie", "id": 1, "key": "a", "at": ago(days=3)},
            {"kind": "movie", "id": 1, "key": "b", "at": ago(days=3)},
            {"kind": "movie", "id": 1, "key": "c", "at": ago(hours=2)},
        ]
        new = [
            {"kind": "movie", "id": 1, "key": "a", "at": ago(days=3, hours=4)},
            {"kind": "tv", "id": 9, "key": "z", "at": ago(days=2)},
            {"kind": "tv", "id": 9, "key": "y", "at": ago(hours=1)},
        ]
        r = compare_trailers(old, new, {}, NOW)
        assert [o["key"] for o in r["matched"]] == ["a"]
        assert [o["key"] for o in r["missed"]] == ["b"]
        assert [o["key"] for o in r["pending"]] == ["c"]
        assert [e["key"] for e in r["engine_only"]] == ["z"]  # y is still pending

    def test_saved_before_the_engine_knew_the_title_is_its_baseline(self):
        old = [{"kind": "tv", "id": 5, "key": "a", "at": ago(days=5)}]
        r = compare_trailers(old, [], {("tv", 5): ago(days=4)}, NOW)
        assert r == {"matched": [], "missed": [], "pending": [], "engine_only": []}


class TestStreaming:
    def _old(self, **kw):
        return {"kind": "tv", "id": 1, "title": "X", "added": ["Netflix"], "removed": [],
                "at": ago(days=3), **kw}

    def test_same_change_within_the_window_matches(self):
        new = [{"kind": "tv", "id": 1, "added": ["Netflix"], "removed": [], "at": ago(days=2)}]
        assert len(compare_streaming([self._old()], new, NOW)["matched"]) == 1

    def test_different_services_differ(self):
        new = [{"kind": "tv", "id": 1, "added": ["Max"], "removed": [], "at": ago(days=3)}]
        r = compare_streaming([self._old()], new, NOW)
        assert r["differs"][0]["engine"]["added"] == ["Max"]

    def test_too_far_apart_is_missed_and_recent_is_pending(self):
        new = [{"kind": "tv", "id": 1, "added": ["Netflix"], "removed": [], "at": ago(days=6)}]
        r = compare_streaming([self._old(), self._old(id=2, at=ago(hours=3))], new, NOW)
        assert [o["id"] for o in r["missed"]] == [1]
        assert [o["id"] for o in r["pending"]] == [2]


class TestState:
    FACTS = {"status": "Returning Series", "providers": {"8": "Netflix"},
             "fetched_seasons": [2], "episodes": {"2:1": "2026-01-01", "2:2": "2026-01-08", "2:3": None}}

    def test_agreement(self):
        old = {"status": "Returning Series", "providers": {8},
               "episodes": {"1:1": "2020-01-01", "2:1": "2026-01-01", "2:2": "2026-01-08"}}
        assert compare_state(self.FACTS, old) == []

    def test_each_kind_of_difference(self):
        old = {"status": "Ended", "providers": {8, 384},
               "episodes": {"2:1": "2026-01-02", "2:4": "2026-02-01"}}
        diffs = compare_state(self.FACTS, old)
        assert any(d.startswith("status") for d in diffs)
        assert any("old-only [384]" in d for d in diffs)
        assert any("lack ['2:2']" in d for d in diffs)
        assert any("only in the old tables ['2:4']" in d for d in diffs)
        assert any("air dates differ" in d for d in diffs)

    def test_movies_have_no_episodes(self):
        assert compare_state({"status": "Released", "providers": {}},
                             {"status": "Released", "providers": set()}) == []

    def test_movie_dates(self):
        today = NOW.date()
        facts = {"status": "Released", "providers": {}, "release_date": "2026-12-25"}

        def dates(stored):
            old = {"status": "Released", "providers": set(), "release_date": stored}
            return compare_state(facts, old, today)

        assert dates("2026-12-25") == []
        assert dates("2026-12-18") == ["release date '2026-12-18' vs engine '2026-12-25'"]
        assert dates(None) == ["release date None vs engine '2026-12-25'"]
        # The engine leaves a date this old alone, so it isn't a difference.
        assert dates("1997-12-19") == []
