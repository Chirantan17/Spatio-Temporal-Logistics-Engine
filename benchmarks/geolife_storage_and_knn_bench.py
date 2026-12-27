"""
benchmarks/geolife_storage_and_knn_bench.py
Benchmarks real Microsoft Research GeoLife GPS trajectories loaded into
geolife_telemetry_history (weekly range-partitioned) and geolife_live_locations (hot tier).
Saves reproducible JSON artifact to benchmarks/results/geolife_250k_summary.json.
"""
import json
import os
import platform
import statistics
import time
from datetime import datetime, timedelta, timezone

import psycopg2

DB_CONFIG = {
    "host": os.environ.get("PGHOST", "127.0.0.1"),
    "port": int(os.environ.get("PGPORT", "5432")),
    "dbname": os.environ.get("PGDATABASE", "campus_delivery"),
    "user": os.environ.get("PGUSER", "postgres"),
    "password": os.environ.get("PGPASSWORD", "postgres"),
}

OUT_PATH = os.path.join("benchmarks", "results", "geolife_250k_summary.json")


def pct(vals, p):
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


def main():
    conn = psycopg2.connect(**DB_CONFIG)
    conn.autocommit = True

    with conn.cursor() as cur:
        cur.execute("SELECT version(), PostGIS_Version();")
        pg_ver, postgis_ver = cur.fetchone()

        cur.execute("""
            SELECT COUNT(*), COUNT(DISTINCT user_id), MIN(recorded_at), MAX(recorded_at)
            FROM geolife_telemetry_history;
        """)
        total_rows, total_users, min_ts, max_ts = cur.fetchone()

        cur.execute("SELECT COUNT(*) FROM geolife_live_locations;")
        live_rows = cur.fetchone()[0]

        cur.execute("""
            SELECT COUNT(*)
            FROM pg_inherits i
            JOIN pg_class p ON p.oid = i.inhparent
            WHERE p.relname = 'geolife_telemetry_history';
        """)
        total_partitions = cur.fetchone()[0]

        # Top 5 densest partitions
        cur.execute("""
            SELECT tableoid::regclass::text AS part_name, COUNT(*) AS cnt, MIN(recorded_at), MAX(recorded_at)
            FROM geolife_telemetry_history
            GROUP BY tableoid
            ORDER BY cnt DESC
            LIMIT 5;
        """)
        top_parts = [
            {"partition": r[0], "rows": r[1], "min_ts": r[2].isoformat(), "max_ts": r[3].isoformat()}
            for r in cur.fetchall()
        ]

        # Pick a 1-day window inside the densest partition for partition-pruning EXPLAIN
        anchor_ts = datetime.fromisoformat(top_parts[0]["min_ts"])
        win_start = datetime(anchor_ts.year, anchor_ts.month, anchor_ts.day, tzinfo=timezone.utc)
        win_end = win_start + timedelta(days=1)

        cur.execute("""
            EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT)
            SELECT user_id, altitude_ft, recorded_at
            FROM geolife_telemetry_history
            WHERE recorded_at >= %s AND recorded_at < %s;
        """, (win_start, win_end))
        explain_lines = [r[0] for r in cur.fetchall()]

        # Index disk footprints across partitions (BRIN vs B-Tree vs GiST)
        cur.execute("""
            SELECT
                am.amname AS index_type,
                COUNT(*) AS partition_index_count,
                SUM(pg_relation_size(c.oid)) AS total_bytes,
                pg_size_pretty(SUM(pg_relation_size(c.oid))) AS total_pretty
            FROM pg_class c
            JOIN pg_index i ON i.indexrelid = c.oid
            JOIN pg_class t ON t.oid = i.indrelid
            JOIN pg_am am ON am.oid = c.relam
            WHERE t.relname LIKE 'geolife_telemetry_w%'
              AND am.amname IN ('brin', 'btree', 'gist')
            GROUP BY am.amname
            ORDER BY total_bytes ASC;
        """)
        cold_indexes = [
            {"index_type": r[0], "count": r[1], "bytes": int(r[2]), "size": r[3]}
            for r in cur.fetchall()
        ]

        cur.execute("""
            SELECT
                c.relname,
                pg_relation_size(c.oid) AS bytes,
                pg_size_pretty(pg_relation_size(c.oid)) AS pretty
            FROM pg_class c
            WHERE c.relname IN ('idx_geolife_live_gist', 'idx_geolife_live_active_gist')
            ORDER BY c.relname;
        """)
        hot_indexes = [
            {"index_name": r[0], "bytes": int(r[1]), "size": r[2]}
            for r in cur.fetchall()
        ]

        # Sample 30 real query anchor points from the dataset for KNN (<->) benchmark
        cur.execute("""
            SELECT ST_X(location), ST_Y(location)
            FROM geolife_telemetry_history
            TABLESAMPLE SYSTEM (1)
            LIMIT 30;
        """)
        anchors = cur.fetchall()
        if len(anchors) < 10:
            cur.execute("SELECT ST_X(location), ST_Y(location) FROM geolife_telemetry_history LIMIT 30;")
            anchors = cur.fetchall()

        # KNN with GiST index enabled
        cur.execute("SET enable_indexscan = on; SET enable_bitmapscan = on;")
        gist_ms = []
        for lon, lat in anchors:
            t0 = time.perf_counter()
            cur.execute("""
                SELECT user_id
                FROM geolife_telemetry_history
                ORDER BY location <-> ST_SetSRID(ST_MakePoint(%s, %s), 4326)
                LIMIT 10;
            """, (lon, lat))
            cur.fetchall()
            gist_ms.append((time.perf_counter() - t0) * 1000.0)

        # KNN with forced Seq Scan (no index/bitmap scan)
        cur.execute("SET enable_indexscan = off; SET enable_bitmapscan = off;")
        seq_ms = []
        for lon, lat in anchors:
            t0 = time.perf_counter()
            cur.execute("""
                SELECT user_id
                FROM geolife_telemetry_history
                ORDER BY location <-> ST_SetSRID(ST_MakePoint(%s, %s), 4326)
                LIMIT 10;
            """, (lon, lat))
            cur.fetchall()
            seq_ms.append((time.perf_counter() - t0) * 1000.0)

        cur.execute("SET enable_indexscan = on; SET enable_bitmapscan = on;")

    conn.close()

    gist_avg = statistics.mean(gist_ms)
    seq_avg = statistics.mean(seq_ms)
    speedup = seq_avg / max(gist_avg, 0.001)

    summary = {
        "dataset": "Microsoft Research GeoLife GPS Trajectories v1.3 (real .plt)",
        "rows_loaded": total_rows,
        "unique_users": total_users,
        "live_table_rows": live_rows,
        "total_partitions": total_partitions,
        "date_range": {"min": min_ts.isoformat(), "max": max_ts.isoformat()},
        "top_partitions": top_parts,
        "pruning_window": {"start": win_start.isoformat(), "end": win_end.isoformat()},
        "explain_partition_pruning": explain_lines,
        "cold_indexes": cold_indexes,
        "hot_indexes": hot_indexes,
        "knn_benchmark_30q": {
            "gist_avg_ms": round(gist_avg, 3),
            "gist_p95_ms": round(pct(gist_ms, 95), 3),
            "gist_p99_ms": round(pct(gist_ms, 99), 3),
            "seq_avg_ms": round(seq_avg, 3),
            "seq_p95_ms": round(pct(seq_ms, 95), 3),
            "seq_p99_ms": round(pct(seq_ms, 99), 3),
            "speedup_x": round(speedup, 1),
        },
        "environment": {
            "postgres": pg_ver,
            "postgis": postgis_ver,
            "python": platform.python_version(),
            "os": platform.platform(),
        },
    }

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    print(f"\n=== GEOLIFE REAL TELEMETRY BENCHMARK ({total_rows:,} rows, {total_users} users, {total_partitions} weekly partitions) ===")
    print(f"Date range: {min_ts.date()} -> {max_ts.date()} | Hot live rows: {live_rows}")
    print("\n| Cold Index Type | Partition Indexes | Total Footprint |")
    print("|---|---:|---:|")
    for ci in cold_indexes:
        print(f"| `{ci['index_type']}` | {ci['count']} | **{ci['size']}** |")

    print("\n| Hot Index Name (`geolife_live_locations`) | Footprint |")
    print("|---|---:|")
    for hi in hot_indexes:
        print(f"| `{hi['index_name']}` | **{hi['size']}** |")

    print("\n| KNN (`<->` top-10, 30 real queries) | Avg (ms) | p95 (ms) | p99 (ms) |")
    print("|---|---:|---:|---:|")
    print(f"| GiST Spatial R-Tree | **{gist_avg:.3f}** | {pct(gist_ms, 95):.3f} | {pct(gist_ms, 99):.3f} |")
    print(f"| Forced Seq Scan | {seq_avg:.3f} | {pct(seq_ms, 95):.3f} | {pct(seq_ms, 99):.3f} |")
    print(f"\nGiST Speedup: **{speedup:.1f}x**")

    print(f"\nEXPLAIN (ANALYZE, BUFFERS) — {win_start.date()} to {win_end.date()}:")
    for line in explain_lines:
        print("  " + line)
    print(f"\nSaved JSON artifact -> {OUT_PATH}")


if __name__ == "__main__":
    main()
