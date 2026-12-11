"""
Read-only report on a database's tables, indexes and slowest queries, to
decide what to optimize.

    python -m scripts.db_report

Uses DATABASE_URL. To check production, set it for this one command; an
environment variable wins over backend/.env:

    $env:DATABASE_URL = "<prod connection string>"; python -m scripts.db_report

Runs in a read-only transaction and changes nothing. Postgres's usage
counters (scans per table and index, query timings) count from the last
statistics reset, and on Neon a compute that scaled to zero may have started
fresh, so the report prints how long they've been counting. Query timings
need the pg_stat_statements extension; the report says if it's missing.
"""
from __future__ import annotations

import os
import sys

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from sqlalchemy import create_engine, text  # noqa: E402

TABLES = """
SELECT s.relname, greatest(c.reltuples, 0)::bigint AS rows,
       pg_size_pretty(pg_total_relation_size(relid)) AS total,
       pg_size_pretty(pg_indexes_size(relid)) AS indexes,
       seq_scan, coalesce(idx_scan, 0), seq_tup_read,
       n_tup_ins + n_tup_upd + n_tup_del AS writes
FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid
ORDER BY pg_total_relation_size(relid) DESC
LIMIT :limit
"""

# Tables read by sequential scan a lot, relative to their size: a missing index.
SEQ_HEAVY = """
SELECT s.relname, greatest(c.reltuples, 0)::bigint, seq_scan, seq_tup_read,
       seq_tup_read / greatest(seq_scan, 1) AS rows_per_scan, coalesce(idx_scan, 0)
FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid
WHERE c.reltuples > 1000 AND seq_scan > 0
ORDER BY seq_tup_read DESC
LIMIT :limit
"""

# Indexes never scanned since the counters started; not unique ones (they
# enforce a constraint) and not primary keys.
UNUSED = """
SELECT s.relname, s.indexrelname, pg_size_pretty(pg_relation_size(s.indexrelid)), s.idx_scan
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
WHERE NOT i.indisunique AND NOT i.indisprimary AND s.idx_scan = 0
ORDER BY pg_relation_size(s.indexrelid) DESC
"""

# An index whose columns are the leading columns of another index on the
# same table (or the same columns as a unique one): the other serves its
# queries too.
REDUNDANT = """
SELECT DISTINCT ON (pg_relation_size(ia.indexrelid), ia.indexrelid)
       t.relname, a.relname AS redundant, b.relname AS covered_by,
       pg_size_pretty(pg_relation_size(ia.indexrelid))
FROM pg_index ia
JOIN pg_index ib ON ib.indrelid = ia.indrelid AND ib.indexrelid <> ia.indexrelid
JOIN pg_class a ON a.oid = ia.indexrelid
JOIN pg_class b ON b.oid = ib.indexrelid
JOIN pg_class t ON t.oid = ia.indrelid
JOIN pg_namespace n ON n.oid = t.relnamespace AND n.nspname = 'public'
WHERE NOT ia.indisprimary AND NOT ia.indisunique
  AND ia.indexprs IS NULL AND ib.indexprs IS NULL
  AND ia.indpred IS NULL AND ib.indpred IS NULL
  -- Covering indexes (INCLUDE columns) are built for index-only scans.
  AND ia.indnatts = ia.indnkeyatts AND ib.indnatts = ib.indnkeyatts
  -- indkey is the column numbers as text, "2 3": a prefix means more columns
  -- after the same ones; the same columns count when the other is unique (or
  -- for two plain twins, list only one).
  AND (ib.indkey::text LIKE ia.indkey::text || ' %'
       OR (ib.indkey::text = ia.indkey::text AND (ib.indisunique OR ib.indexrelid < ia.indexrelid)))
ORDER BY pg_relation_size(ia.indexrelid) DESC, ia.indexrelid, ib.indisunique DESC
"""

