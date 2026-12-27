"""
scripts/download_and_load_geolife.py
Streams a deterministic subset (default 100,000 rows) of REAL Microsoft Research
GeoLife GPS Trajectories (v1.3) directly from data/Geolife Trajectories 1.3.zip
into PostgreSQL/PostGIS with weekly declarative range partitioning and hot/cold tiering.
"""
import argparse
import io
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone

import psycopg2

DB_CONFIG = {
    "host": os.environ.get("PGHOST", "127.0.0.1"),
    "port": int(os.environ.get("PGPORT", "5432")),
    "dbname": os.environ.get("PGDATABASE", "campus_delivery"),
    "user": os.environ.get("PGUSER", "postgres"),
    "password": os.environ.get("PGPASSWORD", "postgres"),
}

DEFAULT_ZIP = os.path.join("data", "Geolife Trajectories 1.3.zip")


def parse_plt_rows(zip_path: str, limit: int):
    rows = []
    min_ts, max_ts = None, None
    users_seen = set()

    with zipfile.ZipFile(zip_path, "r") as zf:
        plt_files = sorted(n for n in zf.namelist() if n.endswith(".plt"))
        if not plt_files:
            raise RuntimeError("No .plt files found inside zip archive.")

        for name in plt_files:
            parts = name.replace("\\", "/").split("/")
            user_str = next((p for p in parts if p.isdigit() and len(p) == 3), "000")
            user_id = int(user_str)

            with zf.open(name) as f:
                # Lines 1-6 are GeoLife header lines
                for _ in range(6):
                    next(f, None)
                for raw in f:
                    line = raw.decode("utf-8", errors="ignore").strip()
                    if not line:
                        continue
                    cols = line.split(",")
                    if len(cols) < 7:
                        continue
                    lat, lon = float(cols[0]), float(cols[1])
                    alt_ft = float(cols[3])
                    ts_str = f"{cols[5]} {cols[6]}+00:00"
                    ts = datetime.fromisoformat(ts_str).astimezone(timezone.utc)

                    rows.append((user_id, lon, lat, alt_ft, ts))
                    users_seen.add(user_id)
                    if min_ts is None or ts < min_ts:
                        min_ts = ts
                    if max_ts is None or ts > max_ts:
                        max_ts = ts

                    if len(rows) >= limit:
                        return rows, min_ts, max_ts, len(users_seen)

    return rows, min_ts, max_ts, len(users_seen)


def setup_tables_and_partitions(cur, min_ts: datetime, max_ts: datetime):
    cur.execute("DROP TABLE IF EXISTS geolife_telemetry_history CASCADE;")
    cur.execute("DROP TABLE IF EXISTS geolife_live_locations CASCADE;")

    cur.execute("""
        CREATE TABLE geolife_live_locations (
            user_id INT PRIMARY KEY,
            location geometry(Point, 4326) NOT NULL,
            altitude_ft DOUBLE PRECISION,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            updated_at TIMESTAMPTZ NOT NULL
        );
    """)
    cur.execute("CREATE INDEX idx_geolife_live_gist ON geolife_live_locations USING GIST (location);")
    cur.execute("CREATE INDEX idx_geolife_live_active_gist ON geolife_live_locations USING GIST (location) WHERE is_active = TRUE;")

    cur.execute("""
        CREATE TABLE geolife_telemetry_history (
            trace_id BIGINT GENERATED ALWAYS AS IDENTITY,
            user_id INT NOT NULL,
            location geometry(Point, 4326) NOT NULL,
            altitude_ft DOUBLE PRECISION,
            recorded_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (trace_id, recorded_at)
        ) PARTITION BY RANGE (recorded_at);
    """)

    # Create weekly partitions covering the exact real timestamp span
    start_week = datetime(min_ts.year, min_ts.month, min_ts.day, tzinfo=timezone.utc)
    end_limit = max_ts + timedelta(days=7)
    idx = 1
    while start_week < end_limit:
        next_week = start_week + timedelta(days=7)
        part_name = f"geolife_telemetry_w{idx:03d}"
        cur.execute(f"""
            CREATE TABLE {part_name} PARTITION OF geolife_telemetry_history
            FOR VALUES FROM ('{start_week.isoformat()}') TO ('{next_week.isoformat()}');
        """)
        start_week = next_week
        idx += 1

    # Add BRIN + B-Tree indexes for direct disk-footprint comparison
    cur.execute("""
        CREATE INDEX idx_geolife_brin_time
        ON geolife_telemetry_history USING BRIN (recorded_at) WITH (pages_per_range = 128);
    """)
    cur.execute("""
        CREATE INDEX idx_geolife_btree_time
        ON geolife_telemetry_history USING BTREE (recorded_at);
    """)
    cur.execute("""
        CREATE INDEX idx_geolife_gist_loc
        ON geolife_telemetry_history USING GIST (location);
    """)
    return idx - 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", default=DEFAULT_ZIP, help="Path to Geolife Trajectories 1.3.zip")
    parser.add_argument("--limit", type=int, default=100000, help="Number of real GPS points to load")
    args = parser.parse_args()

    if not os.path.exists(args.zip):
        print(f"[ERROR] Missing dataset archive: {args.zip}")
        print("Download 'Geolife Trajectories 1.3.zip' (298.7 MB) from:")
        print("  https://www.microsoft.com/en-us/download/details.aspx?id=52367")
        print(f"and save it to: {os.path.abspath(args.zip)}")
        sys.exit(1)

    t0 = time.perf_counter()
    print(f"Streaming up to {args.limit:,} real GPS points from {args.zip}...")
    rows, min_ts, max_ts, n_users = parse_plt_rows(args.zip, args.limit)
    print(f"Parsed {len(rows):,} points across {n_users} users ({min_ts.date()} -> {max_ts.date()}) in {time.perf_counter() - t0:.2f}s")

    conn = psycopg2.connect(**DB_CONFIG)
    conn.autocommit = False
    with conn.cursor() as cur:
        n_parts = setup_tables_and_partitions(cur, min_ts, max_ts)
        print(f"Created {n_parts} weekly partitions.")

        buf = io.StringIO()
        for uid, lon, lat, alt_ft, ts in rows:
            buf.write(f"{uid}\tSRID=4326;POINT({lon} {lat})\t{alt_ft}\t{ts.isoformat()}\n")
        buf.seek(0)

        t1 = time.perf_counter()
        cur.copy_from(
            buf,
            "geolife_telemetry_history",
            columns=("user_id", "location", "altitude_ft", "recorded_at"),
        )
        print(f"COPY loaded {len(rows):,} rows in {time.perf_counter() - t1:.2f}s")

        # Populate hot table with latest point per user
        cur.execute("""
            INSERT INTO geolife_live_locations (user_id, location, altitude_ft, is_active, updated_at)
            SELECT DISTINCT ON (user_id) user_id, location, altitude_ft, TRUE, recorded_at
            FROM geolife_telemetry_history
            ORDER BY user_id, recorded_at DESC
            ON CONFLICT (user_id) DO UPDATE SET
                location = EXCLUDED.location,
                altitude_ft = EXCLUDED.altitude_ft,
                updated_at = EXCLUDED.updated_at;
        """)
        conn.commit()
        cur.execute("ANALYZE geolife_telemetry_history;")
        cur.execute("ANALYZE geolife_live_locations;")
        conn.commit()
    conn.close()
    print(f"Done! Total time: {time.perf_counter() - t0:.2f}s")


if __name__ == "__main__":
    main()
