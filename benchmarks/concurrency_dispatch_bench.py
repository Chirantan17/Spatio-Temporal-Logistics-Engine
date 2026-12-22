"""
concurrency_dispatch_bench.py
Phase 3: Concurrency Control & Double-Dispatch Race Condition Benchmark
"""
import os
import time
import threading
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed

import psycopg2
from psycopg2 import errors

DB_CONFIG = {
    "host": os.environ.get("PGHOST", "127.0.0.1"),
    "port": int(os.environ.get("PGPORT", "5432")),
    "dbname": os.environ.get("PGDATABASE", "campus_delivery"),
    "user": os.environ.get("PGUSER", "postgres"),
    "password": os.environ.get("PGPASSWORD", "postgres"),
}

TOTAL_ORDERS = 60
NUM_WORKERS = 60
MAX_RETRIES = 15


def get_conn():
    return psycopg2.connect(**DB_CONFIG)


def setup_schema_and_seed():
    conn = get_conn()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute('ALTER TABLE "order" ADD COLUMN IF NOT EXISTS version INT NOT NULL DEFAULT 1;')
        cur.execute("""
            CREATE TABLE IF NOT EXISTS dispatch_audit_log (
                audit_id BIGSERIAL PRIMARY KEY,
                strategy VARCHAR(40) NOT NULL,
                order_id VARCHAR(20) NOT NULL,
                worker_id INT NOT NULL,
                dispatched_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
            );
        """)
    conn.close()


def reset_orders(strategy_prefix: str):
    conn = get_conn()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DELETE FROM dispatch_audit_log WHERE strategy = %s;", (strategy_prefix,))
        cur.execute('DELETE FROM "order" WHERE order_id LIKE %s;', ("BENCH-%",))
        cur.execute("""
            INSERT INTO "order" (order_id, customer_id, restaurant_id, driver_id, destination_id, status, delivery_fee, surge_bonus, version)
            SELECT
                'BENCH-' || LPAD(g::text, 3, '0'),
                1, 1, NULL, 1, 'READY', 15.00, 0.00, 1
            FROM generate_series(1, %s) AS g;
        """, (TOTAL_ORDERS,))
    conn.close()


def run_strategy(name: str, worker_fn):
    reset_orders(name)
    latencies = []
    conflicts = 0
    lock = threading.Lock()

    t_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=NUM_WORKERS) as ex:
        futures = [ex.submit(worker_fn, wid) for wid in range(NUM_WORKERS)]
        for f in as_completed(futures):
            w_lat, w_conflicts = f.result()
            with lock:
                latencies.extend(w_lat)
                conflicts += w_conflicts
    elapsed = time.perf_counter() - t_start

    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*), COUNT(DISTINCT order_id) FROM dispatch_audit_log WHERE strategy = %s;", (name,))
        total_claims, unique_orders = cur.fetchone()
    conn.close()

    double_dispatches = max(0, total_claims - unique_orders)
    throughput = total_claims / elapsed if elapsed > 0 else 0.0
    avg_ms = statistics.mean(latencies) if latencies else 0.0
    p95_ms = sorted(latencies)[int(len(latencies) * 0.95) - 1] if len(latencies) >= 2 else avg_ms

    return {
        "strategy": name,
        "orders": unique_orders,
        "claims": total_claims,
        "double_dispatches": double_dispatches,
        "conflicts": conflicts,
        "throughput": throughput,
        "avg_ms": avg_ms,
        "p95_ms": p95_ms,
    }


def worker_naive(worker_id: int):
    conn = get_conn()
    conn.autocommit = False
    latencies = []
    try:
        with conn.cursor() as cur:
            t0 = time.perf_counter()
            cur.execute("""
                SELECT order_id FROM "order"
                WHERE order_id LIKE 'BENCH-%' AND status = 'READY'
                ORDER BY order_id
                LIMIT 1;
            """)
            row = cur.fetchone()
            if row:
                oid = row[0]
                time.sleep(0.015)
                cur.execute('UPDATE "order" SET status = %s, driver_id = %s WHERE order_id = %s;',
                            ("IN_TRANSIT", (worker_id % 9) + 1, oid))
                cur.execute("INSERT INTO dispatch_audit_log (strategy, order_id, worker_id) VALUES (%s, %s, %s);",
                            ("Naive SELECT+UPDATE", oid, worker_id))
            conn.commit()
            latencies.append((time.perf_counter() - t0) * 1000.0)
    finally:
        conn.close()
    return latencies, 0