# Foreign-key columns with no index leading on them: deleting (or changing)
# a parent row scans the whole child table for each row.
FK_NO_INDEX = """
SELECT c.conrelid::regclass AS child, a.attname, c.confrelid::regclass AS parent,
       c.confdeltype, greatest(t.reltuples, 0)::bigint AS rows
FROM pg_constraint c
JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
JOIN pg_class t ON t.oid = c.conrelid
WHERE c.contype = 'f' AND array_length(c.conkey, 1) = 1
  AND NOT EXISTS (
    SELECT 1 FROM pg_index i WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1])
ORDER BY t.reltuples DESC
"""

STATEMENTS = """
SELECT calls, round(total_exec_time::numeric, 0) AS total_ms,
       round(mean_exec_time::numeric, 2) AS mean_ms, rows,
       left(regexp_replace(query, '\\s+', ' ', 'g'), 220) AS query
FROM pg_stat_statements
WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER BY total_exec_time DESC
LIMIT :limit
"""

DELETE_ACTIONS = {"a": "no action", "r": "restrict", "c": "cascade", "n": "set null", "d": "set default"}


def _table(rows, headers):
    rows = [[("" if v is None else str(v)) for v in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)]
    print("  " + "  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    for r in rows:
        print("  " + "  ".join(v.ljust(w) for v, w in zip(r, widths)))
    if not rows:
        print("  (none)")


def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set.")
        return 2
    limit = 25
    engine = create_engine(url)
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        size, started, reset = conn.execute(text("""
            SELECT pg_size_pretty(pg_database_size(current_database())), pg_postmaster_start_time(),
                   (SELECT stats_reset FROM pg_stat_database WHERE datname = current_database())
        """)).one()
        print(f"Database {engine.url.host or '?'}: {size}")
        print(f"Counting since: server start {started:%Y-%m-%d %H:%M} UTC"
              + (f", stats reset {reset:%Y-%m-%d %H:%M} UTC" if reset else ""))
        now = conn.execute(text("SELECT now()")).scalar()
        counting = now - max(started, reset or started)
        fresh = counting.total_seconds() < 6 * 3600
        if fresh:
            print(f"WARNING: the usage counters (scans, query timings) cover only the last "
                  f"{int(counting.total_seconds() // 60)} minutes: on Neon they start again each time "
                  "the compute wakes from scale-to-zero. Ignore 'never used' below; sizes, "
                  "row estimates, duplicate indexes and foreign keys are still right.")

        print("\nLargest tables")
        _table(conn.execute(text(TABLES), {"limit": limit}).all(),
               ["table", "rows", "total", "indexes", "seq scans", "index scans", "rows seq-read", "writes"])

        print("\nTables read most by sequential scan (over 1,000 rows)")
        _table(conn.execute(text(SEQ_HEAVY), {"limit": 15}).all(),
               ["table", "rows", "seq scans", "rows seq-read", "rows/scan", "index scans"])

        print("\nIndexes never used (not unique, not primary key)"
              + (" -- counters too new to mean anything" if fresh else ""))
        _table(conn.execute(text(UNUSED)).all(), ["table", "index", "size", "scans"])

        print("\nIndexes another index already covers")
        _table(conn.execute(text(REDUNDANT)).all(), ["table", "redundant", "covered by", "size"])

        print("\nForeign keys with no index on the referencing column")
        rows = [(child, col, parent, DELETE_ACTIONS.get(action, action), n)
                for child, col, parent, action, n in conn.execute(text(FK_NO_INDEX)).all()]
        _table(rows, ["table", "column", "references", "on delete", "rows"])

        print("\nSlowest queries in total (pg_stat_statements)")
        installed = conn.execute(text(
            "SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")).first()
        if not installed:
            print("  pg_stat_statements isn't installed, so there are no query timings.")
            print("  To turn it on (a one-time change, not done by this script):")
            print("    CREATE EXTENSION pg_stat_statements;")
        else:
            _table(conn.execute(text(STATEMENTS), {"limit": limit}).all(),
                   ["calls", "total ms", "mean ms", "rows", "query"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
