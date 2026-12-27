# Benchmarks — Spatiotemporal Logistics Engine (v2.0.0)

All benchmarks were executed locally against **PostgreSQL + PostGIS** in Docker (`spatio-temporal-logistics-engine-db`) on **Lenovo Legion 5 Pro** (AMD Ryzen 7 5800H, 8C/16T, NVMe SSD, Windows 11).

## 1. Real-World GPS Telemetry: Microsoft Research GeoLife v1.3 (250,000 Rows)
- **Script:** `scripts/download_and_load_geolife.py --limit 250000`
- **Benchmark:** `benchmarks/geolife_storage_and_knn_bench.py`
- **Artifact:** `benchmarks/results/geolife_250k_summary.json`
- **Ingestion:** `250,000` real `.plt` GPS rows parsed in `0.68s`, loaded via `COPY` in `2.43s` (`5.56s` end-to-end across **38 weekly partitions**, `2008-10-23` -> `2009-07-05`).

### Cold vs. Hot Index Footprints
| Tier / Table | Index Type / Name | Partition Indexes | Total Footprint |
|---|---|---:|---:|
| Cold (`geolife_telemetry_history`) | `brin` (`pages_per_range = 128`) | 38 | **912 kB** |
| Cold (`geolife_telemetry_history`) | `gist` (2D R-tree on `location`) | 38 | 11 MB |
| Cold (`geolife_telemetry_history`) | `btree` (PK + secondary on `recorded_at`) | 76 | 15 MB |
| Hot (`geolife_live_locations`) | `idx_geolife_live_gist` | 1 | **8192 bytes** |
| Hot (`geolife_live_locations`) | `idx_geolife_live_active_gist` (partial) | 1 | **8192 bytes** |

### Spatial KNN (`<->` Top-10, 30 Real Query Anchor Points)
| Strategy | Avg Latency (ms) | p95 Latency (ms) | p99 Latency (ms) |
|---|---:|---:|---:|
| **GiST Spatial R-Tree** | **2.849** | **4.685** | **5.976** |
| Forced Seq Scan | 129.252 | 153.211 | 254.095 |

**Measured GiST Speedup:** **45.4x**

### Partition Pruning (`EXPLAIN (ANALYZE, BUFFERS)`, `2008-10-23` to `2008-10-24`)
```text
Bitmap Heap Scan on geolife_telemetry_w001 geolife_telemetry_history  (cost=12.60..483.72 rows=2197 width=20) (actual time=0.030..3.018 rows=2196 loops=1)
  Recheck Cond: ((recorded_at >= '2008-10-23 00:00:00+00'::timestamp with time zone) AND (recorded_at < '2008-10-24 00:00:00+00'::timestamp with time zone))
  Rows Removed by Index Recheck: 22197
  Heap Blocks: lossy=278
  Buffers: shared hit=286
  ->  Bitmap Index Scan on geolife_telemetry_w001_recorded_at_idx  (cost=0.00..12.05 rows=12875 width=0) (actual time=0.025..0.025 rows=2780 loops=1)
        Index Cond: ((recorded_at >= '2008-10-23 00:00:00+00'::timestamp with time zone) AND (recorded_at < '2008-10-24 00:00:00+00'::timestamp with time zone))
        Buffers: shared hit=8
Planning:
  Buffers: shared hit=41
Planning Time: 0.320 ms
Execution Time: 3.114 ms
```

## 2. Concurrency Control Harness (`benchmarks/concurrency_dispatch_bench.py`)
60 concurrent worker threads competing for 60 `READY` orders in PostgreSQL (`campus_delivery`):

| Strategy | Unique Orders | Total Claims | Double-Dispatches | Conflicts/Retries | Throughput (tx/sec) | Avg Latency (ms) | p95 Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Naive `SELECT+UPDATE` | 4 | 60 | **56** | 0 | 157.3 | 129.5 | 226.6 |
| Optimistic Locking | 25 | 25 | **0** | 695 | 44.9 | 338.3 | 453.1 |
| `SERIALIZABLE` | 19 | 19 | **0** | 743 | 42.6 | 282.6 | 365.8 |
| **`FOR UPDATE SKIP LOCKED`** | **60** | **60** | **0** | **0** | **318.1** | **50.8** | **69.5** |