def worker_optimistic(worker_id: int):
    conn = get_conn()
    conn.autocommit = False
    latencies = []
    conflicts = 0
    try:
        with conn.cursor() as cur:
            t0 = time.perf_counter()
            for _ in range(MAX_RETRIES):
                cur.execute("""
                    SELECT order_id, version FROM "order"
                    WHERE order_id LIKE 'BENCH-%' AND status = 'READY'
                    ORDER BY order_id
                    LIMIT 1;
                """)
                row = cur.fetchone()
                if not row:
                    conn.rollback()
                    break
                oid, ver = row
                time.sleep(0.005)
                cur.execute("""
                    UPDATE "order"
                    SET status = 'IN_TRANSIT', driver_id = %s, version = version + 1
                    WHERE order_id = %s AND version = %s AND status = 'READY';
                """, ((worker_id % 9) + 1, oid, ver))
                if cur.rowcount == 1:
                    cur.execute("INSERT INTO dispatch_audit_log (strategy, order_id, worker_id) VALUES (%s, %s, %s);",
                                ("Optimistic Locking", oid, worker_id))
                    conn.commit()
                    break
                else:
                    conflicts += 1
                    conn.rollback()
            latencies.append((time.perf_counter() - t0) * 1000.0)
    finally:
        conn.close()
    return latencies, conflicts


def worker_serializable(worker_id: int):
    conn = get_conn()
    conn.autocommit = False
    latencies = []
    conflicts = 0
    try:
        with conn.cursor() as cur:
            t0 = time.perf_counter()
            for _ in range(MAX_RETRIES):
                try:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;")
                    cur.execute("""
                        SELECT order_id FROM "order"
                        WHERE order_id LIKE 'BENCH-%' AND status = 'READY'
                        ORDER BY order_id
                        LIMIT 1;
                    """)
                    row = cur.fetchone()
                    if not row:
                        conn.rollback()
                        break
                    oid = row[0]
                    cur.execute("""
                        UPDATE "order"
                        SET status = 'IN_TRANSIT', driver_id = %s, version = version + 1
                        WHERE order_id = %s AND status = 'READY';
                    """, ((worker_id % 9) + 1, oid))
                    cur.execute("INSERT INTO dispatch_audit_log (strategy, order_id, worker_id) VALUES (%s, %s, %s);",
                                ("SERIALIZABLE", oid, worker_id))
                    conn.commit()
                    break
                except (errors.SerializationFailure, errors.DeadlockDetected):
                    conflicts += 1
                    conn.rollback()
            latencies.append((time.perf_counter() - t0) * 1000.0)
    finally:
        conn.close()
    return latencies, conflicts


def worker_skip_locked(worker_id: int):
    conn = get_conn()
    conn.autocommit = False
    latencies = []
    try:
        with conn.cursor() as cur:
            t0 = time.perf_counter()
            cur.execute("""
                SELECT order_id FROM "order"
                WHERE order_id LIKE 'BENCH-%' AND status = 'READY'
                ORDER BY order_id
                FOR UPDATE SKIP LOCKED
                LIMIT 1;
            """)
            row = cur.fetchone()
            if row:
                oid = row[0]
                cur.execute("""
                    UPDATE "order"
                    SET status = 'IN_TRANSIT', driver_id = %s, version = version + 1
                    WHERE order_id = %s;
                """, ((worker_id % 9) + 1, oid))
                cur.execute("INSERT INTO dispatch_audit_log (strategy, order_id, worker_id) VALUES (%s, %s, %s);",
                            ("FOR UPDATE SKIP LOCKED", oid, worker_id))
            conn.commit()
            latencies.append((time.perf_counter() - t0) * 1000.0)
    finally:
        conn.close()
    return latencies, 0


def main():
    setup_schema_and_seed()
    results = [
        run_strategy("Naive SELECT+UPDATE", worker_naive),
        run_strategy("Optimistic Locking", worker_optimistic),
        run_strategy("SERIALIZABLE", worker_serializable),
        run_strategy("FOR UPDATE SKIP LOCKED", worker_skip_locked),
    ]

    print(f"\n### Concurrency Dispatch Benchmark ({NUM_WORKERS} concurrent workers, {TOTAL_ORDERS} READY orders)\n")
    print("| Strategy | Unique Orders | Total Claims | Double-Dispatches | Conflicts/Retries | Throughput (tx/sec) | Avg Latency (ms) | p95 Latency (ms) |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|")
    for r in results:
        print(
            f"| {r['strategy']} | {r['orders']} | {r['claims']} | **{r['double_dispatches']}** | "
            f"{r['conflicts']} | {r['throughput']:.1f} | {r['avg_ms']:.1f} | {r['p95_ms']:.1f} |"
        )


if __name__ == "__main__":
    main()
